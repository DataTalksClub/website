"""A course's "Dates" list names its modules, drops "Teaching ends" and gives
each project attempt one row (owner feedback t4315u: "Напиши названия, убери
ненужное, объедини проект и ревью")."""

from datetime import date, datetime
from types import SimpleNamespace

from django.test import SimpleTestCase

from courses.course_page_content import FamilySyllabusRow, family_course_sections
from courses.course_schedule_rows import module_titles, tidy_schedule_rows
from courses.views.registration_marketing import registration_marketing

COPY = """\
## Dates (2026 cohort)

- Pre-Course Live Q&A: Tue 10 Nov 2026, 17:00–18:00 Europe/Berlin
- Course starts: Mon 16 Nov 2026
- Module 1 (three weeks): Mon 16 Nov – Sun 6 Dec 2026
- Module 2: Mon 7 – Sun 13 Dec 2026
- Module 3: Mon 14 – Sun 20 Dec 2026
- Module 4: Mon 21 – Sun 27 Dec 2026
- Teaching ends: Sun 27 Dec 2026
- Capstone submission, Attempt 1: Fri 15 Jan 2027
- Peer review, Attempt 1: Fri 22 Jan 2027
- Capstone submission, Attempt 2: Fri 29 Jan 2027
- Final peer review, Attempt 2: Fri 5 Feb 2027

## Program

- **Module 1 - Make it work.** Generative media workloads.
- **Module 2 - Make it intelligent.** Agents that use GPUs.
- **Module 3 - Make it scale.** Scaling, reliability and cost.
- **Module 4 - Make it production-ready.** Evaluation and production.
"""

CLAUSES = (
    '<span class="schedule-clause">Submit by %s</span>, '
    '<span class="schedule-clause">peer review by %s</span>'
)


def _rows(section):
    return [(str(row.label), str(row.value)) for row in section.rows]


class CampaignScheduleTests(SimpleTestCase):
    def test_the_screenshot_schedule_is_named_trimmed_and_merged(self):
        dates = registration_marketing(COPY, title="X").sections[0]

        self.assertEqual(
            _rows(dates),
            [
                ("Pre-Course Live Q&amp;A", "Tue 10 Nov 2026, 17:00–18:00 Europe/Berlin"),
                ("Course starts", "Mon 16 Nov 2026"),
                ("Module 1: Make it work", "Mon 16 Nov – Sun 6 Dec 2026"),
                ("Module 2: Make it intelligent", "Mon 7 – Sun 13 Dec 2026"),
                ("Module 3: Make it scale", "Mon 14 – Sun 20 Dec 2026"),
                ("Module 4: Make it production-ready", "Mon 21 – Sun 27 Dec 2026"),
                (
                    "Capstone project, Attempt 1",
                    CLAUSES % ("Fri 15 Jan 2027", "Fri 22 Jan 2027"),
                ),
                (
                    "Capstone project, Attempt 2",
                    CLAUSES % ("Fri 29 Jan 2027", "Fri 5 Feb 2027"),
                ),
            ],
        )

    def test_a_schedule_without_a_program_keeps_its_module_labels(self):
        rows = tidy_schedule_rows([("Module 1", "Mon"), ("Teaching ends", "Sun")])

        self.assertEqual(rows, [("Module 1", "Mon")])

    def test_an_attempt_without_its_review_is_left_alone(self):
        rows = tidy_schedule_rows([("Project, Attempt 1", "Mon 1 Jan")])

        self.assertEqual(rows, [("Project, Attempt 1", "Mon 1 Jan")])

    def test_unnumbered_program_steps_are_numbered_in_order_skipping_projects(self):
        self.assertEqual(
            module_titles(["Docker", "Orchestration", "Project", "Extras (Optional)"]),
            {1: "Docker", 2: "Orchestration"},
        )

    def test_titles_are_escaped(self):
        rows = tidy_schedule_rows(
            [("Module 1", "Mon")], program_labels=["Module 1 - A <b>&amp;</b> B"]
        )

        self.assertEqual(str(rows[0][0]), "Module 1: A &amp; B")


class RecordScheduleTests(SimpleTestCase):
    def test_a_project_row_carries_its_peer_review_deadline(self):
        cohort = SimpleNamespace(
            identifier="2027", start_date=date(2027, 1, 18), end_date=date(2027, 4, 12)
        )

        built = family_course_sections(
            schedule_cohort=cohort,
            schedule_items=[
                ("Homework 1: Docker", date(2027, 1, 25)),
                ("Project Attempt 1", datetime(2027, 3, 22, 23), datetime(2027, 3, 29, 23)),
            ],
            syllabus_rows=(FamilySyllabusRow(index="01", title="Docker", summary="", url=""),),
        )

        self.assertEqual(
            _rows(built.sections[0]),
            [
                ("Course starts", "Mon 18 Jan 2027"),
                ("Homework 1: Docker", "Mon 25 Jan 2027"),
                ("Project Attempt 1", CLAUSES % ("Mon 22 Mar 2027", "Mon 29 Mar 2027")),
                ("Course ends", "Mon 12 Apr 2027"),
            ],
        )
