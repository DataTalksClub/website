"""Project gallery facets: vocabulary, validation (proposal 6.1) and the admin API."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from typing import Any

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Project,
    ProjectRepoEnrichment,
    ProjectRepoFacet,
    ProjectSubmission,
    User,
)
from courses.services import project_facets as vocab
from courses.tests.test_project_enrichment_admin import _headers

API = "/api/v1/admin/project-enrichment/facets"
SCOPES = [
    "courses.project_facets.queue",
    "courses.project_facets.read",
    "courses.project_facets.write",
    "courses.project_facets.import",
    "courses.project_facets.clear",
    "courses.project_facets.vocabulary",
]

BRIEF = """=== learner/gdelt-flow | course=de | cohort=2025 | readme_state=full | truncated=false
FILE FACTS: docker=true compose=true iac=terraform(google) ci=false tests=true
--- README ---
A scalable batch data pipeline to process **GDELT global events data**,
topped with a real-time **Looker Studio dashboard**.
3. Terraform IaC will setup the GCP resources such as buckets.
| **Kestra**   | Workflow orchestration       |
| **BigQuery** | Data Warehouse               |
## Live Dashboard: https://lookerstudio.google.com/s/ipIOCCr7PV8
Contact me at learner@example.com or learner on GitHub.
"""


def _record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "repo": "learner/gdelt-flow",
        "schema": "project-facets-v1",
        "course": "de",
        "readme_state": "full",
        "repo_kind": "project",
        "facets": {
            "cloud": ["GCP"],
            "deployment": "live",
            "live_url": "https://lookerstudio.google.com/s/ipIOCCr7PV8",
            "domain": "media-entertainment-culture",
            "app_type": ["dashboard", "batch-pipeline"],
            "orchestrator": ["kestra"],
            "warehouse": ["bq"],
            "bi_tool": ["data studio"],
        },
        "confidence": {
            "cloud": "high",
            "deployment": "high",
            "live_url": "high",
            "domain": "high",
            "app_type": "high",
            "orchestrator": "high",
            "warehouse": "high",
            "bi_tool": "medium",
        },
        "evidence": {
            "cloud": "3. Terraform IaC will setup the GCP resources such as",
            "deployment": "## Live Dashboard: https://lookerstudio.google.com/s/ipIOCCr7PV8",
            "live_url": "## Live Dashboard: https://lookerstudio.google.com/s/ipIOCCr7PV8",
            "domain": "A scalable batch data pipeline to process **GDELT global events data**,",
            "app_type": "topped with a real-time **Looker Studio dashboard**",
            "orchestrator": "| **Kestra** | Workflow orchestration |",
            "warehouse": "| **BigQuery** | Data Warehouse |",
            "bi_tool": "Contact me at learner@example.com or learner on GitHub.",
        },
        "unknown": ["transformation", "ingestion_mode"],
        "file_facets": {"has_docker": True, "has_iac": True, "iac_tool": ["terraform"]},
        "brief": BRIEF,
    }
    record.update(overrides)
    return record


def _problems(record: dict[str, Any]) -> list[str]:
    try:
        vocab.validate_record(record)
    except vocab.FacetRecordError as error:
        return error.problems
    return []


class FacetVocabularyTests(SimpleTestCase):
    def test_scope_for_family(self) -> None:
        self.assertEqual(vocab.scope_for_family("de-zoomcamp"), "de")
        self.assertEqual(vocab.scope_for_family("mlops-zoomcamp"), "mlops")
        self.assertEqual(vocab.scope_for_family("ml-zoomcamp"), "ml")
        self.assertEqual(vocab.scope_for_family("ai-dev-tools-zoomcamp"), "adt")
        self.assertEqual(vocab.scope_for_family("stock-markets-analytics-zoomcamp"), "sma")
        self.assertEqual(vocab.scope_for_family("ai-hero-2026"), "llm")
        self.assertEqual(vocab.scope_for_family("podcast"), "")

    def test_aliases_normalise_and_unknown_tokens_are_refused(self) -> None:
        self.assertEqual(vocab.normalize_value("warehouse", "PostgreSQL"), "postgres")
        self.assertEqual(vocab.normalize_value("cloud", "S3"), "aws")
        self.assertEqual(vocab.normalize_value("cloud", "bigquery"), "gcp")
        self.assertEqual(vocab.normalize_value("serving", "lambda"), "aws-lambda")
        self.assertEqual(vocab.normalize_value("ml_framework", "sklearn"), "scikit-learn")
        # Owner decision: OpenSearch is "other", not Elasticsearch.
        self.assertEqual(vocab.normalize_value("vector_store", "OpenSearch"), "other")
        self.assertEqual(vocab.normalize_value("vector_store", "elastic"), "elasticsearch")
        self.assertEqual(vocab.normalize_value("bi_tool", "looker"), "other")
        self.assertEqual(
            vocab.normalize_value("bi_tool", "looker", "see lookerstudio.google.com/s/x"),
            "looker-studio",
        )
        self.assertEqual(vocab.normalize_value("hosting", "app.streamlit.app"), "streamlit-cloud")
        self.assertIsNone(vocab.normalize_value("warehouse", "mongodb"))

    def test_vocabulary_scope_export(self) -> None:
        keys = {item["key"] for item in vocab.vocabulary("llm")["keys"]}
        self.assertIn("vector_store", keys)
        self.assertNotIn("warehouse", keys)
        self.assertIn("cloud", keys)


class FacetValidationTests(SimpleTestCase):
    def test_valid_record_normalises_and_filters_private_evidence(self) -> None:
        result = vocab.validate_record(_record())
        facts = {(fact.key, fact.value): fact for fact in result.facts}
        self.assertIn(("cloud", "gcp"), facts)
        self.assertIn(("warehouse", "bigquery"), facts)
        self.assertIn(("bi_tool", "looker-studio"), facts)
        self.assertIn(("has_docker", "true"), facts)
        self.assertIn(("iac_tool", "terraform"), facts)
        self.assertIn(("readme_state", "full"), facts)
        # The excerpt carried an email address: kept as a fact, evidence dropped.
        self.assertEqual(facts[("bi_tool", "looker-studio")].evidence, "")

    def test_owner_handle_evidence_is_dropped(self) -> None:
        record = _record()
        record["evidence"]["domain"] = "learner on GitHub."
        result = vocab.validate_record(record)
        domain = next(fact for fact in result.facts if fact.key == "domain")
        self.assertEqual(domain.evidence, "")

    def test_validator_refusals(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = []

        def case(name: str, mutate) -> None:
            record = copy.deepcopy(_record())
            mutate(record)
            cases.append((name, record))

        case("not_in_vocabulary", lambda r: r["facets"].update(warehouse=["mongodb"]))
        case("out_of_scope", lambda r: r["facets"].update(vector_store=["qdrant"]))
        case("evidence_not_verbatim", lambda r: r["evidence"].update(cloud="Uses Google Cloud"))
        case("none_needs_full_readme", lambda r: r.update(readme_state="thin"))
        case("live_needs_live_url", lambda r: r["facets"].pop("live_url"))
        case(
            "not_a_public_https_url",
            lambda r: r["facets"].update(live_url="http://demo.example.net/app"),
        )
        case("confidence_missing", lambda r: r["confidence"].pop("domain"))
        case("evidence_missing", lambda r: r["evidence"].pop("domain"))
        case("aws_without_service_keyword", lambda r: r["facets"].update(cloud=["aws"]))
        case(
            "more_than_3",
            lambda r: r["facets"].update(app_type=["api", "cli", "notebook", "library"]),
        )
        case("schema", lambda r: r.update(schema="v0"))
        case("unknown_fields", lambda r: r.update(score=18))
        case("evidence_unverifiable", lambda r: r.pop("brief"))
        for name, record in cases:
            with self.subTest(name=name):
                if name == "none_needs_full_readme":
                    record["facets"]["cloud"] = ["none"]
                problems = _problems(record)
                self.assertTrue(problems, name)
                self.assertTrue(any(name in problem for problem in problems), (name, problems))

    def test_local_addresses_are_never_a_live_url(self) -> None:
        for url in ("http://localhost:8000", "https://127.0.0.1:5180", "https://10.1.2.3.nip.io"):
            with self.subTest(url=url):
                problems = _problems(
                    _record(
                        facets={
                            **_record()["facets"],
                            "live_url": url,
                        }
                    )
                )
                self.assertIn("live_url:local_address_use_deployment_local_only", problems)
        self.assertFalse(vocab.is_local_url("https://168.138.70.166.nip.io"))
        self.assertFalse(vocab.is_local_url("https://demo.onrender.com"))

    def test_client_checked_record_needs_no_brief_but_keeps_server_checks(self) -> None:
        record = _record(evidence_checked="client", brief_sha256="ab" * 32)
        record.pop("brief")
        result = vocab.validate_record(record)
        self.assertEqual(result.evidence_checked, "client")
        self.assertEqual(result.brief_sha256, "ab" * 32)
        missing_hash = _record(evidence_checked="client")
        missing_hash.pop("brief")
        self.assertIn("brief_sha256_missing_or_invalid", _problems(missing_hash))
        out_of_vocabulary = copy.deepcopy(record)
        out_of_vocabulary["facets"]["warehouse"] = ["mongodb"]
        self.assertTrue(any("not_in_vocabulary" in p for p in _problems(out_of_vocabulary)))
        self.assertIn("evidence_checked_invalid", _problems(_record(evidence_checked="maybe")))

    def test_file_evidence_needs_no_brief_and_file_keys_from_worker_are_ignored(self) -> None:
        record = {
            "repo": "learner/thin",
            "schema": "project-facets-v1",
            "course": "mlops",
            "readme_state": "thin",
            "repo_kind": "project",
            "facets": {"cloud": ["aws"], "has_docker": True},
            "confidence": {"cloud": "medium"},
            "evidence": {"cloud": "FILE: terraform provider aws"},
            "unknown": [],
        }
        result = vocab.validate_record(record)
        self.assertEqual(
            {(fact.key, fact.value) for fact in result.facts},
            {("readme_state", "thin"), ("repo_kind", "project"), ("cloud", "aws")},
        )
        self.assertIn("file_key_ignored:has_docker", result.warnings)


class FacetAdminApiTests(TestCase):
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls) -> None:
        family = Course.objects.create(slug="de-zoomcamp", title="DE Zoomcamp")
        cohort = Cohort.objects.create(
            course=family, slug="de-zoomcamp-2025", identifier="2025", year=2025, title="DE 2025"
        )
        due = timezone.now() + timedelta(days=7)
        project = Project.objects.create(
            course=cohort,
            slug="capstone",
            title="Capstone",
            submission_due_date=due,
            peer_review_due_date=due,
        )
        user = User.objects.create_user(username="l1", email="l1@example.com", password="x")
        ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=Enrollment.objects.create(student=user, course=cohort),
            github_link="https://github.com/learner/gdelt-flow",
            passed=True,
        )
        ProjectRepoEnrichment.objects.create(
            repo="learner/gdelt-flow", repo_lower="learner/gdelt-flow"
        )
        cls.headers = _headers(SCOPES, ["view_project", "change_project"], "facet-staff")

    def _send(self, method: str, path: str, body: dict[str, Any]):
        return getattr(self.client, method)(
            path, data=json.dumps(body), content_type="application/json", headers=self.headers
        )

    def test_put_replaces_and_replay_is_unchanged(self) -> None:
        dry = self._send("put", API, {**_record(), "dry_run": True})
        self.assertEqual(dry.status_code, 200, dry.content)
        self.assertFalse(ProjectRepoFacet.objects.exists())

        first = self._send("put", API, _record())
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["result"], "created")
        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/gdelt-flow")
        self.assertEqual(row.facets_version, "project-facets-v1")
        self.assertIsNotNone(row.facets_extracted_at)
        self.assertTrue(row.facet_rows.filter(key="cloud", value="gcp").exists())

        replay = self._send("put", API, _record())
        self.assertEqual(replay.json()["result"], "unchanged")

        fewer = _record()
        fewer["facets"].pop("bi_tool")
        changed = self._send("put", API, fewer)
        self.assertEqual(changed.json()["result"], "updated")
        self.assertFalse(row.facet_rows.filter(key="bi_tool").exists())

        shown = self.client.get(API, {"repo": "learner/gdelt-flow"}, headers=self.headers)
        self.assertEqual(shown.status_code, 200)
        self.assertEqual(shown.json()["facets"]["cloud"], ["gcp"])
        self.assertEqual(shown.json()["scopes"], ["de"])

    def test_client_checked_import_stores_the_flag(self) -> None:
        record = _record(evidence_checked="client", brief_sha256="cd" * 32)
        record.pop("brief")
        response = self._send("post", f"{API}/import", {"items": [record]})
        self.assertEqual(response.json()["created"], 1, response.content)
        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/gdelt-flow")
        self.assertEqual(row.facets_evidence_checked, "client")
        self.assertEqual(row.facets_brief_sha256, "cd" * 32)
        replay = self._send("post", f"{API}/import", {"items": [record]}).json()
        self.assertEqual(replay["unchanged"], 1)
        self.assertLess(len(json.dumps({"items": [record]}).encode()), 7000)

    def test_put_refuses_bad_record_wrong_course_and_missing_row(self) -> None:
        bad = self._send("put", API, _record(course="llm"))
        self.assertEqual(bad.status_code, 400)
        self.assertIn("course_mismatch", bad.json()["error"]["message"])
        missing = self._send("put", API, _record(repo="someone/else"))
        self.assertEqual(missing.status_code, 404)

    def test_bulk_import_reports_each_item(self) -> None:
        bad = _record()
        bad["facets"]["warehouse"] = ["mongodb"]
        response = self._send(
            "post", f"{API}/import", {"items": [_record(), _record(), bad], "dry_run": False}
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual((data["created"], data["rejected"]), (1, 2))
        self.assertEqual(data["results"][1]["problems"], ["duplicate_repo"])
        replay = self._send("post", f"{API}/import", {"items": [_record()]}).json()
        self.assertEqual(replay["unchanged"], 1)
        too_many = self._send("post", f"{API}/import", {"items": [_record()] * 101})
        self.assertEqual(too_many.status_code, 400)

    def test_vocabulary(self) -> None:
        response = self.client.get(f"{API}/vocabulary", {"course": "de"}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.content)
        keys = {item["key"] for item in response.json()["keys"]}
        self.assertIn("warehouse", keys)
        self.assertNotIn("vector_store", keys)

    def test_queue_lists_passed_pending_repos_with_scope(self) -> None:
        response = self.client.get(f"{API}/queue", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.content)
        items = response.json()["items"]
        self.assertEqual(
            [(item["repo"], item["scope"], item["cohort"]) for item in items],
            [("learner/gdelt-flow", "de", "2025")],
        )
        self._send("put", API, _record())
        after = self.client.get(f"{API}/queue", headers=self.headers).json()
        self.assertEqual(after["total"], 0)
        everything = self.client.get(f"{API}/queue", {"pending": "false"}, headers=self.headers)
        self.assertEqual(everything.json()["total"], 1)

    def test_clear_deletes_facets_and_metadata(self) -> None:
        self._send("put", API, _record())
        self.assertGreater(ProjectRepoFacet.objects.count(), 0)

        dry = self._send(
            "post",
            f"{API}/clear",
            {"repos": ["learner/gdelt-flow", "nobody/missing"], "dry_run": True},
        )
        self.assertEqual(dry.status_code, 200, dry.content)
        dry_body = dry.json()
        self.assertEqual(dry_body["cleared"], 1)
        self.assertEqual(dry_body["not_found"], 1)
        self.assertGreater(ProjectRepoFacet.objects.count(), 0)

        applied = self._send(
            "post",
            f"{API}/clear",
            {"repos": ["learner/gdelt-flow", "nobody/missing"], "dry_run": False},
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        body = applied.json()
        self.assertEqual(body["cleared"], 1)
        self.assertEqual(body["not_found"], 1)
        self.assertEqual(ProjectRepoFacet.objects.count(), 0)

        row = ProjectRepoEnrichment.objects.get(repo_lower="learner/gdelt-flow")
        self.assertEqual(row.facets_version, "")
        self.assertIsNone(row.facets_extracted_at)
        self.assertEqual(row.facets_evidence_checked, "")
        self.assertEqual(row.facets_brief_sha256, "")

        replay = self._send("post", f"{API}/clear", {"repos": ["learner/gdelt-flow"]})
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["unchanged"], 1)
