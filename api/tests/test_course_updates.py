import json

from accounts.models import User
from api.tests.course_api_base import CourseAPITestBase
from courses.models.cohort import Cohort, Enrollment


class CourseUpdateAPITestCase(CourseAPITestBase):
    def test_patch_course(self):
        payload = self.patch_course_payload()
        body = json.dumps(payload)

        response = self.client.patch(
            "/api/courses/ml-zoomcamp/",
            body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assert_patched_course_payload(data)
        self.assert_persisted_course_patch()

    def test_patch_course_rejects_invalid_date_range(self):
        payload = {
            "start_date": "2026-05-01",
            "end_date": "2026-04-01",
        }
        body = json.dumps(payload)

        response = self.client.patch(
            "/api/courses/ml-zoomcamp/",
            body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "validation_error")


class CourseUpdateValidationAPITestCase(CourseAPITestBase):
    def test_patch_course_rejects_invalid_date_format(self):
        payload = {"start_date": "01/15/2026"}
        body = json.dumps(payload)

        response = self.client.patch(
            "/api/courses/ml-zoomcamp/",
            body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_date")

    def test_patch_course_invalid_field(self):
        payload = {"slug": "changed"}
        body = json.dumps(payload)

        response = self.client.patch(
            "/api/courses/ml-zoomcamp/",
            body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_field")


class CourseYearAPITestCase(CourseAPITestBase):
    """The year is the path segment of every certificate URL of the cohort."""

    def patch_year(self, year):
        return self.client.patch(
            "/api/courses/ml-zoomcamp/",
            json.dumps({"year": year}),
            content_type="application/json",
        )

    def test_year_is_settable_until_a_certificate_is_issued(self):
        response = self.patch_year(2031)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["year"], 2031)
        cohort = Cohort.objects.get(slug="ml-zoomcamp")
        self.assertEqual(cohort.year, 2031)

        student = User.objects.create_user(username="grad", email="grad@example.test")
        Enrollment.objects.create(
            student=student, course=cohort, certificate_url="https://example.test/c.pdf"
        )
        response = self.patch_year(2032)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "year_has_certificates")
        # Sending the current year with other changes is not a change of year.
        self.assertEqual(self.patch_year(2031).status_code, 200)

    def test_year_must_be_a_plausible_free_whole_number(self):
        for year in ("2031", True, 31, None):
            with self.subTest(year=year):
                response = self.patch_year(year)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["code"], "invalid_year")
        cohort = Cohort.objects.get(slug="ml-zoomcamp")
        Cohort.objects.create(
            course=cohort.course, slug="other-cohort", identifier="other", title="O", year=2033
        )
        response = self.patch_year(2033)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "validation_error")
