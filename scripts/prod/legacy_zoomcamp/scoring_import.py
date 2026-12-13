"""Import one cohort's historical homework and project scores.

Reads the graded ("processed") exports located by ``editions.py`` for scores
-- never the ``raw/`` exports for those, which still carry GitHub links and
free-text feedback alongside plaintext email. The email itself is recovered
separately, once per cohort, by ``email_recovery.py`` (which does read
``raw/``, since that is the only place most learners' real address survives)
and used only to pick the right account for each learner -- see
``identity.py`` for what is and is not stored from it. Real module
titles/homework text, when a local course repo checkout is available, come
from ``homework_content.py``.

Two fields are the exception: ``Submission.submitted_at`` and
``Submission.learning_in_public_links``. The graded exports never carried a
submission time or the real learning-in-public URLs at all, so this module
also reads each homework's own raw weekly export (``HomeworkSource.raw_csv``)
for its real, plaintext ``Timestamp`` and ``Learning in public links``
columns, hashes the email the same way the graded export's key already is,
and joins the two by that hash -- see ``_raw_submission_info_by_email``. No
email value from that read is ever persisted; only the resulting datetime
and URL list are.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from courses.assignment_statistics import serialize_homework_statistics_writes
from courses.models import (
    Answer,
    Cohort,
    Homework,
    HomeworkState,
    HomeworkStatistics,
    Project,
    ProjectState,
    ProjectSubmission,
    Question,
    QuestionTypes,
    Submission,
)
from courses.services.curriculum_import import derived_cohort_description
from courses.versioned_cache import HOMEWORK_STATS_PAGE_CACHE

from .editions import EditionSource, HomeworkSource, ProjectSource
from .email_recovery import build_hash_to_email_map
from .homework_content import BERLIN_TZ, TopicContent, load_homework_topics
from .identity import get_or_create_enrollment, get_or_create_learner, sha1_hex
from .project_urls import load_learner_project_links

# Explicit real historical deadlines (Berlin time -> UTC) for the 3 legacy
# homeworks whose archived course-repo markdown has no ``Deadline:`` line.
# Each timestamp is cross-checked against the close-out cluster in its raw
# Google Forms CSV:
# - de-zoomcamp-2022 hw-03: submissions cluster through Mon 14 Feb 2022 21:55
# - de-zoomcamp-2022 hw-04: submissions cluster through Wed 23 Feb 2022 22:00
# - mlops-zoomcamp-2022 hw-05: optional module open alongside hw-06 until
#   Mon 1 Aug 2022 23:00 CEST (last submission 2022-08-01 14:22)
_LEGACY_DEADLINE_OVERRIDES: dict[tuple[str, str], datetime] = {
    ("de-zoomcamp-2022", "03"): datetime(2022, 2, 14, 22, 0, tzinfo=BERLIN_TZ).astimezone(UTC),
    ("de-zoomcamp-2022", "04"): datetime(2022, 2, 23, 22, 0, tzinfo=BERLIN_TZ).astimezone(UTC),
    ("mlops-zoomcamp-2022", "05"): datetime(2022, 8, 1, 23, 0, tzinfo=BERLIN_TZ).astimezone(UTC),
}


def cohort_description(course_title: str, year: int) -> str:
    """The plain cohort description: the schema-2 placeholder the course page skips."""

    return derived_cohort_description(
        course_title=course_title, identifier=str(year), self_paced=False
    )


def homework_description(cohort_title: str, homework_title: str) -> str:
    """One factual line for the homework page lede and meta description."""

    return f"{cohort_title} homework: {homework_title}."


_WEEK_SPACING = timedelta(days=7)
_PROJECT_SPACING = timedelta(days=21)


@dataclass(frozen=True, slots=True)
class EditionImportResult:
    cohort: Cohort
    homeworks: list[Homework]
    projects: list[Project]
    homework_submissions: int
    project_submissions: int
    # How many of ``homework_submissions`` got their real, historical
    # ``submitted_at`` from the raw weekly export vs. how many could not be
    # matched there (email absent from that week's raw export, or the export
    # itself missing) and so fell back to import time -- see
    # ``_raw_submission_info_by_email``. Documented, not silent: this must
    # stay visibly rare, not the common case.
    submissions_with_recovered_timestamp: int
    submissions_with_fallback_timestamp: int
    # How many of ``homework_submissions`` got a real, non-empty
    # ``learning_in_public_links`` from that same raw export vs. how many were
    # left empty -- either the email was not matched there, or it was and
    # that week's cell genuinely had no link in it. Never fabricated.
    submissions_with_recovered_links: int
    submissions_without_recovered_links: int


def _to_int(value) -> int:
    if value in (None, "", "nan"):
        return 0
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes"}


def _aware(day: date) -> datetime:
    return timezone.make_aware(datetime(day.year, day.month, day.day, 23, 59))


def _cohort_start(cohort: Cohort) -> date:
    """``ensure_cohort`` always sets a start date; every due date is relative to it."""

    if cohort.start_date is None:
        raise ValueError("historical cohort has no start date")
    return cohort.start_date


def ensure_cohort(edition: EditionSource) -> Cohort:
    start_date = date(edition.year, edition.start_month, 1)
    homework_span = len(edition.homeworks) * 7
    project_span = len(edition.projects) * 21
    end_date = start_date + timedelta(days=homework_span + project_span + 14)

    cohort, _ = Cohort.objects.update_or_create(
        slug=edition.cohort_slug,
        defaults={
            "title": f"{edition.course_title} {edition.year}",
            "description": cohort_description(edition.course_title, edition.year),
            "start_date": start_date,
            "end_date": end_date,
            "finished": True,
            "visible": True,
            "first_homework_scored": True,
        },
    )
    return cohort


def _load_answers_config(
    answers_json: Path | None,
) -> tuple[dict[str, str], dict[str, float], dict[str, object]]:
    if answers_json is None:
        return {}, {}, {}
    try:
        raw = json.loads(answers_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}, {}
    mapping = raw.get("mapping", {})
    text_by_column = {value: key for key, value in mapping.items()}
    points_by_column = {
        entry["question"]: entry.get("points", 1)
        for entry in raw.get("answers", [])
        if "question" in entry
    }
    answer_by_column = {
        entry["question"]: entry.get("answer")
        for entry in raw.get("answers", [])
        if "question" in entry
    }
    return text_by_column, points_by_column, answer_by_column


def _read_rows(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with csv_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fieldnames = list(reader.fieldnames or [])
    return fieldnames, rows


_EMAIL_COLUMN_HINT = "email"


def _find_email_column(fieldnames: list[str]) -> str | None:
    for name in fieldnames:
        if _EMAIL_COLUMN_HINT in name.lower():
            return name
    return None


def _sniff_date_order(date_parts: list[tuple[str, str, str]]) -> str:
    """Pick a field order for one raw export's ``Timestamp`` column.

    Google Forms bakes each week's ``Timestamp`` in whatever locale the
    export used at the time -- separator and field order vary export to
    export (not row to row within one export), confirmed by scanning every
    raw CSV this importer reads: ``YYYY/MM/DD``, ``DD/MM/YYYY`` and
    ``DD.MM.YYYY`` all occur, and so does the occasional US-locale
    ``MM/DD/YYYY``. A four-digit first field is unambiguous
    (year-month-day). Otherwise, any value over 12 in a field pins that
    field as the day, which pins the order for the whole export. A field
    order that never carries a value over 12 anywhere in the export is
    genuinely ambiguous from the data alone; day-first is this dataset's
    dominant format (confirmed against every raw export the five affected
    cohorts ship), so an ambiguous export defaults to it rather than being
    treated as unparseable.
    """

    saw_first_over_12 = False
    saw_second_over_12 = False
    for first, second, _third in date_parts:
        if len(first) == 4:
            return "ymd"
        try:
            first_value, second_value = int(first), int(second)
        except ValueError:
            continue
        if first_value > 12:
            saw_first_over_12 = True
        if second_value > 12:
            saw_second_over_12 = True
    if saw_first_over_12:
        return "dmy"
    if saw_second_over_12:
        return "mdy"
    return "dmy"


def _split_date_part(date_part: str) -> tuple[str, str, str] | None:
    separator = "/" if "/" in date_part else "." if "." in date_part else None
    if separator is None:
        return None
    parts = date_part.split(separator)
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _parse_raw_timestamp(value: str, date_order: str) -> datetime | None:
    """Parse one raw export's ``Timestamp`` cell using a pre-sniffed field order.

    Google Forms wrote each cohort's ``Timestamp`` in the form owner's
    local timezone (``Europe/Berlin``, CET/CEST) without an explicit offset
    -- confirmed by the 2021-2023 raw exports clustering right up to the
    published Berlin-time deadlines (e.g. ``17:00 CET`` / ``22:00 CET`` /
    ``23:00 CEST``). Anchoring to ``Europe/Berlin`` and converting to UTC
    keeps ``submitted_at`` aligned with the Berlin-time ``due_date``s parsed
    from ``homework.md``.
    """

    date_part, _, time_part = value.strip().partition(" ")
    parts = _split_date_part(date_part)
    if parts is None:
        return None
    first, second, third = parts
    try:
        if date_order == "ymd":
            year, month, day = int(first), int(second), int(third)
        elif date_order == "mdy":
            month, day, year = int(first), int(second), int(third)
        else:
            day, month, year = int(first), int(second), int(third)
        time_fields = [int(field) for field in time_part.split(":")] if time_part else []
        time_fields += [0] * (3 - len(time_fields))
        hour, minute, second_value = time_fields[:3]
        return datetime(year, month, day, hour, minute, second_value, tzinfo=BERLIN_TZ).astimezone(
            UTC
        )
    except (ValueError, IndexError):
        return None


_LEARNING_IN_PUBLIC_COLUMN = "Learning in public links"
_LINK_SPLIT_RE = re.compile(r"[\n,]+")
_URL_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)


def _parse_learning_in_public_links(raw_value: str) -> list[str]:
    """Split one raw export cell into the real URLs it carries, if any.

    A cell can hold several links (newline- or comma-separated -- both occur
    across these exports) alongside plain free text ("not yet", a comment
    that happens to precede a link on its own line). Only tokens that
    actually look like an ``http(s)://`` URL are kept, in original order,
    de-duplicated; nothing here validates or resolves the link the way the
    live submission form's own cleaner does (``homework_learning_links.py``)
    -- this is a read of frozen historical text, not user input being
    accepted right now.
    """

    links: list[str] = []
    for candidate in _LINK_SPLIT_RE.split(raw_value):
        candidate = candidate.strip()
        if not candidate or not _URL_PREFIX_RE.match(candidate):
            continue
        if candidate not in links:
            links.append(candidate)
    return links


@dataclass(frozen=True, slots=True)
class RawSubmissionInfo:
    submitted_at: datetime | None
    learning_in_public_links: tuple[str, ...]


def _raw_submission_info_by_email(raw_csv: Path | None) -> dict[str, RawSubmissionInfo]:
    """Map a raw weekly export's real emails (hashed the upstream way) to
    the real ``Timestamp`` and ``Learning in public links`` it carried.

    On a duplicate email within one export (a resubmission), the last row
    wins -- the same rule the upstream grading pipeline itself uses
    (``evaluate_week.py``: ``drop_duplicates(subset=['email'], keep='last')``),
    so this joins the submission that was actually graded, not an earlier
    draft.
    """

    if raw_csv is None or not raw_csv.exists():
        return {}
    fieldnames, rows = _read_rows(raw_csv)
    email_column = _find_email_column(fieldnames)
    if email_column is None:
        return {}

    date_parts = []
    for row in rows:
        date_part = (row.get("Timestamp") or "").strip().partition(" ")[0]
        parts = _split_date_part(date_part)
        if parts is not None:
            date_parts.append(parts)
    date_order = _sniff_date_order(date_parts)

    mapping: dict[str, RawSubmissionInfo] = {}
    for row in rows:
        email = (row.get(email_column) or "").strip()
        if not email:
            continue
        timestamp_raw = (row.get("Timestamp") or "").strip()
        parsed = _parse_raw_timestamp(timestamp_raw, date_order) if timestamp_raw else None
        links = tuple(_parse_learning_in_public_links(row.get(_LEARNING_IN_PUBLIC_COLUMN) or ""))
        mapping[sha1_hex(email)] = RawSubmissionInfo(
            submitted_at=parsed, learning_in_public_links=links
        )
    return mapping


@dataclass(frozen=True, slots=True)
class InferredQuestionSpec:
    question_type: str
    possible_answers: str | None
    correct_answer: str | None


def _option_matches_canonical(option: str, canonical: object) -> bool:
    if canonical is None or canonical == "":
        return False
    if isinstance(canonical, list):
        return any(_option_matches_canonical(option, item) for item in canonical)
    canon_str = str(canonical).strip()
    if not canon_str:
        return False
    if option == canon_str:
        return True
    try:
        return float(option) == float(canon_str)
    except ValueError:
        return False


def _infer_question_spec(
    question_text: str,
    raw_column: str | None,
    raw_rows: list[dict[str, str]],
    canonical_answer: object,
) -> InferredQuestionSpec:
    """Detect whether a legacy Google-Forms question was multiple choice.

    Google Forms radio questions restrict every response in the raw CSV to
    the exact option strings configured on the form. When a raw column has
    2-8 concise, single-line distinct values across >=10 responses AND either
    matches the canonical answer in ``answers-*.json`` or explicitly declares
    ``multiple choice`` in its header, we recover ``QuestionTypes.MULTIPLE_CHOICE``
    with ``possible_answers`` and 1-based ``correct_answer`` index(es).
    Genuinely open-ended questions remain ``QuestionTypes.FREE_FORM``.
    """

    if not raw_column or not raw_rows:
        return InferredQuestionSpec(
            question_type=QuestionTypes.FREE_FORM.value,
            possible_answers=None,
            correct_answer=None,
        )

    counts: dict[str, int] = {}
    for row in raw_rows:
        value = (row.get(raw_column) or "").strip()
        if value:
            counts[value] = counts.get(value, 0) + 1

    total_responses = sum(counts.values())
    options = sorted(counts.keys())
    has_clean_options = (
        2 <= len(options) <= 8
        and total_responses >= 10
        and all("\n" not in opt and "\r" not in opt and len(opt) <= 120 for opt in options)
    )
    if not has_clean_options:
        return InferredQuestionSpec(
            question_type=QuestionTypes.FREE_FORM.value,
            possible_answers=None,
            correct_answer=None,
        )

    matched_indices = [
        str(index)
        for index, option in enumerate(options, start=1)
        if _option_matches_canonical(option, canonical_answer)
    ]
    explicit_mc = "multiple choice" in question_text.lower()
    if not matched_indices and not explicit_mc:
        return InferredQuestionSpec(
            question_type=QuestionTypes.FREE_FORM.value,
            possible_answers=None,
            correct_answer=None,
        )

    return InferredQuestionSpec(
        question_type=QuestionTypes.MULTIPLE_CHOICE.value,
        possible_answers="\n".join(options),
        correct_answer=",".join(matched_indices) if matched_indices else None,
    )


def _resolve_homework_due_date(
    cohort: Cohort,
    source: HomeworkSource,
    position: int,
    topic: TopicContent | None,
) -> datetime:
    override = _LEGACY_DEADLINE_OVERRIDES.get((cohort.slug, source.slug_part))
    if override is not None:
        return override
    if topic is not None and topic.due_date is not None:
        return topic.due_date
    return _aware(_cohort_start(cohort) + position * _WEEK_SPACING)


def _import_homework(
    cohort: Cohort,
    source: HomeworkSource,
    position: int,
    hash_to_email: dict[str, str],
    topic: TopicContent | None,
) -> tuple[Homework, int, int, int, int, int]:
    fieldnames, rows = _read_rows(source.results_csv)
    text_by_column, points_by_column, answer_by_column = _load_answers_config(source.answers_json)
    question_columns = [name for name in fieldnames if name.startswith("question")]
    raw_info = _raw_submission_info_by_email(source.raw_csv)
    raw_fields, raw_rows = (
        _read_rows(source.raw_csv)
        if source.raw_csv is not None and source.raw_csv.exists()
        else ([], [])
    )
    raw_field_set = set(raw_fields)
    recovered_timestamp_count = 0
    fallback_timestamp_count = 0
    recovered_links_count = 0
    empty_links_count = 0

    due_datetime = _resolve_homework_due_date(cohort, source, position, topic)
    title = topic.title if topic else f"Homework {source.slug_part}"
    instructions_markdown = topic.instructions_markdown if topic else ""
    homework, _ = Homework.objects.update_or_create(
        course=cohort,
        slug=f"homework-{source.slug_part}",
        defaults={
            "title": title,
            "description": homework_description(cohort.title, title),
            "instructions_markdown": instructions_markdown,
            "due_date": due_datetime,
            "state": HomeworkState.SCORED.value,
        },
    )

    questions = {}
    for column in question_columns:
        points = points_by_column.get(column, 1) or 1
        text = text_by_column.get(column, column.replace("question", "Question "))
        raw_column = text if text in raw_field_set else None
        spec = _infer_question_spec(
            question_text=text,
            raw_column=raw_column,
            raw_rows=raw_rows,
            canonical_answer=answer_by_column.get(column),
        )
        question, _ = Question.objects.update_or_create(
            homework=homework,
            text=text,
            defaults={
                "question_type": spec.question_type,
                "possible_answers": spec.possible_answers,
                "correct_answer": spec.correct_answer,
                "scores_for_correct_answer": int(points),
            },
        )
        questions[column] = (question, points)

    submission_count = 0
    for row in rows:
        source_key = row.get("email", "").strip()
        if not source_key:
            continue

        # Parsed and validated before any write, so a malformed row can never
        # leave a half-applied one behind.
        per_question_scores = {column: _to_int(row.get(column)) for column in question_columns}
        questions_score = sum(per_question_scores.values())
        lip_score = _to_int(row.get("learning_in_public"))
        faq_score = _to_int(row.get("faq_score"))
        total_score = _to_int(row.get("total_score", questions_score + lip_score + faq_score))

        # The learner association, the submission update, and the answer
        # replacement are one unit.  A process failure or database error
        # between the answer deletion and the re-insertion used to leave a
        # previously populated submission with no answers and moved score
        # totals (audit REL-16).  The transaction is bounded to this one
        # submission -- deliberately not one transaction for the whole
        # historical migration -- so a failed row leaves every earlier row
        # committed and a re-run repairs only what is missing.
        with transaction.atomic():
            serialize_homework_statistics_writes(homework.pk)
            user, _ = get_or_create_learner(source_key, hash_to_email.get(source_key))
            enrollment, _ = get_or_create_enrollment(user, cohort)

            submission_defaults = {
                "student": user,
                "problems_comments": "",
                "questions_score": questions_score,
                "faq_score": faq_score,
                "learning_in_public_score": lip_score,
                "total_score": total_score,
            }
            # ``source_key`` is already the same sha1(email) the raw export's
            # real address hashes to (see ``_raw_submission_info_by_email``),
            # so no extra pass through ``hash_to_email`` is needed here -- a
            # direct hit means this learner's real weekly raw row was found.
            # A miss (email absent from that week's raw export, or no raw
            # export at all for this homework) leaves both ``submitted_at``
            # and ``learning_in_public_links`` out of ``defaults`` entirely,
            # so a fallback row only ever gets the model's own import-time
            # default / null on first creation, and a later re-run never
            # clobbers a real recovered value with "now" or an empty list.
            info = raw_info.get(source_key)
            if info is not None and info.submitted_at is not None:
                submission_defaults["submitted_at"] = info.submitted_at
                recovered_timestamp_count += 1
            else:
                fallback_timestamp_count += 1

            if info is not None:
                # A real raw-export hit, even with a genuinely blank cell
                # that week, is still a fact worth recording explicitly --
                # unlike the timestamp, "no links this week" is a normal,
                # common outcome, not evidence of a failed join.
                submission_defaults["learning_in_public_links"] = list(
                    info.learning_in_public_links
                )
                if info.learning_in_public_links:
                    recovered_links_count += 1
                else:
                    empty_links_count += 1
            else:
                empty_links_count += 1

            submission, _ = Submission.objects.update_or_create(
                homework=homework,
                enrollment=enrollment,
                defaults=submission_defaults,
            )
            submission_count += 1

            Answer.objects.filter(submission=submission).delete()
            Answer.objects.bulk_create(
                Answer(
                    submission=submission,
                    question=question,
                    answer_text=str(per_question_scores[column]),
                    is_correct=per_question_scores[column] >= points,
                )
                for column, (question, points) in questions.items()
            )
            # Neither the queryset ``delete()`` nor the ``bulk_create`` sends
            # a signal: bump the imported learner explicitly.
            from courses.services.learner_state import bump_learner_state

            bump_learner_state(user_ids=[submission.student_id])
            # A replay can change answers without changing the submission count.
            # Drop the old snapshot inside the same transaction as the replacement.
            HomeworkStatistics.objects.filter(
                homework=homework, answer_groups__isnull=False
            ).delete()

    # A request during the import may have cached an in-memory preview.
    HOMEWORK_STATS_PAGE_CACHE.bump_on_write(homework.pk)
    return (
        homework,
        submission_count,
        recovered_timestamp_count,
        fallback_timestamp_count,
        recovered_links_count,
        empty_links_count,
    )


def _import_project(
    cohort: Cohort,
    source: ProjectSource,
    position: int,
    hash_to_email: dict[str, str],
) -> tuple[Project, int]:
    _fieldnames, rows = _read_rows(source.results_csv)
    project_links = load_learner_project_links(source)

    due_date = _cohort_start(cohort) + timedelta(days=60) + position * _PROJECT_SPACING

    project, _ = Project.objects.update_or_create(
        course=cohort,
        slug=f"project-{source.slug_part}",
        defaults={
            "title": source.title,
            "description": "",
            "submission_due_date": _aware(due_date),
            "peer_review_due_date": _aware(due_date + timedelta(days=7)),
            "state": ProjectState.COMPLETED.value,
        },
    )

    submission_count = 0
    for row in rows:
        source_key = row.get("email", "").strip()
        if not source_key:
            continue
        user, _ = get_or_create_learner(source_key, hash_to_email.get(source_key))
        enrollment, _ = get_or_create_enrollment(user, cohort)

        # No recoverable URL is recorded as no URL ("repository not
        # recorded"), never as a placeholder repository.
        link = project_links.get(source_key)
        github_link = link.github_link if link is not None else ""
        commit_id = ((link.commit_id if link is not None else "") or "0000000")[:40]

        project_score = _to_int(row.get("project_total"))
        project_lip_score = _to_int(row.get("learning_in_public_project_score"))
        peer_review_score = _to_int(row.get("evaluation_score"))
        peer_review_lip_score = _to_int(row.get("learning_in_public_evaluation_score"))
        total_score = _to_int(
            row.get(
                "total_score",
                project_score + project_lip_score + peer_review_score + peer_review_lip_score,
            )
        )

        ProjectSubmission.objects.update_or_create(
            project=project,
            enrollment=enrollment,
            defaults={
                "student": user,
                "github_link": github_link,
                "commit_id": commit_id,
                "problems_comments": "",
                "project_score": project_score,
                "project_learning_in_public_score": project_lip_score,
                "peer_review_score": peer_review_score,
                "peer_review_learning_in_public_score": peer_review_lip_score,
                "total_score": total_score,
                "reviewed_enough_peers": _to_bool(row.get("evaluated_3_projects")),
                "passed": _to_bool(row.get("project_passed")),
            },
        )
        submission_count += 1

    return project, submission_count


def import_edition_scoring(
    edition: EditionSource, course_repos_dir: Path | None = None
) -> EditionImportResult:
    cohort = ensure_cohort(edition)
    hash_to_email = build_hash_to_email_map(edition.email_source_csvs)
    topics = (
        load_homework_topics(
            course_repos_dir,
            edition.course_slug,
            edition.year,
            edition.homeworks,
            start_month=edition.start_month,
        )
        if course_repos_dir is not None
        else {}
    )

    homeworks = []
    homework_submissions = 0
    recovered_timestamps = 0
    fallback_timestamps = 0
    recovered_links = 0
    empty_links = 0
    for position, source in enumerate(edition.homeworks):
        homework, count, recovered, fallback, links_recovered, links_empty = _import_homework(
            cohort, source, position, hash_to_email, topics.get(source.slug_part)
        )
        homeworks.append(homework)
        homework_submissions += count
        recovered_timestamps += recovered
        fallback_timestamps += fallback
        recovered_links += links_recovered
        empty_links += links_empty

    projects = []
    project_submissions = 0
    for position, project_source in enumerate(edition.projects):
        project, count = _import_project(cohort, project_source, position, hash_to_email)
        projects.append(project)
        project_submissions += count

    return EditionImportResult(
        cohort=cohort,
        homeworks=homeworks,
        projects=projects,
        homework_submissions=homework_submissions,
        project_submissions=project_submissions,
        submissions_with_recovered_timestamp=recovered_timestamps,
        submissions_with_fallback_timestamp=fallback_timestamps,
        submissions_with_recovered_links=recovered_links,
        submissions_without_recovered_links=empty_links,
    )


__all__ = [
    "EditionImportResult",
    "ensure_cohort",
    "import_edition_scoring",
]
