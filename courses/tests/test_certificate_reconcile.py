from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import TestCase, override_settings

from accounts.models import User
from core.dead_work import build_report, render
from core.models import AuditEvent
from courses.certificate_jobs import reconcile_certificates
from courses.models.certificate import (
    AutomatedCertificateIssue,
    CertificateSigner,
    CertificateTemplate,
)
from courses.models.cohort import Cohort, Course, Enrollment
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.services import certificate_queue as queue
from courses.services import certificates as svc
from courses.services.certificate_health import certificate_warnings
from courses.services.certificates import certificate_course_name, certificate_date

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
ACTIVATED = NOW - timedelta(days=2)
State = AutomatedCertificateIssue.State


class CertificateReconcileTests(TestCase):
    def setUp(self) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": ACTIVATED.isoformat(),
            "JOBS_BACKEND": "sync",
            "JOBS_PARALLEL_HANDLERS": (queue.ISSUE_HANDLER,),
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.course = Course.objects.create(slug="cert-course", title="Cert course")
        self.template = CertificateTemplate.objects.create(
            course=self.course, banner_size="t", s3_bucket="t"
        )
        self.cohort = Cohort.objects.create(
            course=self.course, slug="cert-course-2026", title="Cert course 2026", year=2026
        )
        self.signer = CertificateSigner.objects.create(
            cohort=self.cohort,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image="data:image/png;base64,iVBORw0KGgo=",
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="p1",
            title="p1",
            submission_due_date=NOW - timedelta(days=1, hours=13),
            peer_review_due_date=NOW - timedelta(hours=13),
            state=ProjectState.COMPLETED.value,
        )

    def graduate(
        self, idx: int, *, certificate_url: str = "", certificate_name: str | None = "Ada Learner"
    ) -> Enrollment:
        user = User.objects.create_user(username=f"g{idx}", email=f"g{idx}@example.test")
        enrollment = Enrollment.objects.create(
            student=user,
            course=self.cohort,
            certificate_url=certificate_url,
            certificate_name=certificate_name,
            display_name="Competent Herschel",
        )
        ProjectSubmission.objects.create(
            project=self.project, student=user, enrollment=enrollment, passed=True
        )
        return enrollment

    def advance(self, **kwargs: int) -> None:
        self.clock.return_value += timedelta(**kwargs)

    def run_queue(self, render=None, *, reconcile: bool = True, max_jobs: int = 50):
        """Reconcile, then run the queued jobs the way the worker does, one after another."""
        from community_base.jobs.runner import run_intent

        render = render or MagicMock(return_value=b"pdf")
        with (
            patch.object(svc, "render", render),
            patch.object(queue, "_s3_client") as s3,
            patch("courses.services.deadline_notices.submit_batch") as submit,
        ):
            if reconcile:
                reconcile_certificates()
            for _ in range(max_jobs):
                job = JobIntent.objects.filter(
                    handler=queue.ISSUE_HANDLER, status__in=JobIntent.CLAIMABLE_STATUSES
                ).first()
                if job is None:
                    break
                run_intent(job.pk)
        return s3.return_value, submit

    def states(self) -> dict[int, str]:
        return dict(AutomatedCertificateIssue.objects.values_list("enrollment_id", "state"))

    def test_skips_codename_only_graduate_and_issues_profile_name(self) -> None:
        nameless = self.graduate(1, certificate_name=None)
        named = self.graduate(2, certificate_name=None)
        LearnerProfile.objects.create(user=named.student, certificate_name="Profile Name")
        render = MagicMock(return_value=b"certificate")

        s3, _ = self.run_queue(render)

        self.assertEqual(self.states(), {nameless.pk: State.SKIPPED, named.pk: State.ISSUED})
        skip = AutomatedCertificateIssue.objects.get(enrollment=nameless)
        self.assertEqual(skip.last_error, "no name on record")
        nameless.refresh_from_db()
        self.assertFalse(nameless.certificate_url)
        self.assertEqual(s3.put_object.call_count, 2)
        self.assertEqual(
            [call.args[2]["name"] for call in render.call_args_list], ["Profile Name"] * 2
        )
        self.assertFalse(
            EmailDelivery.objects.filter(recipient_email=nameless.student.email).exists()
        )
        self.assertFalse(queue.due_rows(self.project).exists())

        LearnerProfile.objects.create(user=nameless.student, certificate_name="Corrected Name")
        self.advance(minutes=15)
        render.reset_mock()
        self.run_queue(render)
        skip.refresh_from_db()
        self.assertEqual((skip.state, skip.last_error), (State.ISSUED, ""))
        self.assertEqual(
            [call.args[2]["name"] for call in render.call_args_list], ["Corrected Name"] * 2
        )

    def test_selected_manual_skip_is_returned_and_audited(self) -> None:
        enrollment = self.graduate(1, certificate_name=None)
        payload = {"confirm": self.cohort.slug, "enrollment_ids": [enrollment.pk]}
        with patch.object(svc, "render") as render, patch.object(svc, "_s3_client") as s3:
            result = svc.issue_service(payload, cohort_slug=self.cohort.slug)
        self.assertEqual(result["issued"], [])
        self.assertEqual(
            result["skipped"], [{"enrollment_id": enrollment.pk, "reason": "no name on record"}]
        )
        render.assert_not_called()
        s3.assert_not_called()
        event = AuditEvent.objects.get(action="courses.certificate.issue_skipped")
        self.assertEqual(event.target_label, str(enrollment.pk))
        self.assertEqual(event.metadata["reason"], "no name on record")

    def test_existing_queue_row_without_name_is_skipped_before_setup(self) -> None:
        enrollment = self.graduate(1, certificate_name=None)
        row = AutomatedCertificateIssue.objects.create(project=self.project, enrollment=enrollment)
        self.signer.delete()

        with patch.object(svc, "render") as render:
            self.assertEqual(queue.issue_chunk(self.project), 0)

        render.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.last_error), (State.SKIPPED, "no name on record"))

    def test_issues_and_notifies_once_and_skips_manual_certificates(self) -> None:
        manual = self.graduate(1, certificate_url="https://example.test/manual.pdf")
        new = self.graduate(2)
        s3, submit = self.run_queue()
        self.assertEqual(s3.put_object.call_count, 2)
        self.assertEqual(self.states(), {new.pk: State.ISSUED})
        manual.refresh_from_db()
        self.assertEqual(manual.certificate_url, "https://example.test/manual.pdf")
        submit.assert_called_once()
        self.assertEqual(
            list(EmailDelivery.objects.values_list("recipient_email", flat=True)),
            [new.student.email],
        )
        EmailDelivery.objects.update(state=EmailDelivery.State.PROVIDER_ACCEPTED)

        # Later runs: nothing queued, rendered, published or mailed.
        jobs = JobIntent.objects.filter(handler=queue.ISSUE_HANDLER).count()
        for _ in range(2):
            self.advance(minutes=15)
            s3, submit = self.run_queue()
            s3.put_object.assert_not_called()
            submit.assert_not_called()
        self.assertEqual(EmailDelivery.objects.count(), 1)
        self.assertEqual(JobIntent.objects.filter(handler=queue.ISSUE_HANDLER).count(), jobs)

    def test_cohort_issued_entirely_by_hand_creates_no_row_job_or_mail(self) -> None:
        for idx in range(3):
            self.graduate(idx, certificate_url=f"https://example.test/{idx}.pdf")
        s3, submit = self.run_queue()
        s3.put_object.assert_not_called()
        submit.assert_not_called()
        self.assertEqual(self.states(), {})
        self.assertFalse(JobIntent.objects.filter(handler=queue.ISSUE_HANDLER).exists())

    def test_queue_is_worked_in_chunks_and_mails_when_it_is_empty(self) -> None:
        graduates = [self.graduate(idx) for idx in range(5)]
        with patch.object(queue, "CHUNK_SECONDS", 2):
            ticks = iter(range(1000))
            with patch.object(queue.time, "monotonic", side_effect=lambda: next(ticks)):
                _, submit = self.run_queue(max_jobs=1)
                self.assertEqual(
                    AutomatedCertificateIssue.objects.filter(state=State.ISSUED).count(), 1
                )
                self.run_queue(reconcile=False)
        self.assertEqual(self.states(), {g.pk: State.ISSUED for g in graduates})
        self.assertEqual(
            JobIntent.objects.filter(handler=queue.ISSUE_HANDLER, status="succeeded").count(), 5
        )
        self.assertEqual(EmailDelivery.objects.count(), 5)

    def test_a_job_that_dies_mid_certificate_is_resumed_without_repeating_the_done_ones(
        self,
    ) -> None:
        graduates = [self.graduate(idx) for idx in range(3)]
        calls = []

        def dies_on_the_second_certificate(template, fmt, spec, **kwargs):
            calls.append(spec["certificate_url"])
            if len(calls) == 3:
                raise KeyboardInterrupt  # what a killed container looks like: nothing is caught
            return b"pdf"

        with self.assertRaises(KeyboardInterrupt):
            self.run_queue(MagicMock(side_effect=dies_on_the_second_certificate))
        self.assertEqual(AutomatedCertificateIssue.objects.filter(state=State.ISSUED).count(), 1)
        # The killed job is swept as dead; the next reconcile starts another one.
        JobIntent.objects.filter(handler=queue.ISSUE_HANDLER).update(
            status="dead", lease_token=None, lease_expires_at=None
        )
        self.advance(seconds=1)
        render = MagicMock(return_value=b"pdf")
        self.run_queue(render)
        # The interrupted row is still leased, so only the untouched one was issued.
        self.assertEqual(render.call_count, 2)
        self.advance(minutes=15)
        render = MagicMock(return_value=b"pdf")
        self.run_queue(render)
        self.assertEqual(render.call_count, 2)
        self.assertEqual(self.states(), {g.pk: State.ISSUED for g in graduates})
        self.assertEqual(EmailDelivery.objects.count(), 3)

    def test_a_row_claimed_by_one_job_is_not_taken_by_another(self) -> None:
        self.graduate(1)
        with patch.object(queue, "_start_job"):
            queue.queue_certificates(self.project)
        self.assertIsNotNone(queue._claim(self.project))
        self.assertIsNone(queue._claim(self.project))
        self.advance(minutes=11)
        self.assertIsNotNone(queue._claim(self.project))

    def test_failed_render_is_a_stored_retryable_state_and_does_not_stop_the_others(self) -> None:
        first, second = self.graduate(1), self.graduate(2)
        failing_url = svc.certificate_hash(first.student.email)

        def broken(template, fmt, spec, **kwargs):
            if failing_url in spec["certificate_url"]:
                raise svc.CertificateError("renderer_error", "Renderer returned HTTP 502.", 502)
            return b"pdf"

        self.run_queue(MagicMock(side_effect=broken))
        self.assertEqual(self.states(), {first.pk: State.FAILED, second.pk: State.ISSUED})
        row = AutomatedCertificateIssue.objects.get(enrollment=first)
        self.assertEqual((row.attempts, row.last_error), (1, "renderer_error"))
        self.assertEqual(row.available_at, NOW + queue.FIRST_RETRY)
        # The one that was issued is mailed although another one failed.
        self.assertEqual(EmailDelivery.objects.get().recipient_email, second.student.email)
        self.assertEqual(certificate_warnings(NOW - timedelta(hours=1), NOW, digest=True), [])

        # Still failing two hours later: reported in the hourly run once, and in the digest.
        self.advance(hours=2)
        self.run_queue(MagicMock(side_effect=broken))
        now = self.clock.return_value
        hour = timedelta(hours=1)
        self.assertIn(
            "1 certificates of cert-course-2026 fail to issue",
            certificate_warnings(now - hour, now, digest=True)[0],
        )
        reported = [
            len(certificate_warnings(NOW + hour * n, NOW + hour * (n + 1), digest=False))
            for n in range(5)
        ]
        self.assertEqual(sum(reported), 1)

        # The renderer is back: the row heals on its own and only that student is mailed.
        self.advance(hours=2)
        self.run_queue()
        row.refresh_from_db()
        self.assertEqual((row.state, row.last_error), (State.ISSUED, ""))
        self.assertIsNone(row.failing_since)
        self.assertEqual(EmailDelivery.objects.count(), 2)

    def test_cohort_without_its_own_signer_is_never_issued(self) -> None:
        self.signer.delete()
        self.graduate(1)
        self.graduate(2)
        render = MagicMock(return_value=b"pdf")
        s3, submit = self.run_queue(render)
        render.assert_not_called()
        submit.assert_not_called()
        self.assertEqual(
            set(AutomatedCertificateIssue.objects.values_list("state", "last_error")),
            {(State.FAILED, "certificate_signer_not_configured")},
        )
        with self.assertRaises(svc.CertificateError):
            svc.preview_certificate(self.cohort, "Rick Astley")

    def test_signer_missing_is_reported_before_the_last_project_closes(self) -> None:
        self.signer.delete()
        Project.objects.filter(pk=self.project.pk).update(
            peer_review_due_date=NOW + timedelta(days=10)
        )
        warnings = certificate_warnings(NOW - timedelta(days=1), NOW, digest=True)
        self.assertEqual(len(warnings), 1)
        self.assertIn("cert-course-2026 closes a project", warnings[0])

    @override_settings(CERTIFICATE_AWS_ACCESS_KEY_ID="", CERTIFICATE_AWS_SECRET_ACCESS_KEY="")
    def test_missing_aws_credentials_are_stored_before_any_render(self) -> None:
        self.graduate(1)
        render = MagicMock(return_value=b"pdf")
        with patch.object(svc, "render", render), patch.object(queue, "_start_job"):
            queue.queue_certificates(self.project)
            queue.issue_chunk(self.project)
        render.assert_not_called()
        row = AutomatedCertificateIssue.objects.get()
        self.assertEqual(row.last_error, "certificate_aws_not_configured")

    def test_certificate_issued_by_hand_while_queued_is_left_alone_and_not_mailed(self) -> None:
        enrollment = self.graduate(1)
        manual = "https://example.test/manual.pdf"

        def issued_meanwhile(template, fmt, spec, **kwargs):
            Enrollment.objects.filter(pk=enrollment.pk).update(certificate_url=manual)
            return b"pdf"

        self.run_queue(MagicMock(side_effect=issued_meanwhile))
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.certificate_url, manual)
        self.assertEqual(self.states(), {})
        self.assertFalse(EmailDelivery.objects.exists())

    def test_late_graduate_is_sent_in_a_new_batch_not_the_first(self) -> None:
        self.graduate(1)
        _, first = self.run_queue()
        first_key = first.call_args.args[0].idempotency_key
        EmailDelivery.objects.update(state=EmailDelivery.State.PROVIDER_ACCEPTED)
        self.graduate(2)
        self.advance(minutes=15)
        _, second = self.run_queue()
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
        s3, _ = self.run_queue()
        s3.put_object.assert_not_called()
        self.assertFalse(AutomatedCertificateIssue.objects.exists())

    def test_staff_can_queue_an_old_cohort_from_the_issue_service(self) -> None:
        self.project.peer_review_due_date = ACTIVATED - timedelta(days=30)
        self.project.save()
        missing = self.graduate(1)
        self.graduate(2, certificate_url="https://example.test/manual.pdf")
        plan = svc.issue_service({}, cohort_slug=self.cohort.slug)
        self.assertEqual((plan["graduate_count"], plan["missing_count"]), (2, 1))
        with patch.object(queue, "_s3_client"):
            result = svc.issue_service({"confirm": self.cohort.slug}, cohort_slug=self.cohort.slug)
        self.assertEqual((result["queued"], result["issued"]), (1, []))
        self.run_queue(reconcile=False)
        self.assertEqual(self.states(), {missing.pk: State.ISSUED})

    def test_a_request_renders_only_a_few_named_certificates(self) -> None:
        ids = [self.graduate(idx).pk for idx in range(4)]
        with self.assertRaises(svc.CertificateError) as caught:
            svc.issue_service(
                {"confirm": self.cohort.slug, "enrollment_ids": ids},
                cohort_slug=self.cohort.slug,
            )
        self.assertEqual(caught.exception.code, "too_many_for_request")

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
        self.run_queue()
        self.assertFalse(AutomatedCertificateIssue.objects.exists())

    def test_cohort_fields_override_printed_date_and_course_name(self) -> None:
        self.assertEqual(certificate_date(self.cohort, self.template), "11 December 2026")
        self.assertEqual(certificate_course_name(self.cohort), "Cert course 2026")
        self.cohort.certificate_date = date(2026, 12, 20)
        self.cohort.certificate_course_name = "Cert Course Zoomcamp 2026"
        self.assertEqual(certificate_date(self.cohort, self.template), "20 December 2026")
        self.assertEqual(certificate_course_name(self.cohort), "Cert Course Zoomcamp 2026")

    def test_render_retries_a_transient_502(self) -> None:
        def response(status):
            return MagicMock(status_code=status, content=b"pdf" if status == 200 else b"")

        with (
            self.settings(BANNER_GENERATOR_URL="https://renderer.test", BANNER_GENERATOR_TOKEN=""),
            patch.object(
                svc.requests, "post", side_effect=[response(502), response(503), response(200)]
            ),
            patch.object(svc.time, "sleep") as sleep,
        ):
            self.assertEqual(svc.render(self.template, "pdf", {}), b"pdf")
        self.assertEqual(sleep.call_count, 2)


class CertificateCredentialWarningTests(TestCase):
    def test_expiring_bot_credential_is_reported_until_a_successor_exists(self) -> None:
        from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
        from management_auth.models import APICredential, APIPrincipal
        from management_auth.services import create_principal
        from management_auth.tokens import encode_secret, generate_token

        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE, name="bot", identity_snapshot="certificates-bot:1"
        )

        def credential(days: int) -> None:
            token = generate_token()
            APICredential.objects.create(
                principal=principal,
                name="bot",
                prefix=token.prefix,
                digest_algorithm=DIGEST_ALGORITHM,
                digest_version=DIGEST_VERSION,
                secret_digest=encode_secret(token.secret),
                scopes=["courses.certificate.issue"],
                expires_at=NOW + timedelta(days=days),
            )

        def warnings(now: datetime) -> list[str]:
            return certificate_warnings(now - timedelta(days=1), now, digest=True)

        credential(30)
        self.assertEqual(warnings(NOW), [])
        self.assertIn("expires on 2027-01-11", warnings(NOW + timedelta(days=17))[0])
        self.assertIn("expired on 2027-01-11", warnings(NOW + timedelta(days=31))[0])
        report = build_report(NOW + timedelta(days=17), digest=True)
        assert report is not None
        subject, body = render(report)
        self.assertIn("1 certificate problems", subject)
        self.assertIn("rotate it", body)
        credential(80)
        self.assertEqual(warnings(NOW + timedelta(days=17)), [])
