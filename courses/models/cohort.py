import re
import uuid
from collections.abc import Iterable
from datetime import date

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models, router, transaction
from django.db.models import Count, Q
from django.utils.functional import cached_property

from accounts.models import User
from core.ttl_cache import SharedTTLCache
from courses.catalog_facets import (
    CatalogLevel,
    CatalogTopic,
    course_duration_weeks,
    validate_catalog_fits,
    validate_catalog_tools,
)
from courses.course_state import span_weeks
from courses.curriculum_source_validators import validate_course_progression
from courses.genmedia_policy import UKRAINE_REGION_CHOICES
from courses.migration_validators import validate_registration_questions
from courses.random_names import generate_random_name

from .curriculum_import import (
    SOURCE_STABLE_ID_PATTERN,
    SourceProvenanceModel,
    source_provenance_constraint,
    source_stable_id_validator,
)
from .timing import TimingOwner


class CurriculumFormat(models.TextChoices):
    LEGACY = "legacy", "Legacy"
    MODULES = "modules", "Modules"
    SHARED = "shared", "Shared current curriculum"


class DeliveryMode(models.TextChoices):
    LIVE = "live", "Live"
    SELF_PACED = "self_paced", "Self-paced"


class CurriculumSource(models.TextChoices):
    CURRENT = "current", "Current"
    GITHUB_ARCHIVE = "github_archive", "GitHub archive"


#: A family length's module counts (``Course.prime_duration_weeks``), shared
#: across workers until a module, homework or edition is written.
_DURATION_COUNTS_CACHE: SharedTTLCache[
    tuple[tuple[int, int | None], ...], tuple[dict[int, int], dict[int, int]]
] = SharedTTLCache(
    "courses.family_duration_counts",
    ttl_seconds=3600,
    invalidated_by_labels=frozenset(
        {
            "courses.homework",
            "courses.sharedmodule",
            "courses.sharedcurriculum",
            "courses.cohort",
            "courses.course",
        }
    ),
)


class Course(SourceProvenanceModel):
    """Reusable course family shared by one or more dated cohorts."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(unique=True, blank=False)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    starting_point = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Optional learner starting point for the course landing page. "
            "Owned by the course repository when published there; preserved "
            "when an import omits it."
        ),
    )
    prerequisites = models.TextField(
        blank=True,
        default="",
        help_text="Prerequisite knowledge authored by the course repository.",
    )
    weekly_commitment = models.TextField(
        blank=True,
        default="",
        help_text=(
            "The weekly time a cohort asks, alone and short (e.g. "
            "'10–15 hours a week'). Cost is stated on its own, so never "
            "repeat 'Free' here. Owned by course.yaml "
            "weekly_commitment when the repository publishes it; preserved "
            "when an import omits it."
        ),
    )
    instructors = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
        help_text=(
            'The course\'s instructors in display order, [{"name", "url"}], '
            "from course.yaml instructors; preserved when an import omits it."
        ),
    )
    syllabus = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
        help_text="Ordered public syllabus entries imported from course.yaml.",
    )
    progression = models.JSONField(
        blank=True,
        default=list,
        help_text=(
            "Three ordered learner-journey scenes authored by the course repository."
        ),
        validators=[validate_course_progression],
    )
    outcome = models.TextField(blank=True, default="")
    newsletter_offer = models.ForeignKey(
        "core.NewsletterOffer", null=True, blank=True, on_delete=models.SET_NULL
    )
    hero_summary = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text=(
            "Optional answer-first summary, one or two sentences, drawn under "
            "the lede on the course family page. Curated in the database; "
            "never synced from the course repository."
        ),
    )
    project_summary = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text=(
            "What learners build in the course's final project, in a short "
            "paragraph, shown in the family landing's projects section. "
            "Authored by the course repository; preserved when an import "
            "omits it."
        ),
    )
    # The /courses catalogue's card fields and filters (site feedback 3.1).
    # Curated here or loaded by scripts/prod/import_course_catalog_facets.py;
    # never synced from the course repository.
    catalog_topic = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        choices=CatalogTopic.choices,
        help_text="Topic the /courses catalogue files this course under.",
    )
    catalog_level = models.CharField(
        max_length=16,
        blank=True,
        default="",
        db_default="",
        choices=CatalogLevel.choices,
        help_text="Whether a newcomer can start here, for the catalogue card and filter.",
    )
    catalog_duration_weeks = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Typical length of one cohort in weeks, for the catalogue card and filter.",
    )
    catalog_duration_from_cohort_dates = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "The family's stated length is its cohort's own span, start date to end "
            "date, instead of the length computed from its curriculum (modules and "
            "projects to pass). Off for every family until a cohort is confirmed to "
            "run that long."
        ),
    )
    catalog_hours_per_week = models.CharField(
        max_length=20,
        blank=True,
        default="",
        db_default="",
        help_text='Typical weekly time, e.g. "8–10"; shown as "8–10 hours a week".',
    )
    catalog_tools = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
        validators=[validate_catalog_tools],
        help_text='Up to five key tools, e.g. ["Docker", "dbt", "Spark"].',
    )
    catalog_project = models.CharField(
        max_length=160,
        blank=True,
        default="",
        db_default="",
        help_text='One line on what learners build, shown as "You will build ...".',
    )
    catalog_fits = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
        validators=[validate_catalog_fits],
        help_text=(
            'The "Which course fits me?" situations this course answers: '
            "new-to-data, developer, models, finance."
        ),
    )
    seo_title = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        help_text="Optional custom <title> (including brand suffix) for the course family page.",
    )
    seo_heading = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        help_text="Optional custom <h1> heading for the course family page.",
    )
    github_repo_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
        help_text="Optional repository shared by the course family.",
    )
    docs_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
        help_text="Optional documentation shared by the course family.",
    )
    faq_document_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
        help_text="Optional FAQ shared by the course family.",
    )
    social_media_hashtag = models.CharField(
        max_length=100,
        blank=True,
        help_text="The hashtag associated with the course family.",
    )
    visible = models.BooleanField(default=True)
    embedded_homework = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "Serve homework questions on the cohort-free module homework page "
            "(/courses/<course>/<module>/homework) and on anchored lessons, with "
            "inline autosave, one review-and-submit and practice mode. Off keeps "
            "the cohort homework pages as the only homework surface."
        ),
    )
    source_stable_id = models.CharField(  # noqa: DJ001 -- null identifies DB-managed rows.
        max_length=128,
        null=True,
        blank=True,
        validators=[source_stable_id_validator],
    )

    SOURCE_IDENTITY_FIELDS = ("source_content_id", "source_stable_id")

    def __str__(self):
        return self.title

    @property
    def short_title(self) -> str:
        """The family's short name ("ML Zoomcamp"): its SEO heading without the year.

        Used where the full title does not fit (a lesson's ``<title>``, the
        homework page's four-level trail on a phone); falls back to ``title``.
        """

        heading = re.sub(r"\s+\d{4}\s*$", "", self.seo_heading or "").strip()
        return heading or self.title

    @cached_property
    def duration_weeks(self) -> int | None:
        """The family's length in weeks, the one number every surface says.

        ``catalog_facets.course_duration_weeks`` over the records: the modules
        are the family's published shared curriculum modules (the "Modules"
        fact on its page), or, for a family without one, the reference
        cohort's homeworks, each a module; the projects to pass are that
        cohort's ``min_projects_to_pass``.  The reference cohort is the newest
        visible edition that has not finished, else the newest one.

        A family recorded with ``catalog_duration_from_cohort_dates`` states
        the reference cohort's span instead (``prime_duration_weeks``).
        """

        Course.prime_duration_weeks([(self, Cohort.objects.filter(course=self))])
        return self.__dict__["duration_weeks"]

    @staticmethod
    def prime_duration_weeks(families: Iterable[tuple["Course", Iterable["Cohort"]]]) -> None:
        """Set ``duration_weeks`` on each family from its cohorts, in two reads in all.

        The catalogue passes every family with the cohorts it already holds, so
        its cost does not grow with the number of families.  A family recorded
        with ``catalog_duration_from_cohort_dates`` takes the reference
        cohort's span and reads no curriculum for its length.
        """

        from courses.models.homework import Homework
        from courses.models.shared_curriculum import SharedModule

        pairs = [
            (
                family,
                max(
                    (cohort for cohort in cohorts if cohort.visible),
                    key=lambda cohort: (
                        not cohort.finished,
                        cohort.start_date is not None,
                        cohort.start_date or date.min,
                        cohort.pk,
                    ),
                    default=None,
                ),
            )
            for family, cohorts in families
        ]
        if not pairs:
            return

        def module_counts() -> tuple[dict[int, int], dict[int, int]]:
            shared: dict[int, int] = dict(
                SharedModule.objects.filter(
                    curriculum__course__in=[family.pk for family, _ in pairs],
                    published=True,
                    retired_at__isnull=True,
                )
                .values_list("curriculum__course")
                .annotate(count=Count("id"))
                .order_by()
            )
            homework_cohorts = [
                cohort.pk
                for family, cohort in pairs
                if cohort is not None and not shared.get(family.pk)
            ]
            homework: dict[int, int] = (
                dict(
                    Homework.objects.filter(course__in=homework_cohorts)
                    .exclude(title__icontains="[draft]")
                    .values_list("course")
                    .annotate(count=Count("id"))
                    .order_by()
                )
                if homework_cohorts
                else {}
            )
            return shared, homework

        # The counts change only with a module, homework or edition write: the
        # homepage and /courses read them once per change, not per request.
        shared, homework = _DURATION_COUNTS_CACHE.get_or_compute(
            tuple(
                (family.pk, cohort.pk if cohort is not None else None) for family, cohort in pairs
            ),
            module_counts,
        )
        for family, cohort in pairs:
            length = None
            if family.catalog_duration_from_cohort_dates and cohort is not None:
                # Owner, 2026-12-10: a cohort confirmed to run from its start
                # date to its end date is the family's length (DE Zoomcamp 2027
                # runs 12 weeks, 18 Jan to 12 Apr, through the final review;
                # its curriculum alone says 10).  Nothing dated to measure
                # falls through to the curriculum, as for every other family.
                length = span_weeks(cohort.start_date, cohort.end_date)
            if length is None:
                modules = shared.get(family.pk) or (homework.get(cohort.pk, 0) if cohort else 0)
                projects_to_pass = cohort.min_projects_to_pass if cohort is not None else 1
                length = course_duration_weeks(modules, projects_to_pass)
            family.__dict__["duration_weeks"] = length

    class Meta:
        db_table = "courses_course_family"
        constraints = [
            source_provenance_constraint(
                name="courses_course_source_complete",
                identity_fields=("source_content_id", "source_stable_id"),
            ),
            models.UniqueConstraint(
                fields=("source_content_id",),
                condition=Q(source_content_id__isnull=False),
                name="courses_course_source_content_uq",
            ),
            models.UniqueConstraint(
                fields=("source_stable_id",),
                condition=Q(source_stable_id__isnull=False),
                name="courses_course_source_stable_uq",
            ),
            models.CheckConstraint(
                condition=(
                    Q(source_stable_id__isnull=True)
                    | Q(source_stable_id__regex=SOURCE_STABLE_ID_PATTERN)
                ),
                name="courses_course_source_stable_ck",
            ),
        ]


# Literal path segments that already sit at a cohort identifier's URL
# position (``/courses/<family>/<segment>``) via the legacy edition-slug
# shim routes in ``courses/urls.py`` (``leaderboard``, ``dashboard``,
# ``enrollment``, ``projects``). A cohort identified with one of these would
# be permanently shadowed by the literal route and never resolve.
RESERVED_COHORT_IDENTIFIERS = frozenset(
    {
        "projects",
        "leaderboard",
        "enrollment",
        "dashboard",
    }
)


def _validate_cohort_identifier_available(
    *, course_id, identifier: str, cohort_pk=None
) -> None:
    """Raise ``ValidationError`` if ``identifier`` can't resolve unambiguously.

    Enforced from both ``clean()`` (forms) and ``save()`` (admin, ingestion
    scripts, management commands) so no creation path can leave a cohort
    identifier that collides with a reserved route segment or an existing
    shared-curriculum module slug in the same course family.
    """

    if not identifier:
        return
    if identifier in RESERVED_COHORT_IDENTIFIERS:
        raise ValidationError(
            {
                "identifier": (
                    f"{identifier!r} is a reserved course route segment and "
                    "cannot be used as a cohort identifier."
                )
            }
        )
    if not course_id:
        return
    from .shared_curriculum import SharedModule

    if SharedModule.objects.filter(
        curriculum__course_id=course_id, slug=identifier
    ).exists():
        raise ValidationError(
            {
                "identifier": (
                    f"{identifier!r} is already a shared module slug in this "
                    "course family."
                )
            }
        )


class Cohort(TimingOwner, SourceProvenanceModel):
    """One dated delivery of a reusable :class:`Course` family."""

    CurriculumFormat = CurriculumFormat

    slug = models.SlugField(unique=True, blank=False)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="cohorts",
    )
    identifier = models.SlugField(
        max_length=80,
        blank=True,
        default="",
        help_text=(
            "Stable public identifier for this cohort, such as '2026' "
            "or 'spring-2026'."
        ),
    )
    year = models.PositiveIntegerField(default=2026)
    title = models.CharField(max_length=200)
    curriculum_format = models.CharField(
        max_length=7,
        choices=CurriculumFormat.choices,
        default=CurriculumFormat.LEGACY,
        db_default=CurriculumFormat.LEGACY,
        help_text="The curriculum presentation used by this cohort.",
    )
    delivery_mode = models.CharField(
        max_length=12,
        choices=DeliveryMode.choices,
        default=DeliveryMode.LIVE,
        db_default=DeliveryMode.LIVE,
        help_text=(
            "How this cohort is delivered. A self-paced cohort reads the "
            "shared current curriculum with ungraded practice only; delivery "
            "is never overloaded with an archive value."
        ),
    )
    curriculum_source = models.CharField(
        max_length=15,
        choices=CurriculumSource.choices,
        default=CurriculumSource.CURRENT,
        db_default=CurriculumSource.CURRENT,
        help_text=(
            "Whether this cohort follows the current curriculum or is a "
            "GitHub-only archive of materially different, older material."
        ),
    )
    shared_curriculum = models.ForeignKey(
        "courses.SharedCurriculum",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cohorts",
        help_text=(
            "The course's current shared graph, used only by "
            "curriculum_format=shared cohorts and validated to belong to "
            "the cohort's course."
        ),
    )
    archive_notice_path = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        validators=[],
        help_text=(
            "Repository-relative POSIX path of the archive notice Markdown. "
            "Required together with the derived URL and commit for "
            "github_archive cohorts; absent for current ones."
        ),
    )
    archive_url = models.URLField(
        max_length=2048,
        blank=True,
        default="",
        help_text=(
            "The immutable GitHub blob URL of the archive notice, derived by "
            "the importer from the validated repository, the full incoming "
            "commit SHA, and the notice path."
        ),
    )
    archive_commit_sha = models.CharField(
        max_length=40,
        blank=True,
        default="",
        help_text="The full lowercase commit SHA the archive URL was derived from.",
    )

    description = models.TextField()
    outcome = models.TextField(blank=True, default="", db_default="")
    # How this cohort is delivered and what it promises, as the pages that
    # advertise it print them. These used to be page-owned constants in
    # core/home_content.py, which is how two generations of copy describing a
    # different cohort shipped on the homepage: nothing tied the words to the
    # cohort they claimed to describe. A cohort that has not been given promo
    # copy has none, and the panel simply omits it.
    delivery_format = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_default="",
        help_text="How this cohort is delivered, such as 'Online'.",
    )
    promo_summary = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="One-sentence summary shown where this cohort is advertised.",
    )
    featured = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "Show this cohort in the homepage's featured panel. At most one cohort "
            "can be featured; with none, the homepage shows no featured panel."
        ),
    )
    start_date = models.DateField(
        blank=True,
        null=True,
        help_text="The public start date for the course.",
    )
    end_date = models.DateField(
        blank=True,
        null=True,
        help_text="The public end date for the course.",
    )
    registration_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
        help_text="Optional external registration page for the course.",
    )
    github_repo_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
        help_text="Optional GitHub repository URL for the course.",
    )
    students = models.ManyToManyField(
        User, through="Enrollment", related_name="courses_enrolled"
    )

    social_media_hashtag = models.CharField(
        max_length=100,
        blank=True,
        help_text="The hashtag associated with the course for social media use.",
    )

    first_homework_scored = models.BooleanField(
        default=False,
        blank=False,
        help_text="Whether the first homework has been scored. "
        + "We use that for deciding whether to show the leaderboard.",
    )

    finished = models.BooleanField(
        default=False,
        blank=False,
        help_text="Whether the course has finished.",
    )

    min_projects_to_pass = models.IntegerField(
        default=1,
        blank=False,
        help_text="The minimum number of projects to pass the course.",
    )

    certificate_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date printed on this cohort's certificates. Empty: the last project's "
        "submission deadline in the certificate template's timezone.",
    )
    certificate_course_name = models.CharField(
        max_length=200,
        blank=True,
        help_text="Course name printed on this cohort's certificates. Empty: the cohort title.",
    )

    homework_problems_comments_field = models.BooleanField(
        default=False,
        help_text="Include field for problems and comments in homework",
    )

    project_passing_score = models.IntegerField(
        default=0,
        help_text="Minimum score required to pass any project in this course",
    )

    requires_registration_approval = models.BooleanField(
        default=False,
        help_text="Require an approved application for enrollment and submissions; materials stay public.",
    )

    visible = models.BooleanField(
        default=True,
        blank=False,
        help_text="Whether the course is visible in the course list. "
        + "Non-visible courses are still accessible via direct link.",
    )

    def __str__(self):
        return self.title

    @property
    def canonical_url_path(self) -> str:
        return f"/courses/{self.course.slug}/{self.identifier}"

    @property
    def legacy_workspace(self) -> bool:
        """A closed shared-curriculum cohort: its own classic pages, no current rail.

        The cohort-free module and lesson pages are the current edition; a
        finished cohort's homework and project pages keep the classic
        one-page form and link to the current edition instead of drawing its
        lesson rail.  Cohorts of any other curriculum format render as before.
        """

        return self.finished and self.curriculum_format == CurriculumFormat.SHARED

    def save(self, *args, **kwargs):
        # Existing copied fixtures create Cohort rows directly.  Keep that
        # construction ergonomic while the persisted schema remains a
        # required Course -> Cohort relationship.  Both the family slug and
        # title are derived mechanically from this cohort's own slug/title --
        # no reviewed table involved, no fact this method could get stale on.
        if self.course_id is None:
            family_slug = re.sub(r"-\d{4}$", "", self.slug)
            family_title = re.sub(r"\s+\d{4}$", "", self.title).strip()
            family, _ = Course.objects.get_or_create(
                slug=family_slug,
                defaults={"title": family_title or family_slug.replace("-", " ").title()},
            )
            self.course = family
            match = re.search(r"(?:-|\s)(\d{4})$", self.slug or self.title)
            if match and self.year == 2026:
                self.year = int(match.group(1))
        if not self.identifier:
            self.identifier = str(self.year)
        _validate_cohort_identifier_available(
            course_id=self.course_id, identifier=self.identifier, cohort_pk=self.pk
        )
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()

        if self.identifier:
            _validate_cohort_identifier_available(
                course_id=self.course_id, identifier=self.identifier, cohort_pk=self.pk
            )

        if self.start_date and self.end_date:
            if self.end_date < self.start_date:
                raise ValidationError(
                    {
                        "end_date": (
                            "End date cannot be earlier than start date."
                        )
                    }
                )
        errors: dict[str, str] = {}
        if self.shared_curriculum_id:
            if self.curriculum_format != CurriculumFormat.SHARED:
                errors["shared_curriculum"] = (
                    "Only shared-format cohorts reference the shared curriculum."
                )
            elif self.course_id and self.shared_curriculum.course_id != self.course_id:
                errors["shared_curriculum"] = (
                    "The shared curriculum must belong to the cohort's course."
                )
        if self.curriculum_format == CurriculumFormat.SHARED:
            if not self.shared_curriculum_id:
                errors["shared_curriculum"] = (
                    "A shared-format cohort names its course's shared curriculum."
                )
            if self.curriculum_source != CurriculumSource.CURRENT:
                errors["curriculum_source"] = (
                    "A shared-format cohort follows the current curriculum."
                )
        if self.curriculum_source == CurriculumSource.GITHUB_ARCHIVE:
            if not (self.archive_notice_path and self.archive_url and self.archive_commit_sha):
                errors["archive_notice_path"] = (
                    "A github_archive cohort stores its notice path plus the "
                    "derived archive URL and commit SHA."
                )
            if self.pk and self.shared_module_placements.exists():
                errors["curriculum_source"] = (
                    "An archive cohort has no shared module placements."
                )
        elif any(
            (self.archive_notice_path, self.archive_url, self.archive_commit_sha)
        ):
            errors["archive_notice_path"] = (
                "Archive identity fields belong only to github_archive cohorts."
            )
        if errors:
            raise ValidationError(errors)

    class Meta:
        db_table = "courses_course"
        constraints = [
            models.UniqueConstraint(
                fields=("featured",),
                condition=Q(featured=True),
                name="courses_cohort_single_featured",
            ),
            models.UniqueConstraint(
                fields=("course", "year"),
                name="courses_cohort_course_year_unique",
            ),
            models.UniqueConstraint(
                fields=("course", "identifier"),
                name="courses_cohort_course_identifier_unique",
            ),
            models.CheckConstraint(
                condition=Q(curriculum_format__in=CurriculumFormat.values),
                name="courses_cohort_curriculum_format_valid",
            ),
            models.CheckConstraint(
                condition=Q(delivery_mode__in=DeliveryMode.values),
                name="courses_cohort_delivery_mode_valid",
            ),
            models.CheckConstraint(
                condition=Q(curriculum_source__in=CurriculumSource.values),
                name="courses_cohort_curriculum_source_valid",
            ),
            models.CheckConstraint(
                condition=(
                    (
                        Q(curriculum_source=CurriculumSource.GITHUB_ARCHIVE)
                        & ~Q(archive_notice_path="")
                        & ~Q(archive_url="")
                        & Q(archive_commit_sha__regex="^[0-9a-f]{40}$")
                    )
                    | (
                        Q(curriculum_source=CurriculumSource.CURRENT)
                        & Q(archive_notice_path="")
                        & Q(archive_url="")
                        & Q(archive_commit_sha="")
                    )
                ),
                name="courses_cohort_archive_identity_ck",
            ),
            source_provenance_constraint(name="courses_cohort_source_complete"),
            models.UniqueConstraint(
                fields=("course", "source_content_id"),
                condition=Q(source_content_id__isnull=False),
                name="courses_cohort_source_content_uq",
            ),
        ]


HISTORICAL_CAMPAIGN_PREFIX = "historical-"


class RegistrationCampaign(models.Model):
    slug = models.SlugField(unique=True, blank=False)
    title = models.CharField(max_length=200)
    edition_label = models.CharField(
        max_length=200,
        blank=True,
        help_text="Displayed cohort label, for example '2026 cohort'.",
    )
    current_course = models.ForeignKey(
        Cohort,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="registration_campaigns",
        help_text="Course edition currently promoted by this form.",
    )
    owning_course = models.ForeignKey(
        "courses.Course",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        help_text=(
            "The course family of the last cohort this campaign promoted. "
            "Recorded by save() and kept after registration stops, so the "
            "family's operators keep access while no cohort is open."
        ),
    )
    is_active = models.BooleanField(default=True)

    registration_baseline_cohort = models.ForeignKey(
        Cohort,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=(
            "The cohort the baseline count below was recorded for. A "
            "campaign that has rotated to promote a different cohort since "
            "no longer applies it -- a baseline recorded for a finished "
            "edition never carries onto whatever cohort registers next."
        ),
    )
    registration_baseline_count = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text=(
            "Registrations that happened before this campaign's Course"
            "Registration rows existed (a one-time recorded historical "
            "figure, e.g. from a legacy CMP export). Zero for a campaign "
            "whose registrations are all native rows."
        ),
    )
    registration_native_start_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When native CourseRegistration rows became the complete "
            "record for this campaign. Only registrations at or after "
            "this instant are added to the baseline above; unset when "
            "there is no baseline to protect against double-counting."
        ),
    )

    marketing_markdown = models.TextField(blank=True)
    meta_description = models.TextField(blank=True)
    hero_image_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
    )
    video_url = models.URLField(
        blank=True,
        validators=[URLValidator()],
    )
    requires_approval = models.BooleanField(
        default=False,
        help_text=(
            "Application-style registration: seats are limited and each "
            "registration waits for review instead of confirming a place."
        ),
    )
    application_notice = models.TextField(
        blank=True,
        help_text=(
            "Short disclaimer shown above the registration form, for "
            "example seat limits and the level expected. Shown only when "
            "the campaign requires approval."
        ),
    )
    registration_questions = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        validators=[validate_registration_questions],
        help_text=(
            "Course-specific questions asked at registration, on top of the "
            "shared learner profile. Empty asks none (an approval campaign "
            "then asks the application questions)."
        ),
    )
    suggested_campaigns = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="suggested_by",
        help_text=(
            "Other courses to suggest after someone registers here, "
            "ahead of the automatic soonest-start fallback. See "
            "_docs/runbooks/cross-sell.md."
        ),
    )
    exclude_from_suggestions = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Never suggest this campaign after another registration.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["title", "slug"]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        """Save, and attach waiting registrations when a new cohort is opened.

        Registrations taken while the campaign promoted no cohort are saved
        without one; pointing ``current_course`` at a cohort (Studio's
        lifecycle, the campaign form, the admin, the staff API, the CMP
        import) attaches them to it, once, the way CMP does.  A finished
        cohort never collects a waiting list.  See
        :mod:`courses.services.registration_attach`.
        """

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        update_fields = kwargs.get("update_fields")
        newly_promoted = None
        if self.current_course_id is not None and (
            update_fields is None or "current_course" in update_fields
        ):
            previous_course_id = None
            if self.pk is not None:
                previous_course_id = (
                    type(self)
                    ._base_manager.using(using)
                    .filter(pk=self.pk)
                    .values_list("current_course_id", flat=True)
                    .first()
                )
            if previous_course_id != self.current_course_id:
                newly_promoted = self.current_course
        if newly_promoted is not None and newly_promoted.course_id is not None:
            self.owning_course_id = newly_promoted.course_id
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "owning_course"}
        if newly_promoted is None or newly_promoted.finished:
            super().save(*args, **kwargs)
            return

        from courses.services.registration_attach import attach_unlinked_registrations

        from courses.services.self_paced import queue_rollover

        with transaction.atomic(using=using):
            super().save(*args, **kwargs)
            attach_unlinked_registrations(self, newly_promoted, apply=True, using=using)
            # The rolled-over rows get their live enrollment and "the cohort
            # is announced" email in one durable job (owner decision 2026-12-09).
            queue_rollover(self, newly_promoted, using=using)


class CourseRegistration(models.Model):
    class HeardFrom(models.TextChoices):
        FRIEND = "friend", "A friend or colleague recommended it"
        GOOGLE = "google", "Google search"
        YOUTUBE = "youtube", "YouTube"
        LINKEDIN = "linkedin", "LinkedIn"
        X = "x", "X (Twitter)"
        NEWSLETTER = "newsletter", "DataTalks.Club newsletter"
        PODCAST = "podcast", "A podcast"
        OTHER = "other", "Other"

    class Role(models.TextChoices):
        DATA_ENGINEER = "data_engineer", "Data Engineer"
        DATA_SCIENTIST = "data_scientist", "Data Scientist"
        DATA_ANALYST = "data_analyst", "Data Analyst"
        ML_ENGINEER = "ml_engineer", "ML Engineer"
        SOFTWARE_ENGINEER_BACKEND = (
            "software_engineer_backend",
            "Software Engineer (Backend)",
        )
        SOFTWARE_ENGINEER_OTHER = (
            "software_engineer_other",
            "Software Engineer (Frontend, Test, etc)",
        )
        STUDENT_STEM = "student_stem", "Student (STEM)"
        STUDENT_NON_STEM = "student_non_stem", "Student (Non-STEM)"
        FOUNDER_CTO = "founder_cto", "Founder/CTO"
        MLOPS_PLATFORM = "mlops_platform", "MLOps/Platform Engineer"
        OTHER = "other", "Other"

    class YearsExperience(models.TextChoices):
        LESS_THAN_1 = "lt1", "<1"
        ONE_TO_THREE = "1_3", "1–3"
        THREE_TO_SIX = "3_6", "3–6"
        SIX_PLUS = "6plus", "6+"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    campaign = models.ForeignKey(
        RegistrationCampaign,
        on_delete=models.CASCADE,
        related_name="registrations",
    )
    course = models.ForeignKey(
        Cohort,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="registrations",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        # D5.1: the shared cb_coursework.CourseRegistration claims the bare
        # "course_registrations" accessor; nothing site-side reads the
        # reverse relation, so the site table's accessor is prefixed.
        related_name="site_course_registrations",
    )

    email = models.EmailField()
    email_normalized = models.EmailField(editable=False)
    name = models.CharField(max_length=255)
    company_name = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=100)
    region = models.CharField(max_length=100)
    ukraine_region = models.CharField(
        max_length=32,
        choices=UKRAINE_REGION_CHOICES,
        blank=True,
        default="",
        help_text="Region selected when applying from Ukraine for the generative media course.",
    )
    role = models.CharField(max_length=40, choices=Role.choices)
    experience = models.TextField(blank=True, default="")
    years_experience = models.CharField(
        max_length=10,
        choices=YearsExperience.choices,
        blank=True,
        default="",
        help_text="Years of professional software or ML experience.",
    )
    motivation = models.TextField(blank=True, default="")
    linkedin_url = models.URLField(blank=True, default="")
    github_url = models.URLField(blank=True, default="")
    prereq_python = models.BooleanField(default=False)
    prereq_docker = models.BooleanField(default=False)
    prereq_http_apis = models.BooleanField(default=False)
    prereq_cli = models.BooleanField(default=False)
    comment = models.TextField(blank=True)
    accepted_newsletter = models.BooleanField(default=False)
    accepted_nebius_sharing = models.BooleanField(
        default=False,
        help_text=(
            "Optional: share the email with Nebius B.V. so it can send "
            "Nebius credits after Homework 2."
        ),
    )
    email_confirmed = models.BooleanField(
        default=False,
        help_text=(
            "Whether the registrant clicked the email confirmation link "
            "(double opt-in)."
        ),
    )
    email_confirmation_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        default=None,
        unique=True,
        help_text=(
            "Secret token for the email confirmation link. Null for rows "
            "confirmed by the backfill migration."
        ),
    )
    email_confirmation_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the latest confirmation email was sent.",
    )
    email_confirmation_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the email confirmation link was clicked.",
    )
    email_confirmation_resend_count = models.PositiveIntegerField(
        default=0,
        help_text=(
            "How many confirmation emails were sent "
            "(initial send counts as the first)."
        ),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_default=Status.PENDING,
        help_text=(
            "Review state for application-style campaigns. Open campaigns "
            "approve on submit; campaigns that require approval stay pending "
            "until an operator reviews them. Never auto-enrolls: enrollment "
            "is a separate row."
        ),
    )
    auto_approved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When nightly policy auto-approved this registration.",
    )

    source = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        db_index=True,
        help_text=(
            "How the registration arrived: empty for the plain form, "
            "'xsell' for a one-click suggestion, 'xsell-link'/'xsell-email' "
            "for a suggestion link from the success page or email."
        ),
    )
    heard_from = models.CharField(
        max_length=16, choices=HeardFrom.choices, blank=True, default="", db_default=""
    )
    heard_from_other = models.CharField(max_length=255, blank=True, default="", db_default="")
    referred_by = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="cross_sell_registrations",
        help_text="The registration whose success page suggested this one.",
    )

    rollover = models.BooleanField(
        default=True,
        help_text=(
            "For a registration made while the campaign promotes no cohort "
            "(course empty): move it into the next live cohort when one is "
            "opened (courses.services.self_paced). Only confirmed rows are "
            "enrolled and emailed."
        ),
    )
    rolled_over_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When opening a cohort rolled this confirmed registration into it.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["campaign", "email_normalized"]
        ordering = ["-created_at"]
        indexes = [
            # The member's own registrations are found by address as well as by
            # account (a registration can predate the account); the unique pair
            # above leads with the campaign, so it cannot serve that lookup.
            models.Index(fields=["email_normalized"], name="courses_reg_email_norm_idx"),
            # Public campaign/cohort registration counts and recent-registration
            # listings filter by (campaign, course) and order by -created_at.
            models.Index(
                fields=["campaign", "course", "-created_at"],
                name="courses_reg_camp_course_dt_idx",
            ),
            # The cohort page and dashboard count distinct registrant addresses
            # per cohort; the pair answers that from the index alone.
            models.Index(
                fields=["course", "email_normalized"],
                name="courses_reg_course_email_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        raw_email = self.email or ""
        email_stripped = raw_email.strip()
        self.email_normalized = email_stripped.lower()
        # Only a new row takes the campaign's cohort: a saved row with no
        # cohort is a "next cohort" registration, which only the rollover job
        # (or the learner) moves into a cohort.
        if self._state.adding and self.campaign and self.course_id is None:
            self.course = self.campaign.current_course
        super().save(*args, **kwargs)

    @property
    def confirmation_management_token(self):
        from courses.registration_confirmation import management_token

        return management_token(self)

    def __str__(self):
        return f"{self.email_normalized} registered for {self.campaign}"


def resolve_leaderboard_display_name(
    *,
    display_public_profile: bool,
    enrollment_display_name: str,
    profile_name: str | None = None,
    user_full_name: str | None = None,
) -> str:
    """Return the public display name for an enrollment.

    Anonymous by default (``display_public_profile=False``): returns the
    enrollment's ``display_name`` (the generated pseudonym or per-course
    handle). When de-anonymized (``display_public_profile=True``): reads
    directly from the learner's account profile (``LearnerProfile.certificate_name``
    first, then ``User.get_full_name()``), falling back cleanly to
    ``enrollment_display_name`` if those profile fields are empty.
    """
    if display_public_profile:
        for candidate in (profile_name, user_full_name):
            cleaned = (candidate or "").strip()
            if cleaned:
                return cleaned
    return enrollment_display_name


class Enrollment(models.Model):
    class Meta:
        unique_together = ["student", "course"]
        indexes = [
            # Course pages count issued certificates per cohort family; a partial
            # index over non-empty certificate_url turns that into an index-only
            # scan over the ~10% of rows that have a certificate.
            models.Index(
                fields=["course"],
                condition=models.Q(certificate_url__isnull=False)
                & ~models.Q(certificate_url=""),
                name="courses_enr_cert_course_idx",
            ),
        ]

    student = models.ForeignKey(User, on_delete=models.CASCADE)
    course = models.ForeignKey(Cohort, on_delete=models.CASCADE)
    enrollment_date = models.DateTimeField(auto_now_add=True)

    display_name = models.CharField(
        verbose_name="Leaderboard name", max_length=255, blank=True,
        help_text="Name on the leaderboard"
    )
    display_on_leaderboard = models.BooleanField(default=True)
    display_public_profile = models.BooleanField(default=False)

    position_on_leaderboard = models.IntegerField(
        blank=True, null=True, default=None
    )

    certificate_name = models.CharField(
        verbose_name="Certificate name",
        max_length=255,
        blank=True,
        null=True,
        help_text="Your actual name that will appear on your certificate"
    )

    total_score = models.IntegerField(default=0)

    certificate_url = models.CharField(
        max_length=255, null=True, blank=True
    )

    disable_learning_in_public = models.BooleanField(
        default=False,
        verbose_name="Disable learning in public",
        help_text="When enabled, all learning in public scores are removed and future submissions are not counted"
    )

    @property
    def public_display_name(self) -> str:
        if not self.display_public_profile:
            return self.display_name
        from courses.models.learner_profile import learner_profile_for

        profile = learner_profile_for(self.student)
        profile_name = profile.certificate_name if profile is not None else None
        user_full_name = self.student.get_full_name() if self.student_id else ""
        return resolve_leaderboard_display_name(
            display_public_profile=True,
            enrollment_display_name=self.display_name,
            profile_name=profile_name,
            user_full_name=user_full_name,
        )

    def save(self, *args, **kwargs):
        if not self.display_name:
            self.display_name = generate_random_name()

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.student} enrolled in {self.course}"


class LeaderboardComplaint(models.Model):
    class IssueType(models.TextChoices):
        LEARNING_IN_PUBLIC = (
            "learning_in_public",
            "Incorrect learning in public links",
        )
        HOMEWORK = "homework", "Incorrect homework"
        PROJECT = "project", "Incorrect project"
        OTHER = "other", "Other leaderboard issue"

    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.CASCADE,
        related_name="complaints",
    )
    reporter = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        # D5.1: cb_coursework.LeaderboardComplaint claims the bare accessors;
        # nothing site-side reads either reverse relation, so the site
        # table's accessors are prefixed.
        related_name="site_leaderboard_complaints",
    )
    issue_type = models.CharField(
        max_length=32,
        choices=IssueType.choices,
    )
    description = models.TextField()
    resolved = models.BooleanField(default=False)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="site_resolved_leaderboard_complaints",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["resolved", "-created_at"]

    def __str__(self):
        return (
            f"{self.get_issue_type_display()} for "
            f"{self.enrollment.display_name}"
        )


class CohortBuildItem(models.Model):
    """One thing a learner ends up holding at the end of a cohort module.

    The featured-cohort panel lists these in order under "What you'll build".
    They are rows rather than a list in code because they describe a specific
    cohort's specific modules, and the previous page-owned tuple could not say
    which cohort it belonged to -- so it kept outliving the cohort it described.
    """

    cohort = models.ForeignKey(
        Cohort, on_delete=models.CASCADE, related_name="build_items"
    )
    text = models.CharField(max_length=500)
    position = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ("cohort_id", "position")
        constraints = [
            models.UniqueConstraint(
                fields=("cohort", "position"), name="courses_cohort_build_item_position_unique"
            ),
            models.CheckConstraint(
                condition=Q(text__gt=""), name="courses_cohort_build_item_text_nonempty"
            ),
        ]

    def __str__(self) -> str:
        return self.text
