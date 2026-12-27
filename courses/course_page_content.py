"""Editorial composition for the redesigned public course pages.

The cohort page renders the "6b" mockup of the design system
(DataTalksClub/website#179) and the family landing page the course-page mock of
2026-09. Every fact either page shows — title, description, dates, deadlines,
module titles, submission state, and counts — is read from the course records
and their homework and project rows.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from typing import Any

from django.utils import timezone
from django.utils.html import linebreaks
from django.utils.safestring import mark_safe

from accounts.services.timezones import (
    format_user_datetime,
    format_user_deadline,
    format_user_timezone,
)
from courses.models import SharedModule
from courses.registration_questions import campaign_asks_application
from courses.services.module_numbering import module_display_title, module_number
from courses.services.project_timeline import (
    ProjectPhase,
    automation_enabled,
    project_timeline,
)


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
    *,
    group_digits: bool = True,
) -> tuple[CourseSpec, ...]:
    """The registration card's dashed fact rows, only from dates and counts that exist."""

    specs: list[CourseSpec] = []
    if cohort is not None and cohort.start_date and cohort.end_date:
        specs.append(
            CourseSpec(
                "Runs",
                family_date_span(cohort.start_date, cohort.end_date),
            )
        )
    # An empty count is not a fact worth a row: "0 people" reads as a warning.
    if registered:
        count = f"{registered:,}" if group_digits else str(registered)
        specs.append(CourseSpec("Registered", f"{count} people"))
    return tuple(specs)


@dataclass(frozen=True, slots=True)
class FamilyProjectAttempt:
    """One dated attempt of a grouped syllabus project, read from its Project row."""

    title: str
    url: str = ""
    submission_due: Any = None
    peer_review_due: Any = None
    countdown_active: bool = True
    slug: str = ""


@dataclass(frozen=True, slots=True)
class FamilySyllabusRow:
    """One row of the family landing's syllabus band, module or project alike.

    ``is_project`` marks a real peer-reviewed project (midterm or capstone)
    interleaved into the same list at its real chronological slot.  It is
    drawn with the module rows' own component.  The attempts of one project
    ("Project Attempt 1", "Attempt 2", "Last Project Attempt") are collapsed
    into one row whose ``attempts`` carry each attempt's own title, link and
    deadlines (see ``merge_syllabus_rows_with_projects``); ``brief_url`` is
    the project's brief.
    """

    index: str
    title: str
    summary: str = ""
    url: str = ""
    is_project: bool = False
    attempts: tuple[FamilyProjectAttempt, ...] = ()
    brief_url: str = ""
    slug: str = ""


# Curriculum modules and homework both arrive titled "Module 1: Agentic RAG"
# or "Homework 3: Orchestration"; the row's own mono index already says the
# number, so the spoken prefix would repeat it.
_UNIT_TITLE_PREFIX = re.compile(r"^(?:module|homework)\s+\d+\s*:\s*", re.IGNORECASE)

_SYLLABUS_MODULE_PREFIX = re.compile(r"^module\s+(\d+)\s*:\s*", re.IGNORECASE)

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
        # A shared module carries the course's own number in its slug
        # (08-deep-learning is module 8 even with no 07 folder), the number
        # its homework and FAQ use; other units count in teaching order.
        number = module_number(unit.slug, position) if isinstance(unit, SharedModule) else None
        rows.append(
            FamilySyllabusRow(
                index=f"{number or position:02d}",
                title=title,
                summary=_usable_summary(
                    getattr(unit, "summary", "") or getattr(unit, "description", "") or ""
                ),
                url=url,
                slug=getattr(unit, "slug", ""),
            )
        )
    return tuple(rows)


def authored_syllabus_rows(
    syllabus: Sequence[Mapping[str, str]],
    existing: Sequence[FamilySyllabusRow] = (),
) -> tuple[FamilySyllabusRow, ...]:
    """Use the manifest's order and copy, attaching existing links and project attempts."""

    units = {row.slug: row for row in existing if row.slug and not row.is_project}
    projects = {attempt.slug: row for row in existing for attempt in row.attempts if attempt.slug}
    project_refs = {entry.get("project") for entry in syllabus}
    rows = []
    for entry in syllabus:
        title = entry["title"]
        number = _SYLLABUS_MODULE_PREFIX.match(title)
        project = entry.get("project", "")
        slug = project or entry.get("slug", "")
        bound = projects.get(project) if project else units.get(slug)
        if (
            bound is not None
            and project
            and sum(attempt.slug in project_refs for attempt in bound.attempts) > 1
        ):
            # The manifest can name separate capstones where the old schedule grouped them.
            attempt = next(attempt for attempt in bound.attempts if attempt.slug == project)
            bound = replace(bound, url=attempt.url, attempts=(attempt,))
        rows.append(
            replace(
                bound or FamilySyllabusRow(index="", title=""),
                index=f"{int(number[1]):02d}" if number else "",
                title=title[number.end() :] if number else title,
                summary=_usable_summary(entry.get("summary", "")),
                is_project=bool(project),
                slug=slug,
            )
        )
    return tuple(rows)


def _project_group_row(
    projects: list,
    urls: list[str],
    *,
    include_external_brief_url: bool = True,
) -> FamilySyllabusRow:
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
    if include_external_brief_url:
        instruction_urls = [getattr(project, "instructions_url", "") or "" for project in projects]
        brief_url = next((url for url in instruction_urls if url), "") or (
            description if _BARE_URL.match(description) else ""
        )
    else:
        brief_url = ""
    attempts = tuple(
        FamilyProjectAttempt(
            title=project.title,
            url=url,
            submission_due=getattr(project, "submission_due_date", None),
            peer_review_due=getattr(project, "peer_review_due_date", None),
            countdown_active=getattr(project, "state", "") != "CO",
            slug=getattr(project, "slug", ""),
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
    *,
    include_external_brief_url: bool = True,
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
        row = _project_group_row(
            members,
            urls,
            include_external_brief_url=include_external_brief_url,
        )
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


def course_state_parts(
    *,
    next_cohort=None,
    running_cohort=None,
    duration_weeks: int | None = None,
    hours_per_week: str = "",
    registered: int | None = None,
) -> tuple[str, ...]:
    """The application course's hero line, its facts one string each: joined
    with " · " they read "1,843 registered · ends on Fri 5 Feb 2027 · 8 weeks ·
    8–10 h/week · free".

    It replaces a grid of labelled facts (design review D3): the campaign's
    registered count (said here, on the one line: owner, 2026-12-11), when the
    next cohort starts (or, while one runs, when it ends), how long a cohort
    is, the weekly time and the price.  Each part is said only when a record
    backs it: the length is the family's ``Course.duration_weeks`` (its modules
    and the projects to pass, or its cohort's confirmed span where it is
    recorded to state one); the hours the catalogue facet -- never the
    free-text ``weekly_commitment`` prose.

    The hero draws each as one unbreakable fact (``CourseHero.state_parts``),
    so a phone wraps the line between two facts, never inside one.
    """

    parts: list[str] = []
    if registered:
        parts.append(f"{registered:,} registered")
    if next_cohort is not None and next_cohort.start_date:
        # The schedule's own date format ("Mon 18 Jan 2027"), so the hero and
        # the program list say a date the same way.
        parts.append(f"Starts {schedule_date(next_cohort.start_date)}")
    elif running_cohort is not None and running_cohort.end_date:
        parts.append(f"ends on {schedule_date(running_cohort.end_date)}")
    if duration_weeks:
        parts.append(f"{duration_weeks} week{'' if duration_weeks == 1 else 's'}")
    hours = (hours_per_week or "").strip()
    if hours:
        parts.append(f"{hours} h/week")
    parts.append("free")
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class CourseHero:
    """What courses/_course_hero.html draws, for either page that uses it."""

    title: str
    heading_id: str
    image_url: str = ""
    lede: str = ""
    #: The family's answer-first summary (``Course.hero_summary``) under the lede.
    summary: str = ""
    illustration_slug: str = ""
    pills: tuple[str, ...] = ()
    count_line: str = ""
    state_title: str = ""
    state_note: str = ""
    state_line: str = ""
    #: The same facts as ``state_line``, one string each, where the hero draws
    #: them as unbreakable units; empty where the line is drawn as one text.
    state_parts: tuple[str, ...] = ()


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
    if campaign_asks_application(campaign):
        pills.append("application")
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
    """One schedule or program row of a campaign's copy: a label/title beside its value/body."""

    label: Any
    value: Any
    url: str = ""


@dataclass(frozen=True, slots=True)
class CourseSection:
    """One section of courses/_course_sections.html, whatever its source.

    The same shape ``courses.views.registration_marketing`` gives a campaign's
    copy (``heading``, ``slug``, ``kind`` of "schedule" / "features" / "prose",
    ``rows`` or ``html``), plus an optional ``subline`` under the heading.  The
    family page's own "program_schedule" section carries ``ProgramScheduleRow``
    rows instead (``family_program_schedule``).
    """

    heading: str
    slug: str
    kind: str
    html: Any = ""
    rows: tuple[Any, ...] = ()
    subline: str = ""
    has_timestamps: bool = False


@dataclass(frozen=True, slots=True)
class CourseSections:
    intro_html: Any
    sections: tuple[CourseSection, ...]
    # The family page's facts card beside the intro (``family_course_facts``).
    facts: tuple[CourseSpec, ...] = ()

    def __bool__(self) -> bool:
        return bool(str(self.intro_html).strip()) or bool(self.sections)


def _as_date(value) -> date | None:
    """A deadline as the calendar day a reader sees, whatever the record stores."""

    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            return timezone.localtime(value).date()
        return value.date()
    return value


def _moment(value) -> datetime | None:
    """A deadline as a naive local moment, so a date and a datetime compare.

    A bare date stands for the end of its day.
    """

    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            return timezone.localtime(value).replace(tzinfo=None)
        return value
    return datetime.combine(value, time.max)


def schedule_date(value, *, base_year: int | None = None) -> str:
    """ "Mon 14 Dec": the schedule's own date, with the year only when it differs.

    ``base_year`` is the cohort's start year; a date in another year (a
    January deadline of an autumn cohort) says its year: "Mon 4 Jan 2027".
    """

    day = _as_date(value)
    if day is None:
        return ""
    text = day.strftime("%a %-d %b")
    if base_year is None or day.year != base_year:
        text = f"{text} {day.year}"
    return text


@dataclass(frozen=True, slots=True)
class ProgramUnit:
    """One module of the program (or a homework no module carries) and its deadline.

    ``due`` is the schedule cohort's homework deadline for the unit, joined by
    record (the module placement's terminal homework, or the homework itself),
    never by title.
    """

    title: str
    summary: str = ""
    url: str = ""
    due: Any = None
    # The module's own number (a shared module's slug prefix: 08-deep-learning
    # is module 8 even with no 07 folder); empty counts in teaching order.
    number: str = ""
    # False for an empty closed shell (no questions): its date still orders
    # the row but is no deadline anyone can meet, so none is shown.
    show_due: bool = True
    # False once an assignment is closed or scored: keep its full localized
    # timestamp without a live countdown.
    countdown_active: bool = True
    # The module's own teaching range (first day, last day) when it has no
    # homework deadline to show: a homework-less module still says when it runs.
    span: tuple[date, date] | None = None
    slug: str = ""


@dataclass(frozen=True, slots=True)
class ScheduleDate:
    """One dated entry of the schedule: "Mon 28 Sep" or a viewer-timezone deadline."""

    label: str
    text: str
    past: bool = False
    deadline_iso: str = ""
    note: str = ""
    # A teaching range ("21–27 Dec"), never a deadline: read as "Dates", and
    # never the "Next deadline".
    is_range: bool = False
    # Actual timestamp instant + viewer timezone label when backed by a datetime.
    timestamp_iso: str = ""
    timezone_label: str = ""
    date_only: bool = False


@dataclass(frozen=True, slots=True)
class ScheduleAttempt:
    """One attempt of a project row: its own title (only when there are several) and dates."""

    title: str
    url: str
    dates: tuple[ScheduleDate, ...] = ()


@dataclass(frozen=True, slots=True)
class ProgramScheduleRow:
    """One row of the shared syllabus/schedule timeline (courses/_syllabus_timeline.html).

    ``kind`` is "module" (numbered by ``number``), "homework" (a homework no
    module carries, unnumbered), "project" or "milestone" (course start and
    end).  Used by both the course landing page and the cohort page so both
    surfaces render one consistent timeline component.
    """

    kind: str
    title: str
    number: str = ""
    url: str = ""
    summary: str = ""
    secondary_title: str = ""
    secondary_url: str = ""
    when_label: str = ""
    when: ScheduleDate | None = None
    attempts: tuple[ScheduleAttempt, ...] = ()
    brief_url: str = ""
    is_next: bool = False
    done: bool = False
    status_pill: str = ""
    status_label: str = ""
    testid: str = ""


PROGRAM_SCHEDULE_KIND = "program_schedule"

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_MODULE_SPAN_LINE = re.compile(
    r"^\s*[-*]\s*module\s+(?P<number>\d+)\s*(?:\([^)]*\))?\s*:\s*"
    r"(?:[a-z]{3}\s+)?(?P<d1>\d{1,2})(?:\s+(?P<m1>[a-z]{3}))?(?:\s+(?P<y1>\d{4}))?"
    r"\s*[–-]\s*(?:[a-z]{3}\s+)?(?P<d2>\d{1,2})\s+(?P<m2>[a-z]{3})\s+(?P<y2>\d{4})\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def module_teaching_spans(markdown_text: str) -> dict[int, tuple[date, date]]:
    """Module number -> (first, last day) from "Module N: Mon 21 – Sun 27 Dec 2026" lines."""

    spans: dict[int, tuple[date, date]] = {}
    for match in _MODULE_SPAN_LINE.finditer(markdown_text or ""):
        end_month = _MONTHS.get(match["m2"].lower())
        start_month = _MONTHS.get((match["m1"] or match["m2"]).lower())
        if not end_month or not start_month:
            continue
        end_year = int(match["y2"])
        start_year = int(match["y1"] or end_year - (1 if start_month > end_month else 0))
        try:
            spans[int(match["number"])] = (
                date(start_year, start_month, int(match["d1"])),
                date(end_year, end_month, int(match["d2"])),
            )
        except ValueError:
            continue
    return spans


def schedule_span(first: date, last: date) -> str:
    """ "21–27 Dec", "28 Dec – 3 Jan", or with years when they differ."""

    if first.year != last.year:
        return f"{first.strftime('%-d %b %Y')} – {last.strftime('%-d %b %Y')}"
    if first.month != last.month:
        return f"{first.strftime('%-d %b')} – {last.strftime('%-d %b')}"
    return f"{first.day}–{last.strftime('%-d %b')}"


def _first_project_due(project: FamilySyllabusRow):
    return next(
        (attempt.submission_due for attempt in project.attempts if attempt.submission_due),
        None,
    )


def _first_project_attempt(project: FamilySyllabusRow) -> FamilyProjectAttempt | None:
    return next(
        (attempt for attempt in project.attempts if attempt.submission_due),
        None,
    )


def _timestamp_fields(value: Any, viewer: Any = None) -> tuple[str, str]:
    """Return ``(timestamp_iso, timezone_label)`` when ``value`` is a ``datetime``."""

    if not isinstance(value, datetime):
        return "", ""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.isoformat(), format_user_timezone(aware, viewer)


def _ordered_program(
    modules: Sequence[ProgramUnit],
    extra_homework: Sequence[ProgramUnit],
    projects: Sequence[FamilySyllabusRow],
) -> list[tuple[str, Any, int]]:
    """Modules in program order, everything else at its chronological slot.

    A homework no module carries and every project land right after the last
    module whose own deadline is no later than theirs (the rule
    ``merge_syllabus_rows_with_projects`` applies to the syllabus); one that
    predates every dated module leads, and one with no date, or a program with
    no dated module, follows the modules.  Returns (kind, item, module number).
    """

    floats: list[tuple[Any, str, Any]] = [
        (_moment(unit.due), "homework", unit) for unit in extra_homework
    ] + [(_moment(_first_project_due(project)), "project", project) for project in projects]
    floats.sort(key=lambda item: (item[0] is None, item[0] or datetime.min))
    dated_modules = [
        (index, moment)
        for index, unit in enumerate(modules)
        if (moment := _moment(unit.due)) is not None
    ]
    last = len(modules) - 1
    after: dict[int, list[tuple[str, Any]]] = {}
    for moment, kind, item in floats:
        if moment is None or not dated_modules:
            slot = last
        else:
            slot = -1
            for index, module_moment in dated_modules:
                if module_moment <= moment:
                    slot = index
                else:
                    break
            # Trailing undated modules (e.g. a final module with no homework
            # deadline) still precede capstone/post-module milestones.
            if slot == dated_modules[-1][0]:
                slot = last
        after.setdefault(slot, []).append((kind, item))

    ordered: list[tuple[str, Any, int]] = [(kind, item, 0) for kind, item in after.get(-1, [])]
    for position, unit in enumerate(modules):
        ordered.append(("module", unit, int(unit.number) if unit.number else position + 1))
        ordered.extend((kind, item, 0) for kind, item in after.get(position, []))
    return ordered


def _authored_program(
    syllabus: Sequence[Mapping[str, str]],
    modules: Sequence[ProgramUnit],
    extra_homework: Sequence[ProgramUnit],
    projects: Sequence[FamilySyllabusRow],
) -> list[tuple[str, ProgramUnit | FamilySyllabusRow, int]]:
    units = {unit.slug: unit for unit in (*modules, *extra_homework) if unit.slug}
    ordered: list[tuple[str, ProgramUnit | FamilySyllabusRow, int]] = []
    used_units: set[str] = set()
    used_attempts: set[str] = set()
    for row in authored_syllabus_rows(syllabus, projects):
        if row.is_project:
            ordered.append(("project", row, 0))
            used_attempts.update(attempt.slug for attempt in row.attempts)
        else:
            unit = units.get(row.slug) or ProgramUnit(title=row.title)
            if row.slug:
                used_units.add(row.slug)
            ordered.append(
                (
                    "module",
                    replace(
                        unit,
                        title=row.title,
                        summary=row.summary,
                        number=str(int(row.index)) if row.index else "",
                    ),
                    int(row.index) if row.index else 0,
                )
            )
    # Continue to show scheduled work outside the public syllabus.
    ordered.extend(("homework", unit, 0) for unit in extra_homework if unit.slug not in used_units)
    ordered.extend(
        ("project", row, 0)
        for row in projects
        if not any(attempt.slug in used_attempts for attempt in row.attempts)
    )
    return ordered


def family_program_schedule(
    *,
    cohort=None,
    today: date | None = None,
    now: datetime | None = None,
    modules: Sequence[ProgramUnit] = (),
    extra_homework: Sequence[ProgramUnit] = (),
    projects: Sequence[FamilySyllabusRow] = (),
    tools: Sequence[str] = (),
    syllabus: Sequence[Mapping[str, str]] = (),
) -> CourseSection | None:
    """The family page's one "Program and schedule" list (owner-approved redesign).

    One row per module, numbered by its badge alone (no "Homework N"); a
    homework no module carries is its own unnumbered row; each project is a
    row with its attempts' submit and peer-review dates; the course start and
    end are milestone rows.  With a dated ``cohort`` every row carries its
    deadline and the states are decided here, server-side, for ``today``:
    the first homework or project row with a date on or after today is the
    one "Next deadline" (a start/end milestone never is),
    rows whose dates have all passed are past, and once the cohort is over
    there is no next deadline and everything is past.  Without one the list is
    the plain "Program": no dates, projects as link-only rows.
    """

    today = today or timezone.localdate()
    dated = cohort is not None and bool(getattr(cohort, "start_date", None))
    base_year = cohort.start_date.year if dated else None
    over = dated and (
        bool(getattr(cohort, "finished", False))
        or (cohort.end_date is not None and cohort.end_date < today)
    )

    def is_past_value(value) -> bool:
        if over:
            return True
        if now is not None and isinstance(value, datetime):
            return _is_past_moment(value, now)
        day = _as_date(value)
        return day is not None and day < today

    def stamp(label: str, value) -> ScheduleDate | None:
        day = _as_date(value)
        if day is None:
            return None
        return ScheduleDate(
            label=label,
            text=schedule_date(day, base_year=base_year),
            past=is_past_value(value),
        )

    def deadline_stamp(label: str, value, *, countdown: bool = True) -> ScheduleDate | None:
        day = _as_date(value)
        if day is None:
            return None
        past = is_past_value(value)
        if isinstance(value, datetime):
            ts_iso, tz_label = _timestamp_fields(value)
            return ScheduleDate(
                label=label,
                text=_cohort_deadline_text(value, None),
                past=past,
                deadline_iso=ts_iso if (not over and countdown) else "",
                timestamp_iso=ts_iso,
                timezone_label=tz_label,
            )
        return ScheduleDate(
            label=label,
            text=schedule_date(day, base_year=base_year),
            past=past,
        )

    rows: list[tuple[ProgramScheduleRow, list[bool]]] = []
    if dated:
        start = stamp("", cohort.start_date)
        rows.append(
            (
                ProgramScheduleRow(kind="milestone", title="Course starts", when=start),
                [is_past_value(cohort.start_date)],
            )
        )
    ordered = (
        _authored_program(syllabus, modules, extra_homework, projects)
        if syllabus
        else _ordered_program(modules, extra_homework, projects)
    )
    upcoming: list[tuple[datetime, int]] = []
    for kind, item, number in ordered:
        if syllabus and dated and not over:
            deadlines = (
                [
                    due
                    for attempt in item.attempts
                    for due in (attempt.submission_due, attempt.peer_review_due)
                ]
                if kind == "project"
                else [item.due]
                if item.show_due
                else []
            )
            upcoming.extend(
                (moment, len(rows))
                for due in deadlines
                if (moment := _moment(due)) is not None and not is_past_value(due)
            )
        if kind == "project":
            attempts: list[ScheduleAttempt] = []
            past_flags: list[bool] = []
            if dated:
                several = len(item.attempts) > 1
                for attempt in item.attempts:
                    chips = tuple(
                        chip
                        for chip in (
                            stamp("Submit", attempt.submission_due),
                            stamp("Peer review", attempt.peer_review_due),
                        )
                        if chip is not None
                    )
                    past_flags += [
                        is_past_value(raw)
                        for raw in (attempt.submission_due, attempt.peer_review_due)
                        if _as_date(raw) is not None
                    ]
                    attempts.append(
                        ScheduleAttempt(
                            title=attempt.title if several else "",
                            url=attempt.url,
                            dates=chips,
                        )
                    )
            first_attempt = _first_project_attempt(item)
            first_raw = first_attempt.submission_due if first_attempt is not None else None
            first = _as_date(first_raw)
            rows.append(
                (
                    ProgramScheduleRow(
                        kind="project",
                        title=item.title,
                        url=item.url or next((a.url for a in item.attempts if a.url), ""),
                        # What learners build: one plain sentence of the
                        # project's own description, and its brief.
                        summary=item.summary,
                        brief_url=item.brief_url,
                        when_label="Project" if dated and first else "",
                        when=(
                            deadline_stamp(
                                "Project",
                                first_raw,
                                countdown=bool(
                                    first_attempt is None or first_attempt.countdown_active
                                ),
                            )
                            if dated
                            else None
                        ),
                        attempts=tuple(attempts),
                    ),
                    past_flags,
                )
            )
            continue
        raw_due = item.due if dated and item.show_due else None
        due = _as_date(raw_due)
        badge = str(number) if kind == "module" and (number or item.number == "0") else ""
        if kind == "module" and dated and not due and item.span:
            first, last = item.span
            rows.append(
                (
                    ProgramScheduleRow(
                        kind=kind,
                        title=item.title,
                        number=badge,
                        url=item.url,
                        summary=item.summary,
                        secondary_title="No separate homework",
                        when_label="Teaching",
                        when=ScheduleDate(
                            label="Teaching",
                            text=schedule_span(first, last),
                            past=over or last < today,
                            is_range=True,
                        ),
                        # A range is no deadline: it never becomes "Next deadline".
                        done=over or last < today,
                    ),
                    [],
                )
            )
            continue
        rows.append(
            (
                ProgramScheduleRow(
                    kind=kind,
                    title=item.title,
                    number=badge,
                    url=item.url,
                    summary=item.summary,
                    when_label="Homework due" if due else "",
                    when=(
                        deadline_stamp("Homework due", raw_due, countdown=item.countdown_active)
                        if due
                        else None
                    ),
                ),
                [is_past_value(raw_due)] if due else [],
            )
        )
    if dated and cohort.end_date:
        rows.append(
            (
                ProgramScheduleRow(
                    kind="milestone", title="Course ends", when=stamp("", cohort.end_date)
                ),
                [is_past_value(cohort.end_date)],
            )
        )
    if not rows:
        return None

    # "Next deadline" marks a deadline: a homework or a project, never the
    # course start or end milestone (owner t4431u: it sat on "Course starts").
    next_index = None
    if upcoming:
        next_index = min(upcoming)[1]
    elif dated and not over and not syllabus:
        next_index = next(
            (
                index
                for index, (row, past_flags) in enumerate(rows)
                if row.kind != "milestone" and any(not flag for flag in past_flags)
            ),
            None,
        )
    final = tuple(
        replace(
            row,
            is_next=index == next_index,
            done=row.done or (bool(past_flags) and (over or all(past_flags))),
        )
        for index, (row, past_flags) in enumerate(rows)
    )

    tools_line = ", ".join(tools)
    if dated:
        if over:
            span = (
                f"finished {cohort.end_date.strftime('%-d %b %Y')}"
                if cohort.end_date
                else "finished"
            )
        elif cohort.end_date:
            start = cohort.start_date.strftime("%-d %b %Y")
            span = f"{start} – {cohort.end_date.strftime('%-d %b %Y')}"
        else:
            span = f"starts {cohort.start_date.strftime('%-d %b %Y')}"
        subline = " · ".join(
            part for part in (f"{cohort.identifier} cohort", span, tools_line) if part
        )
    else:
        subline = tools_line
    has_timestamps = any(bool(row.when and row.when.timestamp_iso) for row in final)
    return CourseSection(
        heading="Program and schedule" if dated else "Program",
        slug="course-program",
        kind=PROGRAM_SCHEDULE_KIND,
        rows=final,
        subline=subline,
        has_timestamps=has_timestamps,
    )


def family_course_facts(
    *,
    format_label: str = "",
    cohort=None,
    today: date | None = None,
    certificate: bool = False,
) -> tuple[CourseSpec, ...]:
    """The facts card beside a family's intro, each fact read from a record.

    Only what the hero above it does not already say (owner 2026-12-10: the
    overview repeated the hero; owner 2026-12-11: drop Modules and Projects
    so the card stays compact beside the intro copy): the hero's one line
    carries the length, the weekly hours, the price and -- for a cohort still
    ahead -- its start date, so the card says none of them.  A cohort that
    has started is the one date the hero does not give ("Running now · ends
    ..."), so the card says when it started.  Nothing the records do not back
    is said.
    """

    facts: list[CourseSpec] = []
    start = getattr(cohort, "start_date", None) if cohort is not None else None
    if start and today is not None and start <= today:
        facts.append(CourseSpec("Started", schedule_date(start)))
    if format_label:
        facts.append(CourseSpec("Format", format_label))
    if certificate:
        facts.append(CourseSpec("Certificate", "For completing the cohort"))
    return tuple(facts)


#: A campaign intro that opens with a strip of facts: one plain paragraph of
#: three or more " · "-separated parts ("4 modules over 6 weeks · ~8-10 h/week
#: · free · open-source").
_FACT_STRIP = re.compile(r"\A\s*<p>[^<]*(?: · [^<]*){2,}</p>\s*")


def without_fact_strip(intro_html):
    """A campaign intro without its opening strip of facts, for the family page.

    The family page states a course's facts itself, from records: the hero's
    one line and the facts card.  A campaign's copy that opens with its own
    strip of the same facts said them a third time (owner 2026-12-10), so the
    family page does not draw that one paragraph.  The copy itself is not
    changed; anything else in it is drawn as written.
    """

    stripped = _FACT_STRIP.sub("", str(intro_html), count=1)
    if stripped == str(intro_html):
        return intro_html
    return mark_safe(stripped)  # noqa: S308 -- a prefix cut from sanitised HTML


def family_course_sections(
    *,
    campaign_marketing=None,
    overview: str = "",
    schedule_cohort=None,
    today: date | None = None,
    now: datetime | None = None,
    modules: Sequence[ProgramUnit] = (),
    extra_homework: Sequence[ProgramUnit] = (),
    projects: Sequence[FamilySyllabusRow] = (),
    tools: Sequence[str] = (),
    syllabus: Sequence[Mapping[str, str]] = (),
    facts: tuple[CourseSpec, ...] = (),
) -> CourseSections:
    """The family page's intro, its facts and its one "Program and schedule" section.

    Design review D6.2: one section shape for both sources.  The campaign's
    copy supplies only its intro; the program and its dates always come from
    the family and cohort records (``family_program_schedule``) -- never the
    campaign's Dates/Program copy, which made the page say two things at once
    (t4333u).  Every other campaign section (who it is for, instructors, ...)
    is the family page's own chapter, so it is not repeated here.  Anything
    empty is left out.
    """

    intro_html = ""
    if campaign_marketing is not None:
        intro_html = campaign_marketing.intro_html
        if facts:
            intro_html = without_fact_strip(intro_html)
    if not str(intro_html).strip() and overview.strip():
        # linebreaks escapes the text itself (autoescape=True), so its result
        # is safe to mark as such.
        intro_html = mark_safe(linebreaks(overview.strip(), autoescape=True))  # noqa: S308

    program = family_program_schedule(
        cohort=schedule_cohort,
        today=today,
        now=now,
        modules=modules,
        extra_homework=extra_homework,
        projects=projects,
        tools=tools,
        syllabus=syllabus,
    )
    return CourseSections(
        intro_html=intro_html, sections=(program,) if program else (), facts=facts
    )


def _cohort_deadline_text(value: Any, viewer: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return format_user_deadline(value, viewer)
    return schedule_date(value)


def _is_past_moment(value: Any, now: datetime) -> bool:
    moment = _moment(value)
    now_moment = _moment(now)
    return moment is not None and now_moment is not None and moment < now_moment


def _cohort_project_row(
    course,
    project,
    *,
    is_authenticated: bool,
    viewer: Any,
    now: datetime,
    automation: bool,
) -> ProgramScheduleRow:
    """One project of the cohort page, with a single calendar date."""

    base_project_path = f"/courses/{course.course.slug}/{course.identifier}/project/{project.slug}"
    if project.state == "CS":
        url = base_project_path
    elif project.state == "PR":
        url = f"{base_project_path}/eval"
    elif project.state == "CO":
        url = f"{base_project_path}/results"
    elif getattr(project, "description", ""):
        url = base_project_path
    else:
        url = ""

    submitted = bool(getattr(project, "submitted", False))
    # The rows come from a shared cache without their cohort; the page already
    # holds it, so the timeline must not read it back once per project.
    project.course = course
    timeline = project_timeline(project, now=now, automation=automation)
    completed = timeline.phase == ProjectPhase.COMPLETED
    due = (
        timeline.review_due
        if completed or (project.state == "PR" and submitted)
        else timeline.submission_due
    )
    past = _is_past_moment(due, now)
    when = (
        ScheduleDate(
            label="",
            text=format_user_datetime(due, viewer, fmt="%a %-d %b %Y"),
            past=past,
            deadline_iso=due.isoformat() if not completed else "",
            note="Completed" if completed and is_authenticated else "",
            timestamp_iso=due.isoformat(),
            date_only=True,
        )
        if due is not None
        else None
    )
    return ProgramScheduleRow(
        kind="project",
        title=project.title,
        url=url,
        when=when,
        done=past,
        status_pill=getattr(project, "badge_pill", "") if is_authenticated else "",
        status_label=getattr(project, "badge_state_name", "") if is_authenticated else "",
    )


def cohort_module_schedule_rows(
    course,
    curriculum_flow: Sequence[Any],
    *,
    assignments_visible: bool,
    is_authenticated: bool,
    viewer: Any = None,
    now: datetime | None = None,
) -> tuple[ProgramScheduleRow, ...]:
    """Cohort curriculum flow (modules + inline projects) as shared timeline rows."""

    now = now or timezone.now()
    has_projects = any(item.kind == "project" for item in curriculum_flow)
    automation = automation_enabled() if assignments_visible and has_projects else False
    rows: list[ProgramScheduleRow] = []
    for index, flow_item in enumerate(curriculum_flow, start=1):
        if flow_item.kind == "module":
            hw = flow_item.homework if assignments_visible else None
            secondary_title = ""
            secondary_url = ""
            when = None
            past = False
            if hw is not None:
                secondary_title = hw.title
                if hw.state != "CL":
                    secondary_url = (
                        f"/courses/{course.course.slug}/{course.identifier}/homework/{hw.slug}"
                    )
                submitted = bool(getattr(hw, "submitted", False))
                scored = hw.is_scored() if callable(hw.is_scored) else bool(hw.is_scored)
                if is_authenticated and submitted and scored:
                    note = f"Score {hw.score}"
                elif is_authenticated and submitted:
                    note = "Submitted"
                else:
                    note = ""
                deadline_iso = (
                    hw.due_date.isoformat()
                    if not scored and hw.state != "CL" and hw.due_date is not None
                    else ""
                )
                if hw.due_date is not None:
                    past = _is_past_moment(hw.due_date, now)
                    ts_iso, tz_label = _timestamp_fields(hw.due_date, viewer)
                    when = ScheduleDate(
                        label="",
                        text=_cohort_deadline_text(hw.due_date, viewer),
                        past=past,
                        deadline_iso=deadline_iso,
                        note=note,
                        timestamp_iso=ts_iso,
                        timezone_label=tz_label,
                    )
            elif getattr(flow_item, "planned_due", None) is not None:
                # No homework written yet: the placement's planned deadline.
                planned = flow_item.planned_due
                past = _is_past_moment(planned, now)
                ts_iso, tz_label = _timestamp_fields(planned, viewer)
                when = ScheduleDate(
                    label="",
                    text=_cohort_deadline_text(planned, viewer),
                    past=past,
                    deadline_iso="" if past else planned.isoformat(),
                    timestamp_iso=ts_iso,
                    timezone_label=tz_label,
                )
            rows.append(
                ProgramScheduleRow(
                    kind="module",
                    title=module_display_title(flow_item.module.title),
                    number=str(module_number(flow_item.module.slug, fallback=index)),
                    url=flow_item.url,
                    secondary_title=secondary_title,
                    secondary_url=secondary_url,
                    when=when,
                    done=past,
                    testid="course-flow-module",
                )
            )
        elif flow_item.kind == "project" and assignments_visible:
            rows.append(
                _cohort_project_row(
                    course,
                    flow_item.project,
                    is_authenticated=is_authenticated,
                    viewer=viewer,
                    now=now,
                    automation=automation,
                )
            )
    return tuple(rows)


def cohort_project_schedule_rows(
    course,
    projects: Sequence[Any],
    *,
    is_authenticated: bool,
    viewer: Any = None,
    now: datetime | None = None,
) -> tuple[ProgramScheduleRow, ...]:
    """Cohort projects section as shared timeline rows."""

    now = now or timezone.now()
    automation = automation_enabled() if projects else False
    return tuple(
        _cohort_project_row(
            course,
            project,
            is_authenticated=is_authenticated,
            viewer=viewer,
            now=now,
            automation=automation,
        )
        for project in projects
    )


def cohort_homework_schedule_rows(
    course,
    homeworks: Sequence[Any],
    *,
    is_authenticated: bool,
    viewer: Any = None,
    now: datetime | None = None,
) -> tuple[ProgramScheduleRow, ...]:
    """Legacy cohort homeworks section as shared timeline rows."""

    now = now or timezone.now()
    rows: list[ProgramScheduleRow] = []
    for hw in homeworks:
        url = (
            ""
            if hw.state == "CL"
            else f"/courses/{course.course.slug}/{course.identifier}/homework/{hw.slug}"
        )
        scored = hw.is_scored() if callable(hw.is_scored) else bool(hw.is_scored)
        note = "Already scored" if scored and is_authenticated else ""
        deadline_iso = (
            hw.due_date.isoformat()
            if not scored and hw.state != "CL" and hw.due_date is not None
            else ""
        )
        past = _is_past_moment(hw.due_date, now) if hw.due_date is not None else False
        ts_iso, tz_label = (
            _timestamp_fields(hw.due_date, viewer) if hw.due_date is not None else ("", "")
        )
        when = (
            ScheduleDate(
                label="",
                text=_cohort_deadline_text(hw.due_date, viewer),
                past=past,
                deadline_iso=deadline_iso,
                note=note,
                timestamp_iso=ts_iso,
                timezone_label=tz_label,
            )
            if hw.due_date is not None
            else None
        )
        rows.append(
            ProgramScheduleRow(
                kind="homework",
                title=hw.title,
                url=url,
                when=when,
                done=past,
                status_pill=getattr(hw, "badge_pill", "") if is_authenticated else "",
                status_label=getattr(hw, "badge_state_name", "") if is_authenticated else "",
            )
        )
    return tuple(rows)
