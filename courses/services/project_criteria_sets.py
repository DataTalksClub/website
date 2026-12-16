"""Course-scoped names for reusable peer review criteria."""

from typing import Any
from uuid import uuid4

from community_base.coursework.models import ReviewCriteriaSet
from django.db import transaction

from courses.models.cohort import Course
from courses.models.project import CourseReviewCriteriaSet
from courses.services.launch_validation import serialize_rows


def scoring_options(criteria: list[dict[str, Any]]) -> dict[str, tuple[str, tuple[int, ...]]]:
    """Keep the keys and option indices that are stored on reviews."""
    return {
        criterion["id"]: (
            criterion.get("type") or "scale",
            tuple(option["points"] for option in criterion["options"]),
        )
        for criterion in criteria
    }


@transaction.atomic
def create_course_review_criteria_set(
    course: Course, slug: str, title: str, description: str, criteria: list[dict[str, Any]]
) -> CourseReviewCriteriaSet:
    """Create one validated set and give it a name in its owning course."""
    serialize_rows(Course.objects.filter(pk=course.pk))
    criteria_set = ReviewCriteriaSet(
        slug=f"dtc-{uuid4().hex}", title=title, description=description, criteria=criteria
    )
    criteria_set.full_clean()
    criteria_set.save()
    binding = CourseReviewCriteriaSet(course=course, slug=slug, criteria_set=criteria_set)
    binding.full_clean()
    binding.save()
    return binding
