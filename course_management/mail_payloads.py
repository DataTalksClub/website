"""Pure context builders for the package mail purposes.

Relocated from the retired Datamailer payloads (D1.2ca). Everything here
is envelope-free: functions take model objects and return plain template
context; the send side lives in :mod:`course_management.package_mail`.
"""

from __future__ import annotations

from django.utils.dateformat import format as format_date

from course_management.public_urls import (
    cohort_route_kwargs,
    public_route_url,
    public_url,
)


def normalized_email(value: str | None) -> str:
    return (value or "").strip().lower()


def normalized_user_email(user) -> str:
    return normalized_email(getattr(user, "email", None))


def registration_email(registration) -> str:
    return normalized_email(registration.email_normalized or registration.email)


def registration_confirmation_urls(campaign, course, token="") -> dict[str, str]:
    registration_kwargs = {"campaign_slug": campaign.slug}
    registration_url = public_route_url(
        "registration_campaign",
        registration_kwargs,
    )
    course_url = ""
    if course is not None:
        course_kwargs = cohort_route_kwargs(course)
        course_url = public_route_url("cohort", course_kwargs)
    profile_url = public_route_url("account_settings")
    confirmation_url = ""
    if token:
        from accounts.services.email_verification import registration_confirmation_url

        confirmation_url = registration_confirmation_url(token)
    return {
        "registration_url": registration_url,
        "course_url": course_url,
        "profile_url": profile_url,
        "confirmation_url": confirmation_url,
    }


def registration_confirmation_course_context(course):
    context = {
        "course_title": "",
        "course_slug": "",
        "course_start_date": "",
    }
    if course is not None:
        context["course_title"] = course.title
        context["course_slug"] = course.slug
        if course.start_date:
            context["course_start_date"] = format_date(
                course.start_date,
                "F j, Y",
            )
    return context


def certificate_availability_urls(enrollment):
    course = enrollment.course
    certificate_path = enrollment.certificate_url.strip()
    certificate_url = public_url(certificate_path)
    course_kwargs = cohort_route_kwargs(course)
    course_url = public_route_url("cohort", course_kwargs)
    profile_url = public_route_url("account_settings")
    from courses.certificate_pages import certificate_page_url

    return {
        "course_url": course_url,
        "certificate_url": certificate_url,
        # The public page with the PDF and the share panel (LinkedIn, README, embed).
        "certificate_page_url": certificate_page_url(certificate_path) or certificate_url,
        "profile_url": profile_url,
    }
