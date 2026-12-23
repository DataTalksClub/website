from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import TestCase

from accounts.models import User
from courses.certificate_jobs import reconcile_certificates
from courses.models.certificate import AutomatedCertificateIssue, CertificateTemplate
from courses.models.cohort import Cohort, Course, Enrollment
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.services.certificates import certificate_course_name, certificate_date

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
ACTIVATED = NOW - timedelta(days=2)


class CertificateReconcileTests(TestCase):
    def setUp(self) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": ACTIVATED.isoformat(),
            "JOBS_BACKEND": "sync",
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.course = Course.objects.create(slug="cert-course", title="Cert course")
        self.template = CertificateTemplate.objects.create(
            course=self.course, banner_size="t", s3_bucket="t"
        )
        self.cohort = Cohort.objects.create(
            course=self.course, slug="cert-course-2026", title="Cert course 2026", year=2026
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="p1",
            title="p1",
            submission_due_date=NOW - timedelta(days=1, hours=13),
            peer_review_due_date=NOW - timedelta(hours=13),
            state=ProjectState.COMPLETED.value,
        )

    def graduate(self, idx: int, *, certificate_url: str = "") -> Enrollment:
        user = User.objects.create_user(username=f"g{idx}", email=f"g{idx}@example.test")
        enrollment = Enrollment.objects.create(
            student=user, course=self.cohort, certificate_url=certificate_url
        )
        ProjectSubmission.objects.create(
            project=self.project, student=user, enrollment=enrollment, passed=True
        )
        return enrollment

    def run_reconcile(self):
        with (
            patch("courses.services.certificates.render", return_value=b"pdf"),
            patch("courses.services.certificates._s3_client") as s3,
            patch("courses.services.deadline_notices.submit_batch") as submit,
        ):
            reconcile_certificates()
        return s3, submit

    def test_issues_and_notifies_once_and_skips_manual_certificates(self) -> None:
        manual = self.graduate(1, certificate_url="https://example.test/manual.pdf")
        new = self.graduate(2)
        s3, submit = self.run_reconcile()
        self.assertEqual(s3.return_value.put_object.call_count, 2)
        issue = AutomatedCertificateIssue.objects.get()
        self.assertEqual(issue.enrollment_id, new.pk)
        manual.refresh_from_db()
        self.assertEqual(manual.certificate_url, "https://example.test/manual.pdf")
        submit.assert_called_once()
        self.assertEqual(
            list(EmailDelivery.objects.values_list("recipient_email", flat=True)),
            [new.student.email],
        )

        # Second run: nothing rendered, nothing published, no new delivery.
        sent_before = EmailDelivery.objects.count()
        s3, submit = self.run_reconcile()
        s3.return_value.put_object.assert_not_called()
        self.assertEqual(AutomatedCertificateIssue.objects.count(), 1)
        self.assertEqual(EmailDelivery.objects.count(), sent_before)

    def test_late_graduate_is_sent_in_a_new_batch_not_the_first(self) -> None:
        self.graduate(1)
        _, first = self.run_reconcile()
        first_key = first.call_args.args[0].idempotency_key
        EmailDelivery.objects.update(state=EmailDelivery.State.PROVIDER_ACCEPTED)
        self.graduate(2)
        _, second = self.run_reconcile()
        second.assert_called_once()
        batch = second.call_args.args[0]
        self.assertNotEqual(batch.idempotency_key, first_key)
        self.assertEqual(len(batch.members), 1)
        self.assertEqual(AutomatedCertificateIssue.objects.count(), 2)

    def test_cohort_before_automation_start_is_left_alone(self) -> None:
        self.project.peer_review_due_date = ACTIVATED - timedelta(days=30)
        self.project.submission_due_date = ACTIVATED - timedelta(days=40)
        self.project.save()
        self.graduate(1)
        s3, submit = self.run_reconcile()
        s3.return_value.put_object.assert_not_called()
        self.assertFalse(AutomatedCertificateIssue.objects.exists())

    def test_unsettled_cohort_waits(self) -> None:
        Project.objects.create(
            course=self.cohort,
            slug="p2",
            title="p2",
            submission_due_date=NOW + timedelta(days=5),
            peer_review_due_date=NOW + timedelta(days=12),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        self.graduate(1)
        s3, _ = self.run_reconcile()
        s3.return_value.put_object.assert_not_called()

    def test_cohort_fields_override_printed_date_and_course_name(self) -> None:
        self.assertEqual(certificate_date(self.cohort, self.template), "11 December 2026")
        self.assertEqual(certificate_course_name(self.cohort), "Cert course 2026")
        self.cohort.certificate_date = date(2026, 12, 20)
        self.cohort.certificate_course_name = "Cert Course Zoomcamp 2026"
        self.assertEqual(certificate_date(self.cohort, self.template), "20 December 2026")
        self.assertEqual(certificate_course_name(self.cohort), "Cert Course Zoomcamp 2026")

    def test_one_failed_render_does_not_block_the_other_graduates(self) -> None:
        from courses.services.certificates import CertificateError

        first = self.graduate(1)
        second = self.graduate(2)

        calls = {"n": 0}

        def flaky(template, fmt, spec):
            calls["n"] += 1
            if calls["n"] == 1:  # the first graduate's pdf render fails
                raise CertificateError("renderer_error", "Renderer returned HTTP 502.", 502)
            return b"pdf"

        with (
            patch("courses.services.certificates.render", side_effect=flaky),
            patch("courses.services.certificates._s3_client"),
            patch("courses.services.deadline_notices.submit_batch"),
            self.assertRaises(CertificateError),
        ):
            reconcile_certificates()
        self.assertEqual(AutomatedCertificateIssue.objects.count(), 1)
        # The next scheduled run issues only the one left.
        self.run_reconcile()
        self.assertEqual(AutomatedCertificateIssue.objects.count(), 2)
        self.assertEqual(
            {i.enrollment_id for i in AutomatedCertificateIssue.objects.all()},
            {first.pk, second.pk},
        )

    def test_render_retries_a_transient_502(self) -> None:
        from courses.services import certificates

        class Response:
            def __init__(self, status):
                self.status_code = status
                self.content = b"pdf" if status == 200 else b""

        answers = iter([Response(502), Response(503), Response(200)])
        with (
            self.settings(BANNER_GENERATOR_URL="https://renderer.test", BANNER_GENERATOR_TOKEN=""),
            patch(
                "courses.services.certificates.requests.post",
                side_effect=lambda *a, **k: next(answers),
            ),
            patch("courses.services.certificates.time.sleep") as sleep,
        ):
            self.assertEqual(certificates.render(self.template, "pdf", {}), b"pdf")
        self.assertEqual(sleep.call_count, 2)

    def test_issued_certificates_are_sent_even_when_another_render_fails(self) -> None:
        from courses.services.certificates import CertificateError

        self.graduate(1)
        self.graduate(2)
        calls = {"n": 0}

        def flaky(template, fmt, spec):
            calls["n"] += 1
            if calls["n"] == 1:
                raise CertificateError("renderer_error", "Renderer returned HTTP 502.", 502)
            return b"pdf"

        with (
            patch("courses.services.certificates.render", side_effect=flaky),
            patch("courses.services.certificates._s3_client"),
            patch("courses.services.deadline_notices.submit_batch") as submit,
            self.assertRaises(CertificateError),
        ):
            reconcile_certificates()
        submit.assert_called_once()
        self.assertEqual(len(submit.call_args.args[0].members), 1)
