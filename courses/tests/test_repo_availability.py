"""Project repository availability: classifier, two-check rule and admin API service."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from courses.models import Cohort, Course, Enrollment, Project, ProjectSubmission, User
from courses.models.project import RepoStatus
from courses.services import repo_availability as availability
from courses.services.project_repo_status_admin import (
    ProjectRepoStatusError,
    list_project_repos,
    update_project_repo,
)
from courses.services.repo_availability import Probe, classify_git, classify_http

DUE = timezone.now() + timedelta(days=7)


class ClassifierTests(SimpleTestCase):
    def test_http_answers(self) -> None:
        cases = {
            200: RepoStatus.AVAILABLE,
            404: RepoStatus.NOT_FOUND,
            401: RepoStatus.PRIVATE,
            451: RepoStatus.PRIVATE,
            403: RepoStatus.UNKNOWN,
            429: RepoStatus.UNKNOWN,
            500: RepoStatus.UNKNOWN,
            502: RepoStatus.UNKNOWN,
            None: RepoStatus.UNKNOWN,
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                self.assertEqual(classify_http(code).status, expected)

    def test_a_redirect_to_sign_in_is_private(self) -> None:
        self.assertEqual(
            classify_http(200, "https://github.com/login?return_to=x").status, RepoStatus.PRIVATE
        )
        self.assertEqual(
            classify_http(200, "https://github.com/new-owner/renamed").status,
            RepoStatus.AVAILABLE,
        )

    def test_git_answers(self) -> None:
        self.assertEqual(classify_git(0, "").status, RepoStatus.AVAILABLE)
        missing = (
            "fatal: could not read Username for 'https://github.com': terminal prompts disabled"
        )
        self.assertEqual(classify_git(128, missing).status, RepoStatus.NOT_FOUND)
        self.assertEqual(
            classify_git(128, "remote: Repository not found.").status, RepoStatus.NOT_FOUND
        )
        self.assertEqual(classify_git(None, "").status, RepoStatus.UNKNOWN)
        for network in (
            "fatal: unable to access 'https://github.com/a/b/': Could not resolve host: github.com",
            "fatal: unable to access: The requested URL returned error: 429",
            "fatal: unable to access: The requested URL returned error: 502",
        ):
            with self.subTest(network=network):
                self.assertEqual(classify_git(128, network).status, RepoStatus.UNKNOWN)

    def test_network_error_is_unknown_never_not_found(self) -> None:
        import requests

        session = mock.Mock()
        session.head.side_effect = requests.ConnectionError("boom")
        self.assertEqual(availability.probe_http("a/b", session).status, RepoStatus.UNKNOWN)
        session.head.side_effect = requests.Timeout("slow")
        self.assertEqual(availability.probe_http("a/b", session).status, RepoStatus.UNKNOWN)

    def test_repo_slug(self) -> None:
        self.assertEqual(availability.repo_slug("https://github.com/A/b.git"), "A/b")
        self.assertEqual(availability.repo_slug("https://github.com/a/b/tree/main/x"), "a/b")
        self.assertEqual(availability.repo_slug("https://gitlab.com/a/b"), "")
        self.assertEqual(availability.repo_slug("https://github.com/a"), "")


class RepoStatusDataMixin:
    family: Course
    cohort: Cohort
    project: Project

    @classmethod
    def make_project(cls) -> None:
        cls.family = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=cls.family,
            slug="llm-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="LLM Zoomcamp 2026",
            description="",
            visible=True,
        )
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="project-1",
            title="Project 1",
            submission_due_date=DUE,
            peer_review_due_date=DUE,
        )

    @classmethod
    def submission(cls, github_link: str, **fields) -> ProjectSubmission:
        count = ProjectSubmission.objects.count()
        user = User.objects.create_user(
            username=f"repo-learner-{count}",
            email=f"repo-learner-{count}@example.com",
            password="x",
        )
        enrollment = Enrollment.objects.create(student=user, course=cls.cohort)
        return ProjectSubmission.objects.create(
            project=cls.project,
            student=user,
            enrollment=enrollment,
            github_link=github_link,
            **fields,
        )


def _fixed(results: dict[str, RepoStatus]):
    def probe(slug: str) -> Probe:
        return Probe(results[slug.lower()], "test")

    return probe


class CheckRepositoriesTests(RepoStatusDataMixin, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.make_project()

    def run_check(self, results, **kwargs):
        return availability.check_repositories(
            probe_fn=_fixed(results),
            confirm_fn=_fixed(kwargs.pop("confirm", results)),
            sleep=lambda _seconds: None,
            **kwargs,
        )

    def test_one_failed_check_does_not_mark_a_repo_removed(self) -> None:
        row = self.submission("https://github.com/learner/gone")

        self.run_check({"learner/gone": RepoStatus.NOT_FOUND}, check_all=True)

        row.refresh_from_db()
        self.assertEqual(row.repo_status, RepoStatus.UNKNOWN)
        self.assertIsNotNone(row.repo_status_failed_at)
        self.assertIsNotNone(row.repo_status_checked_at)

    def test_a_second_failure_an_hour_later_confirms(self) -> None:
        row = self.submission("https://github.com/learner/gone")
        self.run_check({"learner/gone": RepoStatus.NOT_FOUND}, check_all=True)
        ProjectSubmission.objects.filter(pk=row.pk).update(
            repo_status_failed_at=timezone.now() - timedelta(minutes=30)
        )

        # Too early: not due, and even when forced the failure is not confirmed.
        self.run_check({"learner/gone": RepoStatus.NOT_FOUND}, check_all=True)
        row.refresh_from_db()
        self.assertEqual(row.repo_status, RepoStatus.UNKNOWN)

        ProjectSubmission.objects.filter(pk=row.pk).update(
            repo_status_failed_at=timezone.now() - timedelta(hours=1, minutes=1)
        )
        report = self.run_check({"learner/gone": RepoStatus.NOT_FOUND})
        row.refresh_from_db()
        self.assertEqual(report.checked, 1)
        self.assertEqual(row.repo_status, RepoStatus.NOT_FOUND)
        self.assertIsNone(row.repo_status_failed_at)

    def test_confirm_now_rechecks_failures_at_the_end_of_the_run(self) -> None:
        gone = self.submission("https://github.com/learner/gone")
        flaky = self.submission("https://github.com/learner/flaky")
        live = self.submission("https://github.com/learner/live")

        report = self.run_check(
            {
                "learner/gone": RepoStatus.NOT_FOUND,
                "learner/flaky": RepoStatus.NOT_FOUND,
                "learner/live": RepoStatus.AVAILABLE,
            },
            confirm={"learner/gone": RepoStatus.NOT_FOUND, "learner/flaky": RepoStatus.AVAILABLE},
            check_all=True,
            confirm_now=True,
        )

        for row in (gone, flaky, live):
            row.refresh_from_db()
        self.assertEqual(report.confirmed_now, 1)
        self.assertEqual(gone.repo_status, RepoStatus.NOT_FOUND)
        self.assertEqual(flaky.repo_status, RepoStatus.AVAILABLE)
        self.assertEqual(live.repo_status, RepoStatus.AVAILABLE)

    def test_a_network_error_never_changes_a_known_status(self) -> None:
        gone = self.submission("https://github.com/learner/gone", repo_status=RepoStatus.NOT_FOUND)
        live = self.submission("https://github.com/learner/live", repo_status=RepoStatus.AVAILABLE)

        self.run_check(
            {"learner/gone": RepoStatus.UNKNOWN, "learner/live": RepoStatus.UNKNOWN},
            check_all=True,
            confirm_now=True,
        )

        gone.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual(gone.repo_status, RepoStatus.NOT_FOUND)
        self.assertEqual(live.repo_status, RepoStatus.AVAILABLE)
        self.assertIsNone(live.repo_status_failed_at)

    def test_a_removed_repo_that_comes_back_is_available_again(self) -> None:
        row = self.submission("https://github.com/learner/back", repo_status=RepoStatus.NOT_FOUND)

        self.run_check({"learner/back": RepoStatus.AVAILABLE}, check_all=True)

        row.refresh_from_db()
        self.assertEqual(row.repo_status, RepoStatus.AVAILABLE)

    def test_one_status_per_repository_and_one_request(self) -> None:
        first = self.submission("https://github.com/Learner/Shared")
        second = self.submission("https://github.com/learner/shared.git")
        calls: list[str] = []

        def probe(slug: str) -> Probe:
            calls.append(slug)
            return Probe(RepoStatus.AVAILABLE, "test")

        availability.check_repositories(probe_fn=probe, sleep=lambda _s: None, check_all=True)

        self.assertEqual(len(calls), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.repo_status, RepoStatus.AVAILABLE)
        self.assertEqual(second.repo_status, RepoStatus.AVAILABLE)

    def test_due_order_and_weekly_recheck(self) -> None:
        now = timezone.now()
        fresh = self.submission(
            "https://github.com/a/fresh",
            repo_status=RepoStatus.AVAILABLE,
            repo_status_checked_at=now - timedelta(days=1),
        )
        self.submission(
            "https://github.com/a/old",
            repo_status=RepoStatus.AVAILABLE,
            repo_status_checked_at=now - timedelta(days=8),
        )
        self.submission("https://github.com/a/never")
        self.submission(
            "https://github.com/a/suspect",
            repo_status=RepoStatus.AVAILABLE,
            repo_status_checked_at=now - timedelta(hours=2),
            repo_status_failed_at=now - timedelta(hours=2),
        )

        due = availability.due_groups(availability.repo_groups(), now)

        self.assertEqual([group.slug for group in due], ["a/suspect", "a/never", "a/old"])
        self.assertNotIn(fresh.github_link, [group.slug for group in due])

    def test_heartbeat_after_every_probe_including_confirmations(self) -> None:
        self.submission("https://github.com/learner/ok")
        self.submission("https://github.com/learner/gone")
        beats: list[str] = []

        self.run_check(
            {"learner/ok": RepoStatus.AVAILABLE, "learner/gone": RepoStatus.NOT_FOUND},
            check_all=True,
            confirm_now=True,
            heartbeat=lambda: beats.append("beat"),
        )

        # Two first probes plus one confirming probe of the suspect.
        self.assertEqual(len(beats), 3)

    def test_worker_job_keeps_the_jobs_worker_heartbeat_fresh(self) -> None:
        """The hourly batch outlives the 90 s heartbeat limit (2026-12-18).

        ``courses.project-repo-status`` fires at :23 and may run for
        ``BATCH_SECONDS`` inside one ``jobs_worker`` tick; without a per-probe
        touch the host monitor paged a stale heartbeat at 20:25Z and 21:25Z.
        """

        from core import worker_healthcheck
        from courses import repo_status_jobs

        self.assertGreater(
            repo_status_jobs.BATCH_SECONDS, worker_healthcheck.HEARTBEAT_MAX_AGE_SECONDS
        )
        with mock.patch.object(repo_status_jobs, "check_repositories") as check:
            repo_status_jobs.dispatch_repo_status_check(mock.Mock(), {})

        check.assert_called_once()
        self.assertIs(
            check.call_args.kwargs["heartbeat"], worker_healthcheck.touch_worker_heartbeat
        )
        self.assertEqual(check.call_args.kwargs["max_seconds"], repo_status_jobs.BATCH_SECONDS)

    def test_pauses_between_requests(self) -> None:
        for name in ("a", "b", "c"):
            self.submission(f"https://github.com/learner/{name}")
        pauses: list[float] = []

        availability.check_repositories(
            probe_fn=lambda slug: Probe(RepoStatus.AVAILABLE, "t"),
            sleep=pauses.append,
            check_all=True,
            delay=1.0,
        )

        self.assertEqual(pauses, [1.0, 1.0])

    def test_non_github_links_are_skipped(self) -> None:
        row = self.submission("https://gitlab.com/learner/project")

        report = self.run_check({}, check_all=True)

        row.refresh_from_db()
        self.assertEqual(report.checked, 0)
        self.assertIsNone(row.repo_status_checked_at)

    def test_hourly_check_cost_is_per_due_repo_not_per_submission(self) -> None:
        """One load plus one UPDATE per due repo: no per-submission statements.

        The worker runs this hourly inside ``POST /internal/jobs/run``; rows
        without a GitHub link never reach the database.
        """

        self.submission("https://github.com/org/one")
        self.submission("https://github.com/org/one")
        self.submission("https://github.com/org/two")
        self.submission("")
        results = {"org/one": RepoStatus.AVAILABLE, "org/two": RepoStatus.AVAILABLE}

        with self.assertNumQueries(3):
            report = self.run_check(results, check_all=True)

        self.assertEqual(report.checked, 2)

    def test_command_prints_counts_and_csv(self) -> None:
        self.submission("https://github.com/learner/gone")
        self.submission("https://github.com/learner/live")
        results = {"learner/gone": RepoStatus.NOT_FOUND, "learner/live": RepoStatus.AVAILABLE}
        out = StringIO()
        with (
            mock.patch.object(
                availability, "probe", lambda slug, session=None: Probe(results[slug], "t")
            ),
            mock.patch.object(
                availability, "confirm_probe", lambda slug, session=None: Probe(results[slug], "t")
            ),
            mock.patch.object(availability.time, "sleep", lambda _s: None),
        ):
            call_command("check_project_repos", "--all", "--confirm-now", "--csv", "-", stdout=out)

        text = out.getvalue()
        self.assertIn("'available': 1", text)
        self.assertIn("'not_found': 1", text)
        self.assertIn("https://github.com/learner/gone", text)
        self.assertNotIn("https://github.com/learner/live\n", text.split("submission_id")[-1])


class ProjectRepoAdminServiceTests(RepoStatusDataMixin, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.make_project()

    def test_list_counts_and_filters(self) -> None:
        gone = self.submission("https://github.com/a/gone", repo_status=RepoStatus.NOT_FOUND)
        self.submission("https://github.com/a/live", repo_status=RepoStatus.AVAILABLE)

        result = list_project_repos({}, status="not_found")

        self.assertEqual(result["counts"]["not_found"], 1)
        self.assertEqual(result["counts"]["available"], 1)
        self.assertEqual([row["id"] for row in result["submissions"]], [gone.pk])
        self.assertEqual(result["submissions"][0]["repo"], "a/gone")
        with self.assertRaises(ProjectRepoStatusError):
            list_project_repos({}, status="gone")

    def test_update_sets_every_submission_of_the_repo(self) -> None:
        first = self.submission("https://github.com/a/shared")
        second = self.submission("https://github.com/A/Shared/tree/main")
        other = self.submission("https://github.com/a/shared-other")

        result = update_project_repo({"repo_status": "private"}, submission_id=first.pk)

        self.assertEqual(result["updated_submission_ids"], sorted([first.pk, second.pk]))
        for row in (first, second, other):
            row.refresh_from_db()
        self.assertEqual(first.repo_status, RepoStatus.PRIVATE)
        self.assertEqual(second.repo_status, RepoStatus.PRIVATE)
        self.assertEqual(other.repo_status, RepoStatus.UNKNOWN)
        with self.assertRaises(ProjectRepoStatusError):
            update_project_repo({"repo_status": "gone"}, submission_id=first.pk)
        with self.assertRaises(ProjectRepoStatusError):
            update_project_repo({"repo_status": "private"}, submission_id=999999)


def _api_headers(name: str, scopes: tuple[str, ...], codenames: set[str]) -> dict[str, str]:
    from django.contrib.auth.models import Permission

    from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
    from management_auth.models import APICredential, APIPrincipal
    from management_auth.services import create_principal
    from management_auth.tokens import encode_secret, generate_token

    user = User.objects.create_user(username=name, email=f"{name}@example.com", is_staff=True)
    perms = Permission.objects.filter(content_type__app_label="courses", codename__in=codenames)
    user.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=name,
        identity_snapshot=name,
        user=user,
        created_by=user,
    )
    principal.permissions.set(perms)
    token = generate_token()
    APICredential.objects.create(
        principal=principal,
        name=f"{name}-token",
        prefix=token.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(token.secret),
        scopes=list(scopes),
        expires_at=timezone.now() + timedelta(days=1),
        created_by=user,
    )
    return {"Authorization": f"Bearer {token.raw}"}


class ProjectRepoAdminApiTests(RepoStatusDataMixin, TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.make_project()

    def test_list_and_override_through_the_admin_api(self) -> None:
        gone = self.submission("https://github.com/a/gone", repo_status=RepoStatus.NOT_FOUND)
        reader = _api_headers(
            "repo-reader", ("courses.project_repos.list",), {"view_projectsubmission"}
        )
        editor = _api_headers(
            "repo-editor",
            ("courses.project_repos.list", "courses.project_repos.update"),
            {"view_projectsubmission", "change_projectsubmission"},
        )

        listed = self.client.get("/api/v1/admin/project-repos?status=not_found", headers=reader)
        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertEqual([row["id"] for row in listed.json()["submissions"]], [gone.pk])
        self.assertEqual(listed.json()["counts"]["not_found"], 1)

        url = f"/api/v1/admin/project-repos/{gone.pk}"
        denied = self.client.patch(
            url, {"repo_status": "available"}, content_type="application/json", headers=reader
        )
        self.assertEqual(denied.status_code, 403)
        changed = self.client.patch(
            url, {"repo_status": "available"}, content_type="application/json", headers=editor
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(changed.json()["repo_status"], "available")
        bad = self.client.patch(
            url, {"repo_status": "gone"}, content_type="application/json", headers=editor
        )
        self.assertEqual(bad.status_code, 400)
