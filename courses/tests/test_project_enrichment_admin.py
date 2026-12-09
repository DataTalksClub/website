"""Project gallery descriptions and tags through the management API.

``courses.project_enrichment.*`` is the sanctioned, model-free write path for
``ProjectRepoEnrichment``: get by submission or repository, set, bulk import
with dry run, and the list of repositories still missing a description.
Rows written here are protected from the ingest importer.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Project,
    ProjectRepoEnrichment,
    ProjectSubmission,
    User,
)
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

API = "/api/v1/admin/project-enrichment"
SCOPES = [
    "courses.project_enrichment.read",
    "courses.project_enrichment.write",
    "courses.project_enrichment.import",
    "courses.project_enrichment.missing",
]
DUE = timezone.now() + timedelta(days=7)


def _headers(scopes: list[str], codenames: list[str], name: str) -> dict[str, str]:
    staff = User.objects.create_user(username=name, email=f"{name}@example.com", is_staff=True)
    perms = Permission.objects.filter(content_type__app_label="courses", codename__in=codenames)
    staff.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=name,
        identity_snapshot=name,
        user=staff,
        created_by=staff,
    )
    principal.permissions.set(perms)
    generated = generate_token()
    APICredential.objects.create(
        principal=principal,
        name=f"{name}-token",
        prefix=generated.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(generated.secret),
        scopes=scopes,
        expires_at=timezone.now() + timedelta(days=1),
        created_by=staff,
    )
    return {"Authorization": f"Bearer {generated.raw}"}


class ProjectEnrichmentAdminApiTests(TestCase):
    cohort: Cohort
    project: Project
    headers: dict[str, str]
    described: ProjectSubmission
    bare: ProjectSubmission
    blank: ProjectSubmission

    @classmethod
    def setUpTestData(cls) -> None:
        family = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=family,
            slug="llm-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="LLM Zoomcamp 2025",
            visible=True,
        )
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="capstone",
            title="Capstone",
            submission_due_date=DUE,
            peer_review_due_date=DUE,
        )
        ProjectRepoEnrichment.objects.create(
            repo="Learner/Rag-Bot",
            repo_lower="learner/rag-bot",
            card_summary="Answers questions about cooking recipes with hybrid search.",
            topics="rag,qdrant",
            confidence="high",
        )
        ProjectRepoEnrichment.objects.create(
            repo="learner/blank-row", repo_lower="learner/blank-row", confidence="low"
        )
        cls.described = cls._submission("https://github.com/learner/rag-bot/tree/main")
        cls.bare = cls._submission("https://github.com/learner/never-described.git")
        cls.blank = cls._submission("https://github.com/learner/blank-row")
        cls.headers = _headers(SCOPES, ["view_project", "change_project"], "gallery-staff")

    @classmethod
    def _submission(cls, link: str) -> ProjectSubmission:
        count = ProjectSubmission.objects.count()
        user = User.objects.create_user(
            username=f"learner-{count}", email=f"learner-{count}@example.com", password="x"
        )
        enrollment = Enrollment.objects.create(student=user, course=cls.cohort)
        return ProjectSubmission.objects.create(
            project=cls.project,
            student=user,
            enrollment=enrollment,
            github_link=link,
            passed=True,
        )

    def _post(self, path: str, body: dict[str, Any], headers: dict[str, str] | None = None):
        return self.client.post(
            path,
            data=json.dumps(body),
            content_type="application/json",
            headers=headers or self.headers,
        )

    def test_get_by_submission_and_by_repo_url(self) -> None:
        by_submission = self.client.get(
            API, {"submission": self.described.pk}, headers=self.headers
        )
        by_repo = self.client.get(
            API, {"repo": "https://github.com/LEARNER/rag-bot"}, headers=self.headers
        )
        self.assertEqual(by_submission.status_code, 200, by_submission.content)
        self.assertEqual(by_repo.status_code, 200)
        data = by_submission.json()
        self.assertEqual(data["repo"], "Learner/Rag-Bot")
        self.assertEqual(data["enrichment"]["tags"], ["rag", "qdrant"])
        self.assertEqual(by_repo.json()["enrichment"], data["enrichment"])
        self.assertEqual([item["id"] for item in data["submissions"]], [self.described.pk])

        none = self.client.get(API, {"submission": self.bare.pk}, headers=self.headers).json()
        self.assertIsNone(none["enrichment"])
        self.assertEqual(none["repo"], "learner/never-described")

    def test_set_creates_then_updates_and_records_source_and_editor(self) -> None:
        created = self._post(
            f"{API}/set",
            {
                "submission": self.bare.pk,
                "description": "Chat assistant for a course FAQ built with minsearch.",
                "tags": ["rag", "minsearch", "streamlit"],
                "source": "agent-readme",
            },
        )
        self.assertEqual(created.status_code, 200, created.content)
        self.assertEqual(created.json()["result"], "created")
        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/never-described")
        self.assertEqual(row.topics, "rag,minsearch,streamlit")
        self.assertEqual(row.source, "agent-readme")
        self.assertTrue(row.edited_by.startswith("api_principal:"))
        self.assertIsNotNone(row.edited_at)
        self.assertEqual(row.public_summary, row.card_summary)

        replay = self._post(
            f"{API}/set",
            {"repo": "learner/never-described", "tags": "rag,minsearch,streamlit"},
        )
        self.assertEqual(replay.json()["result"], "updated")  # source moves to manual
        again = self._post(
            f"{API}/set",
            {"repo": "learner/never-described", "tags": "rag,minsearch,streamlit"},
        )
        self.assertEqual(again.json()["result"], "unchanged")

    def test_manual_description_shows_despite_low_ingest_confidence(self) -> None:
        text = ("Tracks city bike trips from raw files to a dashboard of station demand " * 3)[:190]
        response = self._post(f"{API}/set", {"repo": "learner/blank-row", "description": text})
        self.assertEqual(response.status_code, 200, response.content)
        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/blank-row")
        self.assertEqual(row.source, "manual")
        self.assertEqual(row.public_summary, " ".join(text.split()))

    def test_folder_submission_has_its_own_key_and_never_the_repo_row(self) -> None:
        folder = self._submission("https://github.com/Learner/Rag-Bot/tree/main/final-project")
        shown = self.client.get(API, {"submission": folder.pk}, headers=self.headers).json()
        self.assertEqual(shown["repo"], "Learner/Rag-Bot/final-project")
        self.assertIsNone(shown["enrichment"])  # not the notes repository's row
        created = self._post(
            f"{API}/set",
            {"submission": folder.pk, "description": "Recipe assistant.", "tags": ["rag"]},
        )
        self.assertEqual(created.json()["result"], "created", created.content)
        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/rag-bot/final-project")
        self.assertEqual(row.topics, "rag")
        repo_row = ProjectRepoEnrichment.objects.get(repo_lower="learner/rag-bot")
        self.assertEqual(repo_row.topics, "rag,qdrant")
        by_key = self.client.get(
            API, {"repo": "learner/rag-bot/final-project"}, headers=self.headers
        ).json()
        self.assertEqual(by_key["enrichment"]["description"], "Recipe assistant.")
        self.assertEqual([item["id"] for item in by_key["submissions"]], [folder.pk])
        imported = self._post(
            f"{API}/import",
            {"records": [{"repo": "learner/rag-bot/final-project", "tags": ["rag", "llm"]}]},
        ).json()
        self.assertEqual(imported["updated"], 1, imported)

    def test_dry_run_writes_nothing(self) -> None:
        response = self._post(
            f"{API}/set",
            {"repo": "learner/rag-bot", "tags": ["llm"], "dry_run": True},
        )
        self.assertEqual(response.json()["result"], "updated")
        self.assertEqual(
            ProjectRepoEnrichment.objects.get(repo_lower="learner/rag-bot").topics, "rag,qdrant"
        )

    def test_set_validates_description_tags_and_source(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            ({"description": "x" * 201}, "invalid_description"),
            ({"description": "Scored 18 points in peer review."}, "invalid_description"),
            ({"tags": []}, "invalid_tags"),
            ({"tags": ["a", "b", "c", "d", "e", "f", "g"]}, "invalid_tags"),
            ({"tags": ["Machine Learning"]}, "invalid_tags"),
            ({"tags": ["rag--bot"]}, "invalid_tags"),
            ({"tags": ["rag", "rag"]}, "invalid_tags"),
            ({"tags": ["rag"], "source": "llm"}, "invalid_source"),
            ({"tags": ["rag"], "colour": "red"}, "invalid_fields"),
            ({}, "nothing_to_set"),
        ]
        for extra, code in cases:
            with self.subTest(extra=extra):
                response = self._post(f"{API}/set", {"repo": "learner/rag-bot", **extra})
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["error"]["code"], code)
        mismatch = self._post(
            f"{API}/set",
            {"submission": self.described.pk, "repo": "learner/other", "tags": ["rag"]},
        )
        self.assertEqual(mismatch.json()["error"]["code"], "target_mismatch")
        unknown = self._post(f"{API}/set", {"submission": 999999, "tags": ["rag"]})
        self.assertEqual(unknown.status_code, 404)

    def test_import_is_all_or_nothing_with_dry_run(self) -> None:
        records = [
            {"repo": "learner/rag-bot", "tags": ["rag", "qdrant", "fastapi"]},
            {"submission": self.bare.pk, "description": "Course FAQ assistant."},
        ]
        dry = self._post(f"{API}/import", {"records": records, "dry_run": True}).json()
        self.assertEqual((dry["updated"], dry["created"], dry["errors"]), (1, 1, []))
        self.assertFalse(dry["applied"])
        self.assertFalse(
            ProjectRepoEnrichment.objects.filter(repo_lower="learner/never-described").exists()
        )

        bad = self._post(f"{API}/import", {"records": [*records, {"repo": "x/y", "tags": ["A"]}]})
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(bad.json()["errors"][0]["line"], 3)
        self.assertFalse(bad.json()["applied"])
        self.assertFalse(
            ProjectRepoEnrichment.objects.filter(repo_lower="learner/never-described").exists()
        )

        applied = self._post(f"{API}/import", {"records": records}).json()
        self.assertTrue(applied["applied"])
        self.assertEqual((applied["updated"], applied["created"]), (1, 1))
        replay = self._post(f"{API}/import", {"records": records}).json()
        self.assertEqual(replay["unchanged"], 2)

    def test_missing_lists_repos_without_a_description(self) -> None:
        response = self.client.get(
            f"{API}/missing", {"course": "llm-zoomcamp", "cohort": "2025"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.content)
        items = {item["repo"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"learner/never-described", "learner/blank-row"})
        self.assertEqual(items["learner/never-described"]["missing"], "row")
        self.assertEqual(items["learner/blank-row"]["missing"], "description")
        self.assertEqual(items["learner/blank-row"]["submission"]["id"], self.blank.pk)

    def test_scopes_and_permissions_are_enforced(self) -> None:
        reader = _headers(["courses.project_enrichment.read"], ["view_project"], "reader")
        self.assertEqual(
            self.client.get(API, {"repo": "learner/rag-bot"}, headers=reader).status_code, 200
        )
        denied = self._post(f"{API}/set", {"repo": "learner/rag-bot", "tags": ["x"]}, reader)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.client.get(API, {"repo": "learner/rag-bot"}).status_code, 401)


class ProtectedRowsSurviveIngestTests(TestCase):
    """The JSONL importer never replaces a row written through the API."""

    def test_import_and_titles_pass_skip_manual_rows(self) -> None:
        from scripts.prod.import_project_repo_enrichment import run, run_titles

        ProjectRepoEnrichment.objects.create(
            repo="learner/kept",
            repo_lower="learner/kept",
            card_summary="Reviewed by a person.",
            topics="rag",
            source="manual",
        )
        tmp = Path(self._tmpdir())
        enrichment = tmp / "enrichment.jsonl"
        enrichment.write_text(
            json.dumps({"repo": "learner/kept", "card_summary": "Generated text.", "topics": "llm"})
            + "\n"
            + json.dumps({"repo": "learner/new", "card_summary": "New row.", "topics": "llm"})
            + "\n",
            encoding="utf-8",
        )
        structured = tmp / "structured.jsonl"
        structured.write_text("", encoding="utf-8")
        report = run(enrichment_source=enrichment, structured_source=structured)
        self.assertEqual(report["protected"], 1)
        kept = ProjectRepoEnrichment.objects.get(repo_lower="learner/kept")
        self.assertEqual((kept.card_summary, kept.topics), ("Reviewed by a person.", "rag"))
        self.assertTrue(ProjectRepoEnrichment.objects.filter(repo_lower="learner/new").exists())

        titles = tmp / "titles.jsonl"
        titles.write_text(
            json.dumps({"repo": "learner/kept", "title": "Generated Title Here"}) + "\n",
            encoding="utf-8",
        )
        titles_report = run_titles(title_sources=[titles])
        self.assertEqual(titles_report["rejected"], {"learner/kept": ["protected_source"]})
        self.assertEqual(ProjectRepoEnrichment.objects.get(repo_lower="learner/kept").title, "")

    def _tmpdir(self) -> str:
        import tempfile

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name
