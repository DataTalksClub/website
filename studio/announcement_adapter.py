"""DTC consumer adapter for community_base shared service announcements."""

from __future__ import annotations

import uuid

from community_base.events.models import Event, EventRegistration, EventSeries, SeriesRegistration
from community_base.mail.announcements import (
    AnnouncementError,
    AnnouncementRecipient,
    AudienceOption,
    ResolvedAudience,
)
from django.db.models import Q
from django.urls import reverse

from courses.models import Cohort, CourseRegistration, Enrollment
from event_registrants.sender import mail_sender_kwargs


class DtcAnnouncementAdapter:
    """Resolve event, event_series, and course_cohort audiences for DTC."""

    def resolve_audience(
        self,
        scope_type: str,
        scope_id: str,
        audience_mode: str | None = None,
    ) -> ResolvedAudience:
        if scope_type == "event":
            return self._resolve_event(scope_id, audience_mode)
        if scope_type == "event_series":
            return self._resolve_series(scope_id, audience_mode)
        if scope_type == "course_cohort":
            return self._resolve_cohort(scope_id, audience_mode)
        raise AnnouncementError(f"Unsupported announcement scope: {scope_type}")

    def _resolve_event_row(self, scope_id: str) -> Event:
        text = str(scope_id).strip()
        try:
            parsed_uuid = uuid.UUID(text)
        except ValueError:
            parsed_uuid = None
        if parsed_uuid is not None:
            event = Event.objects.filter(content_id=parsed_uuid).first()
            if event is not None:
                return event
        try:
            pk = int(text)
        except ValueError as exc:
            raise AnnouncementError("Event not found.") from exc
        # A number is the row's primary key only, never its public id: the two
        # number spaces overlap, and an announcement must never reach the
        # audience of a different event. Staff links carry the content UUID.
        event = Event.objects.filter(pk=pk).first()
        if event is None:
            raise AnnouncementError("Event not found.")
        return event

    def _resolve_event(self, scope_id: str, audience_mode: str | None) -> ResolvedAudience:
        event = self._resolve_event_row(scope_id)
        mode = audience_mode or "confirmed"
        if mode not in {"confirmed", "attended", "all_active"}:
            raise AnnouncementError(f"Unsupported event audience mode: {mode}")

        confirmed_statuses = (
            EventRegistration.Status.CONFIRMED,
            EventRegistration.Status.ATTENDED,
        )
        attended_statuses = (EventRegistration.Status.ATTENDED,)
        # Verified seats only: a pending-verification address never proved it
        # belongs to the registrant, so no staff blast reaches it. A no-show
        # was confirmed before the event.
        all_active_statuses = (
            EventRegistration.Status.CONFIRMED,
            EventRegistration.Status.ATTENDED,
            EventRegistration.Status.NO_SHOW,
        )
        status_map = {
            "confirmed": (confirmed_statuses, "Confirmed registrants"),
            "attended": (attended_statuses, "Attended participants"),
            "all_active": (all_active_statuses, "All verified registrants"),
        }
        statuses, audience_label = status_map[mode]

        qs = (
            EventRegistration.objects.filter(event=event, status__in=statuses)
            .select_related("user")
            .order_by("normalized_email")
        )
        recipients = tuple(
            AnnouncementRecipient(
                email=reg.normalized_email,
                user=reg.user,
                context={"event_title": event.title},
            )
            for reg in qs
            if reg.normalized_email
        )
        sender_kwargs = mail_sender_kwargs(event)
        back_url = (
            reverse("studio:event-identity-detail", kwargs={"event_id": event.content_id})
            if event.content_id
            else reverse("studio:event-identity-list")
        )
        return ResolvedAudience(
            scope_type="event",
            scope_id=str(event.content_id or event.pk),
            scope_label=event.title,
            audience_mode=mode,
            audience_label=audience_label,
            options=(
                AudienceOption(
                    "confirmed",
                    "Confirmed registrants",
                    EventRegistration.objects.filter(
                        event=event, status__in=confirmed_statuses
                    ).count(),
                ),
                AudienceOption(
                    "attended",
                    "Attended participants",
                    EventRegistration.objects.filter(
                        event=event, status__in=attended_statuses
                    ).count(),
                ),
                AudienceOption(
                    "all_active",
                    "All verified registrants",
                    EventRegistration.objects.filter(
                        event=event, status__in=all_active_statuses
                    ).count(),
                ),
            ),
            recipients=recipients,
            back_url=back_url,
            back_label=event.title,
            mail_purpose="service_announcement",
            mail_category="events",
            sender_id=sender_kwargs.get("sender", ""),
        )

    def _resolve_series(self, scope_id: str, audience_mode: str | None) -> ResolvedAudience:
        try:
            series = EventSeries.objects.get(pk=int(scope_id))
        except (ValueError, TypeError, EventSeries.DoesNotExist) as exc:
            raise AnnouncementError("Event series not found.") from exc

        mode = audience_mode or "confirmed"
        if mode != "confirmed":
            raise AnnouncementError(f"Unsupported series audience mode: {mode}")

        # A SeriesRegistration row is a member's live subscription (series,
        # user); the address is the member's, deduplicated.
        regs = (
            SeriesRegistration.objects.filter(series=series)
            .select_related("user")
            .order_by("user__email", "pk")
        )
        by_email: dict[str, AnnouncementRecipient] = {}
        for reg in regs:
            email = (getattr(reg.user, "email", "") or "").strip().lower()
            if email and email not in by_email:
                by_email[email] = AnnouncementRecipient(
                    email=email, user=reg.user, context={"series_name": series.name}
                )
        recipients = tuple(by_email[email] for email in sorted(by_email))
        return ResolvedAudience(
            scope_type="event_series",
            scope_id=str(series.pk),
            scope_label=series.name,
            audience_mode=mode,
            audience_label="Series registrants",
            options=(AudienceOption("confirmed", "Series registrants", len(recipients)),),
            recipients=recipients,
            back_url=reverse("studio:event-identity-list"),
            back_label="Event identities",
            mail_purpose="service_announcement",
            mail_category="events",
        )

    def _resolve_cohort(self, scope_id: str, audience_mode: str | None) -> ResolvedAudience:
        text = str(scope_id).strip()
        cohort = None
        if text.isdigit():
            cohort = Cohort.objects.select_related("course").filter(pk=int(text)).first()
        if cohort is None:
            cohort = Cohort.objects.select_related("course").filter(slug=text).first()
        if cohort is None:
            raise AnnouncementError("Course cohort not found.")

        mode = audience_mode or "enrolled_cohort"
        if mode != "enrolled_cohort":
            raise AnnouncementError(f"Unsupported cohort audience mode: {mode}")

        enrollments = (
            Enrollment.objects.filter(course=cohort)
            .select_related("student")
            .order_by("student__email")
        )
        registrations = (
            CourseRegistration.objects.filter(
                Q(course=cohort) | Q(course__isnull=True, campaign__current_course=cohort),
                status=CourseRegistration.Status.APPROVED,
                email_confirmed=True,
            )
            .select_related("user")
            .order_by("email_normalized", "pk")
        )
        context = {
            "course_title": cohort.course.title,
            "cohort_title": cohort.title,
        }
        # Parity with AISL's cohort audience: a deactivated account is not
        # emailed, through its enrollment or through a registration row that
        # carries the same address.
        inactive_students = enrollments.filter(student__is_active=False).values_list(
            "student__email", flat=True
        )
        inactive_users = registrations.filter(user__is_active=False).values_list(
            "user__email", flat=True
        )
        deactivated = {
            email.strip().lower() for email in [*inactive_students, *inactive_users] if email
        }
        by_email: dict[str, AnnouncementRecipient] = {}
        for item in enrollments:
            if not item.student or not item.student.email or not item.student.is_active:
                continue
            normalized = item.student.email.strip().lower()
            if normalized and normalized not in by_email:
                by_email[normalized] = AnnouncementRecipient(
                    email=normalized,
                    user=item.student,
                    context=context,
                )
        for reg in registrations:
            raw_email = (reg.email_normalized or reg.email or "").strip().lower()
            if not raw_email or raw_email in deactivated:
                continue
            if reg.user is not None and not reg.user.is_active:
                continue
            existing = by_email.get(raw_email)
            if existing is None:
                by_email[raw_email] = AnnouncementRecipient(
                    email=raw_email,
                    user=reg.user,
                    context=context,
                )
            elif existing.user is None and reg.user is not None:
                by_email[raw_email] = AnnouncementRecipient(
                    email=raw_email,
                    user=reg.user,
                    context=context,
                )
        recipients = tuple(by_email[email] for email in sorted(by_email))
        return ResolvedAudience(
            scope_type="course_cohort",
            scope_id=str(cohort.pk),
            scope_label=(
                cohort.title
                if cohort.course.title.lower() in cohort.title.lower()
                else f"{cohort.course.title} - {cohort.title}"
            ),
            audience_mode=mode,
            audience_label="Enrolled or approved learners",
            options=(
                AudienceOption("enrolled_cohort", "Enrolled or approved learners", len(recipients)),
            ),
            recipients=recipients,
            back_url=reverse("studio_courses_course", kwargs={"course_slug": cohort.slug}),
            back_label=cohort.title,
            mail_purpose="service_announcement",
            mail_category="courses",
        )
