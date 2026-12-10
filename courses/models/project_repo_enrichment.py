"""Repository-side enrichment for the learner-project gallery (issue #416).

One row per distinct GitHub repository submitted to any project, holding the
facts observed about the repository itself: what it does, why it is worth
reading, observed gaps, topics, and whether the repository is still
reachable. Score, cohort, course, and author facts stay on
:class:`~courses.models.project.ProjectSubmission` -- this table only ever
carries what could not be derived from the submissions alone.

Rows are written by an ingest run or by staff through the management API
(``courses.project_enrichment.*``, ``dtc projects enrichment``), never by site
visitors; the gallery reads them to annotate submission rows and falls back to
plain rendering when a submission's repository has no row (unknown is
absence).  A row whose ``source`` is ``manual`` or ``agent*`` was written
through the API and is never overwritten by an ingest run.
"""

from django.db import models

from courses.services.project_titles import TITLE_SOURCES, humanize_repo_name, summary_problems

#: ``source`` values written through the management API: a person (``manual``)
#: or an agent working from the repository (``agent``, ``agent-readme``, ...).
#: Ingest runs leave these rows alone.
MANUAL_SOURCE = "manual"
AGENT_SOURCE_PREFIX = "agent"


def is_protected_source(source: str) -> bool:
    """True when ``source`` marks a row written by a person or an agent."""

    return source == MANUAL_SOURCE or source.startswith(AGENT_SOURCE_PREFIX)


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
    source = models.CharField(
        max_length=40,
        blank=True,
        db_index=True,
        help_text=(
            "Who wrote the description/tags: blank for an ingest run, 'manual' "
            "or 'agent-*' for the management API (protected from ingest)."
        ),
    )
    edited_by = models.CharField(
        max_length=150,
        blank=True,
        help_text="Actor reference of the last management API edit.",
    )
    edited_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the management API last edited the description/tags.",
    )
    facets_version = models.CharField(
        max_length=40,
        blank=True,
        help_text="Facet schema the facet rows were extracted with; blank = never extracted.",
    )
    facets_extracted_at = models.DateTimeField(null=True, blank=True)
    facets_evidence_checked = models.CharField(
        max_length=10,
        blank=True,
        help_text="Who checked the facet evidence against the brief: server or client (the CLI).",
    )
    facets_brief_sha256 = models.CharField(
        max_length=64,
        blank=True,
        help_text="SHA-256 (prefix) of the brief a client-checked record was read from.",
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
        the project show no summary.  A description a person or an agent set
        through the management API (``is_protected``) was reviewed on write:
        the ingest confidence does not apply to it, and it may use the
        column's full 200 characters.
        """

        if self.is_unavailable or self.is_coursework:
            return ""
        protected = self.is_protected
        if not protected and self.confidence in {"low", "baseline"}:
            return ""
        problems = summary_problems(self.card_summary, self.repo.split("/")[0])
        if protected:
            problems = [problem for problem in problems if not problem.startswith("longer than")]
        if problems:
            return ""
        return self.card_summary

    @property
    def is_protected(self) -> bool:
        """Written through the management API; ingest runs never overwrite it."""

        return is_protected_source(self.source)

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


class ProjectRepoFacet(models.Model):
    """One filterable fact about a repository: ``(key, value)`` (project-facets-v1).

    The vocabulary, course scope and aliases live in
    :mod:`courses.services.project_facets`; rows are written only through the
    ``courses.project_facets.*`` management capabilities, which replace a
    repository's whole set in one transaction.  Absence is "unknown";
    ``none`` is a stored answer; a boolean fact is a row with value ``true``.
    """

    enrichment = models.ForeignKey(
        ProjectRepoEnrichment, on_delete=models.CASCADE, related_name="facet_rows"
    )
    key = models.CharField(max_length=24)
    value = models.CharField(
        max_length=300, help_text="Canonical token, or the https URL for live_url."
    )
    confidence = models.CharField(max_length=6, help_text="high or medium.")
    evidence = models.CharField(
        max_length=200,
        blank=True,
        help_text="Verbatim README excerpt or 'FILE: ...'; blank when privacy-filtered.",
    )

    class Meta:
        verbose_name = "project repo facet"
        verbose_name_plural = "project repo facets"
        ordering = ("enrichment_id", "key", "value")
        constraints = [
            models.UniqueConstraint(
                fields=["enrichment", "key", "value"], name="projrepofacet_uniq"
            )
        ]
        indexes = [models.Index(fields=["key", "value"], name="projrepofacet_kv_idx")]

    def __str__(self) -> str:
        return f"{self.enrichment_id}:{self.key}={self.value}"
