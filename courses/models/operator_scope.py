"""Per-course Studio operator scope memberships."""

from __future__ import annotations

from django.conf import settings
from django.db import models


class CourseOperatorScope(models.Model):
    """Grants a user Studio course-operator authority scoped to one Course family."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="course_operator_scopes",
    )
    course = models.ForeignKey(
        "courses.Course",
        on_delete=models.CASCADE,
        related_name="operator_scopes",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="granted_course_operator_scopes",
    )

    class Meta:
        db_table = "courses_operator_scope"
        constraints = [
            models.UniqueConstraint(
                fields=("user", "course"),
                name="courses_courseoperatorscope_user_course_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=("user",), name="courses_copscope_user_idx"),
        ]
        ordering = ("course__slug", "user_id")

    def __str__(self) -> str:
        return f"user:{self.user_id} -> {self.course.slug}"
