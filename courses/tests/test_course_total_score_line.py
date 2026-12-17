"""The cohort page's "Total score" line prints a real zero (audit bug 12).

``default`` treats 0 as missing and printed "N/A" for a learner whose scored
total is 0; only a score that does not exist yet (``None``) reads "N/A".
"""

from pathlib import Path

from django.conf import settings

from courses.models import Enrollment
from courses.tests.course_view_base import CourseDetailViewTestBase


class CourseTotalScoreLineTests(CourseDetailViewTestBase):
    def score_line(self, total_score):
        Enrollment.objects.filter(pk=self.enrollment.pk).update(total_score=total_score)
        self.course.first_homework_scored = True
        self.course.save()

        response = self.get_course_response(login=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_score"], total_score)
        body = response.content.decode()
        start = body.index('<p class="course-score">')
        return " ".join(body[start : body.index("</p>", start)].split())

    def test_zero_score_prints_zero(self):
        line = self.score_line(0)

        self.assertIn("<strong>0</strong>", line)
        self.assertNotIn("N/A", line)

    def test_positive_score_prints_the_score(self):
        self.assertIn("<strong>42</strong>", self.score_line(42))

    def test_template_prints_na_only_for_a_missing_score(self):
        template = (
            Path(settings.BASE_DIR) / "courses" / "templates" / "courses" / "course.html"
        ).read_text(encoding="utf-8")
        self.assertIn('{{ total_score|default_if_none:"N/A" }}', template)
        self.assertNotIn('total_score|default:"N/A"', template)
