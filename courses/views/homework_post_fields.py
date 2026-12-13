from django.http import HttpRequest

from courses.models.cohort import Cohort
from courses.models.homework import Homework, Submission


def post_preview_learning_links(request: HttpRequest) -> list[str]:
    links = []
    raw_links = request.POST.getlist("learning_in_public_links[]")
    for raw_link in raw_links:
        link = raw_link.strip()
        if link:
            links.append(link)
    return links


def apply_post_preview_homework_url(
    request: HttpRequest,
    homework: Homework,
    submission: Submission,
) -> None:
    if homework.homework_url_field:
        homework_url = request.POST.get("homework_url", "")
        submission.homework_link = homework_url


def apply_post_preview_learning_links(
    request: HttpRequest,
    homework: Homework,
    submission: Submission,
) -> None:
    if homework.learning_in_public_cap > 0:
        submission.learning_in_public_links = post_preview_learning_links(request)


def apply_post_preview_time_spent(
    request: HttpRequest,
    homework: Homework,
    submission: Submission,
) -> None:
    if homework.time_spent_lectures_field:
        time_spent_lectures = request.POST.get("time_spent_lectures", "")
        submission.time_spent_lectures = time_spent_lectures

    if homework.time_spent_homework_field:
        time_spent_homework = request.POST.get("time_spent_homework", "")
        submission.time_spent_homework = time_spent_homework


def apply_post_preview_comments(
    request: HttpRequest,
    course: Cohort,
    submission: Submission,
) -> None:
    if course.homework_problems_comments_field:
        problems_comments = request.POST.get("problems_comments", "")
        submission.problems_comments = problems_comments


def apply_post_preview_faq_contribution(
    request: HttpRequest,
    homework: Homework,
    submission: Submission,
) -> None:
    if homework.faq_contribution_field:
        faq_contribution_url = request.POST.get("faq_contribution_url", "")
        submission.faq_contribution_url = faq_contribution_url


def apply_homework_post_preview_fields(
    request: HttpRequest,
    course: Cohort,
    homework: Homework,
    submission: Submission,
) -> None:
    apply_post_preview_homework_url(request, homework, submission)
    apply_post_preview_learning_links(request, homework, submission)
    apply_post_preview_time_spent(request, homework, submission)
    apply_post_preview_comments(request, course, submission)
    apply_post_preview_faq_contribution(request, homework, submission)


def apply_module_submission_fields(
    homework: Homework,
    submission: Submission,
    final_fields: dict[str, str],
    links: list[str] | None,
    used_links: set[str],
) -> None:
    """Apply the shared field parsers with links already read under the submit lock."""
    from django.core.exceptions import ValidationError

    from courses.validators.url_status_transport import clean_faq_contribution_url
    from courses.views.homework_learning_links import clean_learning_in_public_links
    from courses.views.submission_formatting import parse_time_spent_hours
    from courses.views.submission_urls import canonical_github_repository_url

    if homework.homework_url_field:
        submission.homework_link = canonical_github_repository_url(final_fields.get("homework_url"))
    if links is not None:
        cleaned_links = clean_learning_in_public_links(links, homework.learning_in_public_cap)
        duplicates = sorted(used_links.intersection(cleaned_links))
        if duplicates:
            raise ValidationError(
                "Learning in public links were already used in another "
                f"submission: {', '.join(duplicates)}"
            )
        submission.learning_in_public_links = cleaned_links
    for name, enabled, label in (
        ("time_spent_lectures", homework.time_spent_lectures_field, "time spent on lectures"),
        ("time_spent_homework", homework.time_spent_homework_field, "time spent on homework"),
    ):
        if enabled:
            hours = parse_time_spent_hours(final_fields.get(name), label)
            if hours is not None:
                setattr(submission, name, hours)
    if homework.course.homework_problems_comments_field:
        submission.problems_comments = final_fields.get("problems_comments", "").strip()
    if homework.faq_contribution_field:
        submission.faq_contribution_url = clean_faq_contribution_url(
            final_fields.get("faq_contribution_url", "")
        ).strip()
    submission.full_clean(
        exclude=["id", "homework", "student", "enrollment"], validate_unique=False
    )
