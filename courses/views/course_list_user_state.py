from courses.models.cohort import (
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
)


def attach_registration_campaigns(courses) -> None:
    course_ids = []
    for course in courses:
        course_ids.append(course.id)
    campaigns = RegistrationCampaign.objects.filter(
        current_course_id__in=course_ids,
        is_active=True,
    ).order_by("id")
    campaign_by_course_id = {}
    for campaign in campaigns:
        campaign_by_course_id.setdefault(campaign.current_course_id, campaign)

    for course in courses:
        course.registration_campaign = campaign_by_course_id.get(course.id)


def registration_campaign_ids(courses):
    campaign_ids = []
    for course in courses:
        registration_campaign = getattr(course, "registration_campaign", None)
        if registration_campaign:
            campaign_ids.append(registration_campaign.id)
    return campaign_ids


def normalized_user_email(user) -> str:
    email = user.email or ""
    stripped_email = email.strip()
    return stripped_email.lower()


def registered_campaign_ids(campaign_ids, user):
    if not campaign_ids:
        return set()
    from core.request_cache import current_memo
    from courses.services.learner_state import learner_registrations, learner_value_active
    from courses.services.viewer_state import viewer_registrations

    if learner_value_active():
        email_normalized = normalized_user_email(user)
        wanted = set(campaign_ids)
        return {
            registration.campaign_id
            for registration in learner_registrations(user)
            if registration.campaign_id in wanted
            and registration.email_normalized == email_normalized
        }

    if current_memo() is not None:
        # In a request: reuse the viewer's registration snapshot that the
        # unconfirmed-registration banner reads anyway (one query, not two).
        email_normalized = normalized_user_email(user)
        wanted = set(campaign_ids)
        return {
            registration.campaign_id
            for registration in viewer_registrations(user)
            if registration.campaign_id in wanted
            and registration.email_normalized == email_normalized
        }
    email_normalized = normalized_user_email(user)
    registration_ids = CourseRegistration.objects.filter(
        campaign_id__in=campaign_ids,
        email_normalized=email_normalized,
    ).values_list("campaign_id", flat=True)
    return set(registration_ids)


def mark_registered_course(course, registered_campaign_ids) -> None:
    campaign = getattr(course, "registration_campaign", None)
    course.is_registered = campaign is not None and campaign.id in registered_campaign_ids


def mark_registered_courses(courses, user) -> None:
    if not user.is_authenticated:
        return

    campaign_ids = registration_campaign_ids(courses)
    registered_ids = registered_campaign_ids(campaign_ids, user)
    for course in courses:
        mark_registered_course(course, registered_ids)


def mark_enrolled_courses(courses, user) -> None:
    if not user.is_authenticated:
        return
    if not courses:
        return

    from courses.services.learner_state import learner_enrollments, learner_value_active

    if learner_value_active():
        enrolled_course_ids = {enrollment.course_id for enrollment in learner_enrollments(user)}
    else:
        course_ids = []
        for course in courses:
            course_ids.append(course.id)
        enrolled_ids = Enrollment.objects.filter(
            student=user,
            course_id__in=course_ids,
        ).values_list("course_id", flat=True)
        enrolled_course_ids = set(enrolled_ids)

    for course in courses:
        course.is_enrolled = course.id in enrolled_course_ids
