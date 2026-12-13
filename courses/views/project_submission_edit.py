import logging
import pickle
import uuid
from functools import partial
from typing import Any

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, Model, OuterRef, Q, Subquery
from django.db.models.functions import JSONObject
from django.http import HttpRequest

from accounts.session_store import combined_cycle_write
from core import ttl_cache
from course_management.mail_payloads import normalized_user_email
from course_management.observability import record_event
from course_management.package_mail import (
    PURPOSE_ENROLLMENT_CONFIRMATION,
    cohort_display_name,
    cohort_public_url,
    mail_idempotency_key,
)
from courses.models.cohort import CourseRegistration, DeliveryMode, Enrollment
from courses.models.project import Project, ProjectSubmission
from courses.services.learner_state import _LEARNER_STAMP_TIMEOUT, _user_stamp_key
from courses.services.member_home_cache import forget_member_home
from courses.services.project_form_adapter import (
    ProjectSubmissionForm,
    build_project_submission_form,
    save_locked_project_submission,
)
from courses.versioned_cache import PROJECT_LIST_ROWS_CACHE
from courses.views.project_confirmation import (
    ProjectConfirmationEmailData,
    ProjectSubmissionMail,
    build_project_update_url,
    project_confirmation_idempotency_key,
    project_confirmation_payload_context,
    queue_project_submission_mail,
    send_project_confirmation_email,
)

logger = logging.getLogger(__name__)


def project_post_rows(user, course_slug, project_slug, cohort_identifier):
    """Resolve the route and scoped participation checks in one primary read."""
    rows = Project.objects.select_related("course__course").filter(slug=project_slug)
    if cohort_identifier is None:
        rows = rows.filter(course__slug=course_slug)
    else:
        rows = rows.filter(course__course__slug=course_slug, course__identifier=cohort_identifier)
    if not user.is_authenticated:
        return rows

    enrollments = Enrollment.objects.filter(student=user)
    current_enrollment = enrollments.filter(course_id=OuterRef("course_id")).annotate(
        form_data=JSONObject(
            id="pk",
            display_name="display_name",
            certificate_name="certificate_name",
            disable_learning_in_public="disable_learning_in_public",
        )
    )
    rows = rows.annotate(
        post_enrollment=Subquery(current_enrollment.values("form_data")[:1]),
    )
    if user.is_staff:
        return rows

    email = normalized_user_email(user)
    registrations = CourseRegistration.objects.filter(course_id=OuterRef("course_id"))
    registration_owner = Q(user=user)
    if email:
        registration_owner |= Q(email_normalized=email)
    return rows.annotate(
        post_self_paced=Exists(
            enrollments.filter(
                course__course_id=OuterRef("course__course_id"),
                course__delivery_mode=DeliveryMode.SELF_PACED,
            )
        ),
        post_registered=Exists(registrations.filter(registration_owner)),
        post_approved=Exists(
            registrations.filter(
                email_normalized=email,
                status=CourseRegistration.Status.APPROVED,
            )
        )
        if email
        else Exists(registrations.none()),
    )


def project_post_has_access(project, user) -> bool:
    """Apply the practice-only rule and registration wall to the resolved POST."""
    if user.is_staff:
        return True
    course = project.course
    if course.delivery_mode == DeliveryMode.SELF_PACED or (
        project.post_self_paced and project.post_enrollment is None and not project.post_registered
    ):
        return False
    if course.requires_registration_approval and not project.post_approved:
        raise PermissionDenied("Registration approval is required before submitting.")
    return True


def project_submit_post(
    request: HttpRequest,
    project: Project,
    form: ProjectSubmissionForm,
) -> None:
    """Persist a validated form while the POST owns the project lock."""
    enrollment = None
    batch_writes = combined_cycle_write("default")
    if batch_writes:
        created = form.submission is None
        submission, enrollment = save_locked_project_submission(form)
    else:
        submission, created = form.save()
    course = project.course
    update_url = build_project_update_url(request, course, project)
    confirmation_data = ProjectConfirmationEmailData(
        request.user, course, project, submission, update_url
    )
    if batch_writes:
        transaction.on_commit(
            partial(_invalidate_submission, submission, enrollment is not None), robust=True
        )
        _queue_confirmations(confirmation_data, enrollment)
    else:
        transaction.on_commit(partial(send_project_confirmation_email, confirmation_data))

    record_event(
        "project.submitted",
        request=request,
        properties={
            "course_slug": course.slug,
            "project_slug": project.slug,
            "project_id": project.id,
            "submission_id": submission.id,
            "enrollment_id": submission.enrollment_id,
            "is_update": not created,
        },
    )


def _queue_confirmations(data: ProjectConfirmationEmailData, enrollment: Enrollment | None) -> None:
    email = data.user.email
    if not email:
        return
    messages = []
    if enrollment is not None and (enrollment_email := email.strip().lower()):
        course = data.course
        messages.append(
            ProjectSubmissionMail(
                purpose=PURPOSE_ENROLLMENT_CONFIRMATION,
                to=enrollment_email,
                context={
                    "course_title": course.title,
                    "cohort_name": cohort_display_name(course),
                    "course_url": cohort_public_url(course),
                },
                idempotency_key=mail_idempotency_key("enrollment-confirmation", str(enrollment.pk)),
                category="email_course_updates",
            )
        )
    messages.append(
        ProjectSubmissionMail(
            purpose="project-submission-confirmation",
            to=email,
            context=project_confirmation_payload_context(data),
            idempotency_key=project_confirmation_idempotency_key(data.submission),
            category="submission-results",
        )
    )
    queue_project_submission_mail(messages, data.user)


def project_submit_form(request: HttpRequest, project: Project) -> ProjectSubmissionForm:
    """The bound shared form for the viewer's own submission."""
    enrollment_data = getattr(project, "post_enrollment", None)
    enrollment = (
        Enrollment(student=request.user, course=project.course, **enrollment_data)
        if enrollment_data is not None
        else None
    )
    submission = ProjectSubmission.objects.filter(
        project=project, student=request.user, volunteer_review_only=False
    ).first()
    return build_project_submission_form(
        project,
        user=request.user,
        data=request.POST,
        enrollment=enrollment,
        submission=submission,
        viewer_rows_loaded=True,
    )


def project_delete_submission(request: HttpRequest, project: Project) -> None:
    project_submission = ProjectSubmission.objects.filter(
        project=project,
        student=request.user,
        volunteer_review_only=False,
    ).first()

    if project_submission:
        submission_id = project_submission.id
        enrollment_id = project_submission.enrollment_id
        project_submission.delete()
        record_event(
            "project.deleted",
            request=request,
            properties={
                "course_slug": project.course.slug,
                "project_slug": project.slug,
                "project_id": project.id,
                "submission_id": submission_id,
                "enrollment_id": enrollment_id,
            },
        )


def _invalidate_submission(submission: ProjectSubmission, enrolled: bool) -> None:
    """Retire the caches normally invalidated by instance saves, once at commit."""
    user_id = submission.student_id
    project_id = submission.project_id
    models: tuple[type[Model], ...] = (
        (ProjectSubmission, Enrollment) if enrolled else (ProjectSubmission,)
    )
    generation_lifetime = ttl_cache._SHARED_GENERATION_TIMEOUT
    stamps = {
        _user_stamp_key(user_id): _LEARNER_STAMP_TIMEOUT,
        PROJECT_LIST_ROWS_CACHE._version_key(project_id): generation_lifetime,
    }
    # Match the same dependencies as the normal post_save signal. An
    # enrollment and its first submission can share a cache generation.
    with ttl_cache._registry_lock:
        registered = tuple(ttl_cache._registered_caches)
    for cache in registered:
        if not any(cache.matches_model(model) for model in models):
            continue
        if isinstance(cache, ttl_cache.SharedTTLCache):
            stamps[cache._generation_key()] = generation_lifetime
        else:
            cache.invalidate_for_write()
    try:
        backend: Any = PROJECT_LIST_ROWS_CACHE._backend()
        values = {key: (uuid.uuid4().hex, lifetime) for key, lifetime in stamps.items()}
        if callable(write := getattr(backend, "set_many_pickled", None)):
            write(
                {key: (pickle.dumps(value), lifetime) for key, (value, lifetime) in values.items()}
            )
        else:
            for key, (value, lifetime) in values.items():
                backend.set(key, value, lifetime)
    except Exception:
        logger.warning("project submission cache invalidation failed", exc_info=True)
    forget_member_home(user_id)
