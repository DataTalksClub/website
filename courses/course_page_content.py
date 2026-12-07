"""Editorial composition for the redesigned public course pages.

The cohort page renders the "6b" mockup of the design system
(DataTalksClub/website#179) and the family landing page the course-page mock of
2026-09. Every fact either page shows — title, description, dates, deadlines,
module titles, submission state, and counts — is read from the course records
and their homework and project rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.utils.html import format_html, linebreaks
from django.utils.safestring import mark_safe

from courses.course_schedule_rows import merged_project_value, tidy_schedule_rows


@dataclass(frozen=True, slots=True)
class CourseSpec:
    """One label-and-value fact: over its value in a fact strip, beside it in a dateline."""

    label: str
    value: str
    classes: str = ""


# How the family landing writes a span: compact, like the mock's register card —
# "Sep 14 — Jan 25, 2027" inside one year, "Sep 14, 2026 — Jan 25, 2027" across two.
FAMILY_DATE_FORMAT = "%b %-d, %Y"


def family_date_span(start: Any, end: Any) -> str:
    """Return a cohort's run as one compact span, weekday-free."""

    if start.strftime("%Y") == end.strftime("%Y"):
        return f"{start.strftime('%b %-d')} — {end.strftime(FAMILY_DATE_FORMAT)}"
    return f"{start.strftime(FAMILY_DATE_FORMAT)} — {end.strftime(FAMILY_DATE_FORMAT)}"


@dataclass(frozen=True, slots=True)
class CourseModule:
    """One unit of course work: a homework or a project, in deadline order.

    The page draws homework and projects as two tables of their own rows, so this
    numbering is no longer rendered; it is how the learner's submitted-module count
    below is taken across both lists at once.
    """

    number: str
    kind: str
    item: Any


def course_modules(homeworks: list, projects: list) -> tuple[CourseModule, ...]:
    """Number the course's homework and project rows as one continuous module list.

    The page shows homework first and projects after, which is the order the two
    context builders already return and the order the two tables render.
    """

    modules: list[CourseModule] = []
    for kind, items in (("homework", homeworks), ("project", projects)):
        for item in items:
            modules.append(
                CourseModule(
                    number=f"{len(modules) + 1:02d}",
                    kind=kind,
                    item=item,
                )
            )
    return tuple(modules)


@dataclass(frozen=True, slots=True)
class SubmissionProgress:
    """How much of the course this signed-in learner has handed in."""

    submitted: int
    total: int
    percent: int


def submission_progress(modules: tuple[CourseModule, ...]) -> SubmissionProgress | None:
    """Return the learner's own submitted-module count, or ``None`` when there is nothing to count.

    Every number comes from the same ``submitted`` flag the module rows render, so the bar can
    never disagree with the list above it.
    """

    total = len(modules)
    if not total:
        return None
    submitted = sum(1 for module in modules if getattr(module.item, "submitted", False))
    return SubmissionProgress(
        submitted=submitted,
        total=total,
        percent=round(submitted * 100 / total),
    )


@dataclass(frozen=True, slots=True)
class FamilyEditionRow:
    """One edition card on the family landing's strip, with its honest state."""

    cohort: Any
    state_words: str
    state_pill_class: str


def family_edition_rows(
    editions: list,
    registration_cohort: Any,
    today: date,
) -> tuple[FamilyEditionRow, ...]:
    """Name each visible edition's state from its own record.

    The edition a campaign is actively promoting reads "registration open" only
    while it genuinely hasn't started yet — the same reading
    ``courses.views.dashboard_context.dashboard_lifecycle_status`` gives one
    cohort's own hero pill. Once its start date has passed, the promoted
    edition is "in progress" like any other, because the campaign still
    pointing at it doesn't make the cohort any less under way. A self-paced
    edition says so; any other dated edition reads against today. Anything the
    data cannot place draws no pill at all rather than a guess, and the words
    are the state — the pill colour only reinforces them.
    """

    rows: list[FamilyEditionRow] = []
    for edition in editions:
        cohort = edition.cohort
        is_promoted = registration_cohort is not None and cohort.pk == registration_cohort.pk
        started = bool(cohort.start_date) and cohort.start_date <= today
        if is_promoted and not started:
            words, variant = "registration open", "open"
        elif getattr(cohort, "delivery_mode", "") == "self_paced":
            words, variant = "self-paced", ""
        elif cohort.end_date and cohort.end_date < today:
            words, variant = "finished", "wait"
        elif started:
            words, variant = "in progress", "live"
        else:
            words, variant = "", ""
        rows.append(
            FamilyEditionRow(
                cohort=cohort,
                state_words=words,
                state_pill_class=f"status-pill-{variant}" if variant else "",
            )
        )
    return tuple(rows)


def split_current_edition(
    rows: tuple[FamilyEditionRow, ...],
) -> tuple[FamilyEditionRow | None, tuple[FamilyEditionRow, ...]]:
    """Pull the one edition that's actually live right now out of the strip.

    Owner feedback (2026-09): a visitor doesn't need "finished" or "in
    progress" spelled out on every card -- the cohort that's open for
    registration or already under way is the one worth a prominent card of
    its own, and everything else is honestly just "previous cohorts", no
    per-card state word required.
    """

    current = next(
        (row for row in rows if row.state_words in ("registration open", "in progress")),
        None,
    )
    previous = tuple(row for row in rows if row is not current)
    return current, previous


def family_registration_specs(
    cohort: Any,
    registered: int | None,
) -> tuple[CourseSpec, ...]:
    """The registration card's dashed fact rows, only from dates and counts that exist."""

    specs: list[CourseSpec] = []
    if cohort is not None and cohort.start_date and cohort.end_date:
        specs.append(
            CourseSpec(
                "runs",
                family_date_span(cohort.start_date, cohort.end_date),
            )
        )
    # An empty count is not a fact worth a row: "0 people" reads as a warning.
    if registered:
        specs.append(CourseSpec("registered", f"{registered} people"))
    return tuple(specs)


@dataclass(frozen=True, slots=True)
class FamilyProjectAttempt:
    """One dated attempt of a grouped syllabus project, read from its Project row."""

    title: str
    url: str = ""
    submission_due: Any = None
    peer_review_due: Any = None


@dataclass(frozen=True, slots=True)
class FamilySyllabusRow:
    """One row of the family landing's syllabus band, module or project alike.

    ``is_project`` marks a real peer-reviewed project (midterm or capstone)
    interleaved into the same list at its real chronological slot.  It is
    drawn with the module rows' own component; only the index column reads
    as a project marker instead of a number.  The attempts of one project
    ("Project Attempt 1", "Attempt 2", "Last Project Attempt") are collapsed
    into one row whose ``attempts`` carry each attempt's own title, link and
    deadlines (see ``merge_syllabus_rows_with_projects``).
    """

    index: str
    title: str
    summary: str = ""
    url: str = ""
    is_project: bool = False
    attempts: tuple[FamilyProjectAttempt, ...] = ()
    brief_url: str = ""


# Curriculum modules and homework both arrive titled "Module 1: Agentic RAG"
# or "Homework 3: Orchestration"; the row's own mono index already says the
# number, so the spoken prefix would repeat it.
_UNIT_TITLE_PREFIX = re.compile(r"^(?:module|homework)\s+\d+\s*:\s*", re.IGNORECASE)

# A summary field that holds only a link is a pointer, not a description: the
# imported homework and project rows often carry their instructions URL there.
_BARE_URL = re.compile(r"^https?://\S+$")

# The words that distinguish one attempt of a project from the next
# ("Project Attempt 1", "Last Project Attempt", "Capstone 2",
# "Capstone Project (Attempt 1)", "Project 3rd attempt").  What is left is the
# project itself, which is what the attempts of one project share.
_ATTEMPT_MARKERS = re.compile(
    r"\((?:[^)]*\battempt\b[^)]*)\)|\b(?:attempt|last|final)\b|\b\d+(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
GROUPED_PROJECT_FALLBACK_TITLE = "Project"
_PARENTHETICAL_ATTEMPT = re.compile(r"\s*\([^)]*\battempt\b[^)]*\)", re.IGNORECASE)


_MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s")
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MARKDOWN_LINE_MARKER = re.compile(r"^\s*(?:>+|[-*+]|\d+[.)])\s+", re.MULTILINE)
_MARKDOWN_EMPHASIS = re.compile(r"(\*\*|__|\*|`)")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def plain_summary(text: str, *, first_sentence: bool = False) -> str:
    """A one-line summary as plain text: Markdown never reaches a template.

    Text that opens with a heading is a document body, not a summary, so it
    yields nothing.  Otherwise links keep their words, images, quote and list
    markers and emphasis go, and whitespace collapses; ``first_sentence``
    keeps only the opening sentence.
    """

    if not text or _MARKDOWN_HEADING.match(text):
        return ""
    plain = _MARKDOWN_IMAGE.sub("", text)
    plain = _MARKDOWN_LINK.sub(r"\1", plain)
    plain = _MARKDOWN_LINE_MARKER.sub("", plain)
    plain = _MARKDOWN_EMPHASIS.sub("", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    if first_sentence:
        plain = _SENTENCE_END.split(plain, maxsplit=1)[0]
    return plain


def _usable_summary(text: str) -> str:
    summary = plain_summary((text or "").strip())
    if not summary or _BARE_URL.match(summary):
        return ""
    return summary


def project_base_title(title: str) -> str:
    """The project an attempt belongs to: its title without the attempt words."""

    base = _ATTEMPT_MARKERS.sub(" ", title or "")
    return re.sub(r"\s+", " ", base).strip(" -–—:·,.")


def family_syllabus_rows(
    units: list,
    *,
    urls: list[str] | None = None,
) -> tuple[FamilySyllabusRow, ...]:
    """Number the family's syllabus units in teaching order.

    A unit is a shared-curriculum module when the course's import created one,
    otherwise a homework row of the front cohort; both carry a title and,
    optionally, a one-line summary.  A unit the data cannot summarise -- or
    whose summary is only a link -- is a title-only row rather than a padded
    one.
    """

    rows = []
    destinations = urls or [""] * len(units)
    for position, (unit, url) in enumerate(zip(units, destinations, strict=True), start=1):
        title = _UNIT_TITLE_PREFIX.sub("", unit.title).strip()
        rows.append(
            FamilySyllabusRow(
                index=f"{position:02d}",
                title=title,
                summary=_usable_summary(
                    getattr(unit, "summary", "") or getattr(unit, "description", "") or ""
                ),
                url=url,
            )
        )
    return tuple(rows)


def _project_group_row(projects: list, urls: list[str]) -> FamilySyllabusRow:
    """Collapse the attempts of one project into a single syllabus row."""

    first = projects[0]
    base = project_base_title(first.title)
    description = (getattr(first, "description", "") or "").strip()
    # A project's description is often its whole brief in Markdown; the row
    # shows one plain sentence of it, or nothing when it is a document.
    summary = _usable_summary(
        plain_summary(_PARENTHETICAL_ATTEMPT.sub("", description), first_sentence=True)
    )
    if len(summary.split()) < 2:
        # A one-word placeholder ("TBA") says nothing about the project.
        summary = ""
    instruction_urls = [getattr(project, "instructions_url", "") or "" for project in projects]
    brief_url = next((url for url in instruction_urls if url), "") or (
        description if _BARE_URL.match(description) else ""
    )
    attempts = tuple(
        FamilyProjectAttempt(
            title=project.title,
            url=url,
            submission_due=getattr(project, "submission_due_date", None),
            peer_review_due=getattr(project, "peer_review_due_date", None),
        )
        for project, url in zip(projects, urls, strict=True)
    )
    return FamilySyllabusRow(
        index="",
        # Attempts titled by nothing but their attempt words ("Attempt 1",
        # "Attempt 2") name no project; the row is then simply the project.
        title=(base or GROUPED_PROJECT_FALLBACK_TITLE) if len(projects) > 1 else first.title,
        summary=summary,
        url=urls[0] if len(projects) == 1 else "",
        is_project=True,
        attempts=attempts,
        brief_url=brief_url,
    )


def merge_syllabus_rows_with_projects(
    unit_rows: tuple[FamilySyllabusRow, ...],
    unit_due_dates: list,
    projects: list,
    project_urls: list[str],
) -> tuple[FamilySyllabusRow, ...]:
    """Interleave the family's real projects into the numbered unit list.

    Attempts of one project -- rows whose titles differ only by their attempt
    words -- are first collapsed into one row, so "Project Attempt 1",
    "Project Attempt 2" and "Last Project Attempt" read as one project with
    three deadlines.  Each project (midterm or capstone alike) is then
    positioned by real chronology, not merely appended after the modules: it
    lands right after the last unit whose own due date is no later than the
    project's first submission deadline. Only units the caller can date are
    used to decide a position -- a unit ``unit_due_dates`` has no date for
    (``None``) keeps its own place in the list but is not itself a candidate
    boundary. A project that genuinely predates every dated unit sits ahead of
    the first one; a project the caller cannot date at all, or a syllabus with
    no dated units to compare against, falls back to the list's end.

    ``project_urls`` is positional, the same contract ``family_syllabus_rows``
    already uses for ``urls``.
    """

    groups: dict[str, tuple[list, list[str]]] = {}
    for project, url in zip(projects, project_urls, strict=True):
        key = project_base_title(project.title).casefold()
        members, urls = groups.setdefault(key, ([], []))
        members.append(project)
        urls.append(url)

    dated_units = [(index, due) for index, due in enumerate(unit_due_dates) if due is not None]
    last_index = len(unit_rows) - 1
    insert_after: dict[int, list[FamilySyllabusRow]] = {}
    for members, urls in groups.values():
        row = _project_group_row(members, urls)
        due = getattr(members[0], "submission_due_date", None)
        if due is None or not dated_units:
            after_index = last_index
        else:
            after_index = -1
            for index, unit_due in dated_units:
                if unit_due <= due:
                    after_index = index
                else:
                    break
        insert_after.setdefault(after_index, []).append(row)

    merged: list[FamilySyllabusRow] = list(insert_after.get(-1, []))
    for position, row in enumerate(unit_rows):
        merged.append(row)
        merged.extend(insert_after.get(position, []))
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class FamilyStory:
    """One graduate quote on the family landing, with its checkable attribution.

    ``role_before``/``role_after``/``elapsed`` mirror the Testimonial model:
    optional, because not every real quote states a role transition, and the
    shared story card must not invent one when they are empty.
    """

    name: str
    quote: str
    attribution: str = ""
    portrait_url: str = ""
    source_url: str = ""
    role_before: str = ""
    role_after: str = ""
    elapsed: str = ""


def family_story_rows(testimonials) -> tuple[FamilyStory, ...]:
    """Flatten published course testimonials into the rows the band renders."""

    return tuple(
        FamilyStory(
            name=testimonial.name,
            quote=testimonial.quote,
            attribution=testimonial.attribution,
            portrait_url=testimonial.portrait_url,
            source_url=testimonial.source_url,
            role_before=testimonial.role_before,
            role_after=testimonial.role_after,
            elapsed=testimonial.elapsed,
        )
        for testimonial in testimonials
    )


@dataclass(frozen=True, slots=True)
class FamilyProjectCard:
    """One project of the edition the gallery band shows."""

    cohort: Any
    project: Any


def family_project_cards(editions: list) -> tuple[FamilyProjectCard, ...]:
    """The projects of the newest visible edition that actually holds some.

    ``editions`` arrives newest first, as the family landing's other bands read
    it, so the scan stops at the first edition whose project list is not empty
    and the gallery always shows one cohort's work rather than a mixture.
    """

    for edition in editions:
        if edition.projects:
            return tuple(
                FamilyProjectCard(cohort=edition.cohort, project=project)
                for project in edition.projects
            )
    return ()


@dataclass(frozen=True, slots=True)
class FamilyOutcomeStat:
    """One number in the family landing's honest outcome strip."""

    value: str
    label: str


def family_outcome_stats(
    enrolled_count: int,
    certificate_count: int,
    submission_count: int,
    since_year: int | None,
    *,
    registration_count: int | None = None,
    cohort_count: int = 0,
) -> tuple[FamilyOutcomeStat, ...]:
    """The family's published participation/outcome numbers, only for what the data has.

    A campaign's published registration aggregate is the leading count when
    available. Otherwise the page falls back to live enrollment rows across
    the family's visible cohorts -- a real, non-fabricated proxy for
    participation, but not the same underlying record as a campaign
    ``CourseRegistration``, so it is worded as "sign ups" rather than
    reusing the word "registrations" for a different query. No estimate or
    rounding is introduced. A family with neither a published registration
    count nor an enrollment has nothing honest to show, so the whole strip
    is omitted -- adding the cohorts count below does not change this gate.

    A "cohorts" count opens the strip when the family has run at least one
    -- the "since <year>" qualifier now lives on this leading count instead
    of on sign ups, so sign ups (or registrations) reads as a plain,
    undated total right after it.

    Certificates are gated separately from the other two counts: a family
    whose cohorts never reliably populated ``Enrollment.certificate_url``
    (a self-paced-only family, or one whose current cohort hasn't finished)
    would otherwise show a misleading "0 graduates" beside two real,
    nonzero numbers -- so that one stat alone is dropped when it is zero,
    instead of hiding the strip the other two counts can still stand on.
    """

    if registration_count is None and not enrolled_count:
        return ()
    stats: list[FamilyOutcomeStat] = []
    if cohort_count:
        since = f" since {since_year}" if since_year else ""
        noun = "cohort" if cohort_count == 1 else "cohorts"
        stats.append(FamilyOutcomeStat(f"{cohort_count:,}", f"{noun}{since}"))
    if registration_count is not None:
        noun = "registration" if registration_count == 1 else "registrations"
        stats.append(FamilyOutcomeStat(f"{registration_count:,}", noun))
    else:
        stats.append(FamilyOutcomeStat(f"{enrolled_count:,}", "sign ups"))
    if submission_count:
        noun = "project" if submission_count == 1 else "projects"
        stats.append(FamilyOutcomeStat(f"{submission_count:,}", noun))
    if certificate_count:
        noun = "graduate" if certificate_count == 1 else "graduates"
        stats.append(FamilyOutcomeStat(f"{certificate_count:,}", noun))
    return tuple(stats)


def course_state_line(
    *,
    next_cohort=None,
    running_cohort=None,
    duration_weeks: int | None = None,
    hours_per_week: str = "",
) -> str:
    """The hero's one state line: "Starts Jan 18, 2027 · 17 weeks · 10–15 h/week · free".

    It replaces a grid of labelled facts (design review D3): when the next
    cohort starts (or, while one runs, when it ends), how long a cohort is,
    the weekly time and the price.  Each part is said only when a record backs
    it: the length is the cohort's own start-to-end span (the curated catalogue
    length only when the cohort has no end date), the hours the catalogue
    facet -- never the free-text ``weekly_commitment`` prose.
    """

    parts: list[str] = []
    if next_cohort is not None and next_cohort.start_date:
        parts.append(f"Starts {next_cohort.start_date.strftime('%b %-d, %Y')}")
    elif running_cohort is not None and running_cohort.end_date:
        parts.append(f"Running now · ends {running_cohort.end_date.strftime('%b %-d, %Y')}")
    # The cohort's own dates are its length; the catalogue's curated typical
    # length only stands in when the cohort has no end date.
    cohort = next_cohort if next_cohort is not None else running_cohort
    if cohort is not None and cohort.start_date and cohort.end_date:
        duration_weeks = max(1, round((cohort.end_date - cohort.start_date).days / 7))
    if duration_weeks:
        parts.append(f"{duration_weeks} week{'' if duration_weeks == 1 else 's'}")
    hours = (hours_per_week or "").strip()
    if hours:
        parts.append(f"{hours} h/week")
    parts.append("free")
    return " · ".join(parts)


@dataclass(frozen=True, slots=True)
class CourseHero:
    """What courses/_course_hero.html draws, for either page that uses it."""

    title: str
    heading_id: str
    image_url: str = ""
    lede: str = ""
    illustration_slug: str = ""
    pills: tuple[str, ...] = ()
    count_line: str = ""
    state_title: str = ""
    state_note: str = ""
    state_line: str = ""


def registration_course_hero(
    campaign,
    *,
    signup_count: int | None,
    has_course: bool,
    course_is_open: bool,
    start_course_url: str,
    course_starts_on: date | None = None,
    materials_url: str = "",
) -> CourseHero:
    """The registration page's hero: title card, pills, count and two-line state."""

    pills = [campaign.edition_label or "Next edition"]
    if campaign.requires_approval:
        pills.append("application · limited seats")
    count_line = ""
    if signup_count:
        count_line = f"{signup_count} already registered" + (
            f" for {campaign.edition_label}" if campaign.edition_label else ""
        )
    if course_is_open and start_course_url:
        state = (
            "The course is already open.",
            "You can start now, and register if you want to receive course updates.",
        )
    elif has_course and course_starts_on is not None:
        # A cohort whose start is still ahead registers for that start, even
        # when its homework is already published (a new edition is set up early).
        note = "Register to join the cohort. We will send course updates by email before it starts."
        if materials_url:
            note += " You can also start the materials now."
        state = (
            f"Registration is open. Starts {course_starts_on:%b} {course_starts_on.day}, "
            f"{course_starts_on.year}.",
            note,
        )
    elif has_course and start_course_url:
        state = (
            "Registration is open.",
            "We will send course updates by email when the edition starts.",
        )
    else:
        state = (
            "Register for the next edition.",
            "We will let you know when the next cohort is announced.",
        )
    return CourseHero(
        title=campaign.title,
        heading_id="registration-heading",
        image_url=campaign.hero_image_url or "",
        pills=tuple(pills),
        count_line=count_line,
        state_title=state[0],
        state_note=state[1],
    )


@dataclass(frozen=True, slots=True)
class CourseSectionRow:
    """One schedule or program row: a label/title beside its value/body."""

    label: Any
    value: Any


@dataclass(frozen=True, slots=True)
class CourseSection:
    """One section of courses/_course_sections.html, whatever its source.

    The same shape ``courses.views.registration_marketing`` gives a campaign's
    copy (``heading``, ``slug``, ``kind`` of "schedule" / "features" / "prose",
    ``rows`` or ``html``), plus an optional ``subline`` under the heading.
    """

    heading: str
    slug: str
    kind: str
    html: Any = ""
    rows: tuple[CourseSectionRow, ...] = ()
    subline: str = ""


@dataclass(frozen=True, slots=True)
class CourseSections:
    intro_html: Any
    sections: tuple[CourseSection, ...]

    def __bool__(self) -> bool:
        return bool(str(self.intro_html).strip()) or bool(self.sections)


def _schedule_date(value) -> str:
    return value.strftime("%a %-d %b %Y")


def family_course_sections(
    *,
    campaign_marketing=None,
    overview: str = "",
    schedule_cohort=None,
    schedule_items: list[tuple] | None = None,
    syllabus_rows: tuple[FamilySyllabusRow, ...] = (),
    tools: tuple[str, ...] = (),
) -> CourseSections:
    """The family page's intro, dates and program, in the campaign section shape.

    Design review D6.2: one section shape for both sources.  The campaign's copy
    supplies what it has -- its intro, a dated schedule, a program of titled
    rows -- and the family and cohort records fill in what it lacks: the
    family overview as the intro, the cohort's start, deadlines and end as the
    dates, one program step per module (the project last, with its brief).
    Every other campaign section (who it is for, instructors, ...) is the
    family page's own chapter, so it is not repeated here.  Anything empty is
    left out.
    """

    intro_html = ""
    campaign_schedule = campaign_features = None
    if campaign_marketing is not None:
        intro_html = campaign_marketing.intro_html
        for section in campaign_marketing.sections:
            if section.kind == "schedule" and campaign_schedule is None:
                campaign_schedule = section
            elif section.kind == "features" and campaign_features is None:
                campaign_features = section
    if not str(intro_html).strip() and overview.strip():
        # linebreaks escapes the text itself (autoescape=True), so its result
        # is safe to mark as such.
        intro_html = mark_safe(linebreaks(overview.strip(), autoescape=True))  # noqa: S308

    sections: list[CourseSection] = []
    if campaign_schedule is not None:
        sections.append(
            CourseSection(
                heading=campaign_schedule.heading,
                slug=campaign_schedule.slug,
                kind="schedule",
                rows=tuple(
                    CourseSectionRow(row.label, row.value) for row in campaign_schedule.rows
                ),
            )
        )
    elif schedule_cohort is not None and schedule_cohort.start_date:
        # An item is (label, date) or, for a project, (label, submission
        # date, peer-review date): one row per attempt (t4315u).
        dated = [("Course starts", schedule_cohort.start_date, None)]
        dated += sorted(
            (
                (item[0], item[1], item[2] if len(item) > 2 else None)
                for item in (schedule_items or [])
                if item[1]
            ),
            key=lambda item: item[1].date() if isinstance(item[1], datetime) else item[1],
        )
        if schedule_cohort.end_date:
            dated.append(("Course ends", schedule_cohort.end_date, None))
        sections.append(
            CourseSection(
                heading=f"Dates ({schedule_cohort.identifier} cohort)",
                slug="course-dates",
                kind="schedule",
                rows=tuple(
                    CourseSectionRow(label, value)
                    for label, value in tidy_schedule_rows(
                        (
                            (
                                label,
                                merged_project_value(_schedule_date(when), _schedule_date(review))
                                if review
                                else _schedule_date(when),
                            )
                            for label, when, review in dated
                        ),
                        program_labels=tuple(row.title for row in syllabus_rows),
                    )
                ),
            )
        )

    tools_line = ", ".join(tools)
    if campaign_features is not None:
        sections.append(
            CourseSection(
                heading=campaign_features.heading,
                slug=campaign_features.slug,
                kind="features",
                rows=tuple(
                    CourseSectionRow(row.label, row.value) for row in campaign_features.rows
                ),
                subline=tools_line,
            )
        )
    elif syllabus_rows:
        program = []
        for row in syllabus_rows:
            # A public overview: no links into a cohort's LMS pages.
            label = row.title
            if row.brief_url:
                value = format_html(
                    '{} <a class="band-link" href="{}" target="_blank" '
                    'rel="noopener noreferrer">Read the project brief →'
                    '<span class="sr-only"> (opens in a new tab)</span></a>',
                    row.summary,
                    row.brief_url,
                )
            else:
                value = row.summary
            program.append(CourseSectionRow(label, value))
        sections.append(
            CourseSection(
                heading="Program",
                slug="course-program",
                kind="features",
                rows=tuple(program),
                subline=tools_line,
            )
        )
    return CourseSections(intro_html=intro_html, sections=tuple(sections))
