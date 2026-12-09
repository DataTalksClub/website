"""Repository-side enrichment for the learner-project gallery (issue #416).

One row per distinct GitHub repository submitted to any project, holding the
facts observed about the repository itself: what it does, why it is worth
reading, observed gaps, topics, and whether the repository is still
reachable. Score, cohort, course, and author facts stay on
:class:`~courses.models.project.ProjectSubmission` -- this table only ever
carries what could not be derived from the submissions alone.

Rows are written by an ingest run, never by site visitors; the gallery reads
them to annotate submission rows and falls back to plain rendering when a
submission's repository has no row (unknown is absence).
"""

from django.db import models

from courses.services.project_titles import TITLE_SOURCES, humanize_repo_name, summary_problems


class ProjectRepoEnrichment(models.Model):
    repo = models.CharField(
        max_length=300,
        unique=True,
        help_text="Original 'owner/name' slug the submission was keyed by.",
    )
    repo_lower = models.CharField(
        max_length=300,
        unique=True,
        db_index=True,
        help_text="Lowercased 'owner/name' for case-insensitive joins.",
    )
    effective_url = models.URLField(
        blank=True,
        help_text="Current repository URL, following renames. Blank when gone.",
    )
    availability = models.CharField(
        max_length=300,
        blank=True,
        help_text="'live' when reachable, otherwise the unavailability reason.",
    )
    is_unavailable = models.BooleanField(default=False, db_index=True)
    is_coursework = models.BooleanField(
        default=False,
        help_text="Repository is a homework/coursework collection, not a capstone.",
    )
    title = models.CharField(
        max_length=80,
        blank=True,
        help_text="Human project title for cards; blank falls back to the repository name.",
    )
    title_source = models.CharField(
        max_length=10,
        blank=True,
        choices=[(source, source) for source in TITLE_SOURCES],
        help_text="Where the title came from: model, readme or repo.",
    )
    showcase_ok = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Eligible for the course page showcase: live, high confidence, not "
            "coursework, with a validated title and summary. Set by the importer."
        ),
    )
    card_summary = models.CharField(max_length=200, blank=True)
    what_it_is = models.TextField(blank=True)
    interesting = models.TextField(blank=True)
    why_check = models.TextField(blank=True)
    improvements = models.TextField(blank=True)
    topics = models.TextField(
        blank=True,
        help_text="Comma-separated topic labels.",
    )
    confidence = models.CharField(
        max_length=20,
        blank=True,
        help_text="Write-up confidence: high, medium, low, baseline, or blank.",
    )
    structured = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "course-structured-v1 record extracted from the repository README "
            "by the ingest run; null when no structured extraction exists."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "project repo enrichment"
        verbose_name_plural = "project repo enrichments"
        ordering = ("repo",)

    def __str__(self) -> str:
        return self.repo

    @property
    def public_summary(self) -> str:
        """The one-line "what it does" a project card may show, or "".

        A repository that is gone, a coursework collection, a write-up the
        analysis could not ground (``low``) or only templated (``baseline``),
        and a line that talks about the submission's assessment rather than
        the project show no summary.
        """

        if self.is_unavailable or self.is_coursework or self.confidence in {"low", "baseline"}:
            return ""
        if summary_problems(self.card_summary, self.repo.split("/")[0]):
            return ""
        return self.card_summary

    @property
    def display_title(self) -> str:
        """The card title: the validated title, else the humanised repo name.

        ``""`` when neither says anything about the project (a repository
        named only after the course); the card then shows the repository name.
        """

        return self.title or humanize_repo_name(self.repo.split("/")[-1])

    @property
    def topic_list(self) -> list[str]:
        return [topic for topic in self.topics.split(",") if topic]
