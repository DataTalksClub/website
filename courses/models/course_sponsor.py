"""The sponsors of a course family, linked to the sponsor directory (``core.Sponsor``)."""

from __future__ import annotations

from django.db import models


class CourseSponsor(models.Model):
    """One sponsor of one course family, the course twin of ``EventSponsor``.

    The family landing page reads the sponsor's name, logo and link from the
    directory row, never from copy of its own, and draws them with the events'
    sponsor block (``public/_event_sponsors.html``).  ``position`` orders
    several sponsors of one family.  ``note`` is the one plain line on what the
    sponsor provides for this course (e.g. "GPU credits provided by Nebius."),
    shown under the section heading; empty draws nothing.  Set through the
    ``courses.sponsors.*`` capabilities (management API, Studio, and
    ``dtc courses sponsors``) or the Django admin on the course family.
    """

    course = models.ForeignKey(
        "courses.Course", on_delete=models.CASCADE, related_name="course_sponsors"
    )
    sponsor = models.ForeignKey(
        "core.Sponsor", on_delete=models.PROTECT, related_name="course_links"
    )
    position = models.PositiveIntegerField(default=0)
    note = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text=(
            "One plain line on what the sponsor provides for this course, shown "
            "in the Sponsors section, e.g. 'GPU credits provided by Nebius.'"
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("course_id", "position", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("course", "sponsor"), name="courses_course_sponsor_unique"
            ),
            models.UniqueConstraint(
                fields=("course", "position"),
                name="courses_course_sponsor_position_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"course-sponsor:{self.course_id}:{self.sponsor_id}"
