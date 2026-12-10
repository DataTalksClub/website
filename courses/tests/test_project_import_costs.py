"""Project enrichment, facet and title imports: fixed statements, one bump (intake 5dc7f3e2).

Measured on 10 Dec 2026: the facet import ran 10 statements per call and
committed each item on its own (one cache bump per changed item), the
enrichment import 25 (up to 50), and ``/api/project-gallery/titles/`` 41
statements and 38 cache calls for a 35-row call.  Each now reads its rows in
one statement per table and writes them with one bulk statement per kind,
with the same created / updated / unchanged results as the per-item path.
"""

from __future__ import annotations

import copy
import gzip
import json
import logging
from datetime import timedelta
from typing import Any

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from api.tests.staff_credentials import issue_staff_bearer
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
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
from courses.services import project_facets_admin
from courses.services.project_enrichment_admin import (
    import_project_enrichment,
    set_project_enrichment,
)
from courses.services.project_facets_admin import import_project_facets
from courses.services.project_gallery_links import upsert_project_titles
from courses.tests.test_project_enrichment_admin import _headers
from courses.tests.test_project_facets import _record
from test_support.cache_calls import count_cache_calls

FACETS_API = "/api/v1/admin/project-enrichment/facets"
ENRICHMENT_API = "/api/v1/admin/project-enrichment"
REPOS = 50


def _statements(captured: CaptureQueriesContext) -> list[str]:
    """The statements production counts (``db_n``, ``core.request_phases``).

    The test settings back the page cache with a table (production: Redis),
    and ``TestCase`` runs each test in a transaction, which turns every
    ``atomic()`` into a ``SAVEPOINT``/``RELEASE`` pair; in production the
    outermost ``atomic()`` sends no statement through the cursor.
    """

    return [
        query["sql"]
        for query in captured
        if PAGE_CACHE_TABLE not in query["sql"]
        and not query["sql"].startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
    ]


def _facet_item(index: int, **overrides: Any) -> dict[str, Any]:
    item = _record(
        repo=f"learner{index}/gdelt-flow", evidence_checked="client", brief_sha256="ab" * 32
    )
    item.pop("brief")
    item.update(overrides)
    return item


class _Repositories(TestCase):
    """``REPOS`` submitted repositories in one DE cohort, each with an enrichment row."""

    submission_ids: list[int]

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
        cls.submission_ids = []
        for index in range(REPOS + 5):
            user = User.objects.create_user(
                username=f"cost-{index}", email=f"cost-{index}@example.com", password="x"
            )
            submission = ProjectSubmission.objects.create(
                project=project,
                student=user,
                enrollment=Enrollment.objects.create(student=user, course=cohort),
                github_link=f"https://github.com/learner{index}/gdelt-flow",
                passed=True,
            )
            cls.submission_ids.append(submission.pk)
            if index < REPOS:
                ProjectRepoEnrichment.objects.create(
                    repo=f"learner{index}/gdelt-flow", repo_lower=f"learner{index}/gdelt-flow"
                )

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()


class FacetImportCostTests(_Repositories):
    def _import(self, items: list[dict[str, Any]], **payload: Any) -> tuple[dict, list[str]]:
        with (
            CaptureQueriesContext(connection) as captured,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = import_project_facets({"items": items, **payload})
        return result, _statements(captured)

    def test_statements_do_not_grow_with_the_items(self) -> None:
        one, one_sql = self._import([_facet_item(0)])
        many, many_sql = self._import([_facet_item(index) for index in range(1, REPOS)])
        self.assertEqual((one["created"], many["created"]), (1, REPOS - 1))
        self.assertEqual(len(one_sql), len(many_sql), many_sql)
        self.assertLessEqual(len(many_sql), 8, many_sql)
        # A replay reads and writes nothing more.
        replay, replay_sql = self._import([_facet_item(index) for index in range(REPOS)])
        self.assertEqual(replay["unchanged"], REPOS)
        self.assertLessEqual(len(replay_sql), 2, replay_sql)
        facts = next(
            row["facts"] for row in many["results"] if row["repo"] == "learner7/gdelt-flow"
        )
        self.assertEqual(
            ProjectRepoFacet.objects.filter(enrichment__repo="learner7/gdelt-flow").count(), facts
        )

    def test_results_match_the_per_item_path(self) -> None:
        self._import([_facet_item(1), _facet_item(2)])
        changed = _facet_item(2)
        changed["facets"] = {**changed["facets"], "orchestrator": ["airflow"]}
        changed["evidence"] = {**changed["evidence"], "orchestrator": "Airflow DAG"}
        wrong_course = _facet_item(4, course="llm")
        bad_value = _facet_item(5)
        bad_value["facets"] = {**bad_value["facets"], "warehouse": ["mongodb"]}
        items: list[Any] = [
            _facet_item(1),  # unchanged
            changed,  # updated
            _facet_item(3),  # created
            _facet_item(3),  # duplicate
            wrong_course,
            bad_value,
            _facet_item(REPOS + 1),  # no enrichment row
            {"repo": ""},
            "not an object",
        ]
        expected = []
        seen: set[str] = set()
        for index, item in enumerate(copy.deepcopy(items), start=1):
            repo = str(item.get("repo") or "").lower() if isinstance(item, dict) else ""
            if repo and repo in seen:
                expected.append(
                    {"line": index, "result": "rejected", "problems": ["duplicate_repo"]}
                )
                continue
            if repo:
                seen.add(repo)
            if not isinstance(item, dict):
                expected.append(
                    {"line": index, "result": "rejected", "problems": ["record_not_object"]}
                )
                continue
            one = project_facets_admin._one(item, apply=False)
            expected.append({"line": index, "result": one["result"], "problems": one["problems"]})

        result, _ = self._import(items)

        self.assertEqual(
            [
                {"line": row["line"], "result": row["result"], "problems": row["problems"]}
                for row in result["results"]
            ],
            expected,
        )
        self.assertEqual(
            (result["created"], result["updated"], result["unchanged"], result["rejected"]),
            (1, 1, 1, 6),
        )
        stored = ProjectRepoEnrichment.objects.get(repo_lower="learner2/gdelt-flow")
        self.assertTrue(stored.facet_rows.filter(key="orchestrator", value="airflow").exists())
        self.assertEqual(stored.facets_version, "project-facets-v1")

    def test_a_dry_run_writes_nothing(self) -> None:
        result, statements = self._import([_facet_item(0)], dry_run=True)
        self.assertEqual(result["created"], 1)
        self.assertFalse(ProjectRepoFacet.objects.exists())
        self.assertFalse(
            [sql for sql in statements if not sql.lstrip().upper().startswith("SELECT")]
        )

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_one_call_bumps_the_gallery_family_once_and_never_the_courses_family(self) -> None:
        with self.assertLogs("core.page_cache", logging.INFO) as logs:
            self._import([_facet_item(index) for index in range(10)])
        bumps = [
            r.getMessage()
            for r in logs.records
            if "anonymous_page_cache_invalidated" in r.getMessage()
        ]
        self.assertEqual(len(bumps), 1, bumps)
        self.assertIn("family=project-gallery", bumps[0])


class FacetImportApiTests(_Repositories):
    def test_the_endpoint_reads_a_gzip_body_of_100_items_in_a_fixed_number_of_statements(
        self,
    ) -> None:
        headers = _headers(["courses.project_facets.import"], ["change_project"], "facet-cost")
        items = [_facet_item(index) for index in range(REPOS)]

        def post(body: dict[str, Any]) -> Any:
            return self.client.post(
                f"{FACETS_API}/import",
                data=gzip.compress(json.dumps(body).encode()),
                content_type="application/json",
                headers={**headers, "Content-Encoding": "gzip"},
            )

        post({"items": items[:1]})  # warm the credential and per-process caches
        with CaptureQueriesContext(connection) as one:
            first = post({"items": items[1:2]})
        with CaptureQueriesContext(connection) as many:
            rest = post({"items": items[2:]})
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(rest.json()["created"], REPOS - 2, rest.content)
        self.assertEqual(len(_statements(one)), len(_statements(many)), _statements(many))
        # The whole call, credential check included (10 on 10 Dec 2026).
        self.assertLessEqual(len(_statements(many)), 8, _statements(many))

    def test_plain_bodies_still_work_and_unknown_encodings_are_refused(self) -> None:
        headers = _headers(["courses.project_facets.import"], ["change_project"], "facet-plain")
        body = json.dumps({"items": [_facet_item(0)], "dry_run": True})
        plain = self.client.post(
            f"{FACETS_API}/import", data=body, content_type="application/json", headers=headers
        )
        self.assertEqual(plain.status_code, 200, plain.content)
        refused = self.client.post(
            f"{FACETS_API}/import",
            data=body,
            content_type="application/json",
            headers={**headers, "Content-Encoding": "br"},
        )
        self.assertEqual(refused.status_code, 415)
        broken = self.client.post(
            f"{FACETS_API}/import",
            data=b"\x1f\x8b not gzip",
            content_type="application/json",
            headers={**headers, "Content-Encoding": "gzip"},
        )
        self.assertEqual(broken.status_code, 400)

    def test_a_gzip_body_that_inflates_past_the_limit_is_refused(self) -> None:
        from management_api.errors import APIError
        from management_api.json_input import _gunzip

        bomb = gzip.compress(b"{" + b" " * 2_000_000 + b"}")
        with self.assertRaises(APIError) as refused:
            _gunzip(bomb, 1_048_576)
        self.assertEqual(refused.exception.status, 413)


class EnrichmentImportCostTests(_Repositories):
    def _import(self, records: list[dict[str, Any]], **payload: Any) -> tuple[dict, list[str]]:
        with (
            CaptureQueriesContext(connection) as captured,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = import_project_enrichment({"records": records, **payload})
        return result, _statements(captured)

    def _record(self, index: int, **values: Any) -> dict[str, Any]:
        record = {
            "submission": self.submission_ids[index],
            "description": f"Batch pipeline number {index} loading GDELT events into BigQuery.",
            "tags": ["batch", "bigquery"],
            "source": "agent-readme",
        }
        record.update(values)
        return record

    def test_statements_do_not_grow_with_the_records(self) -> None:
        # Rows exist for the first REPOS repositories; the extra ones are created.
        one, one_sql = self._import([self._record(0)])
        many, many_sql = self._import(
            [self._record(index) for index in range(1, REPOS)]
            + [self._record(REPOS + 1), self._record(REPOS + 2)]
        )
        self.assertEqual((one["updated"], one["created"]), (1, 0))
        self.assertEqual((many["updated"], many["created"]), (REPOS - 1, 2))
        mixed, mixed_sql = self._import([self._record(REPOS + 3), self._record(0, tags=["llm"])])
        self.assertEqual((mixed["created"], mixed["updated"]), (1, 1))
        self.assertEqual(len(many_sql), len(mixed_sql), many_sql)
        self.assertLessEqual(len(many_sql), 6, many_sql)
        self.assertLessEqual(len(one_sql), len(many_sql))

    def test_results_and_rows_match_the_per_item_path(self) -> None:
        records = [
            self._record(0),
            self._record(1, description=None),
            self._record(REPOS + 1),
            {"repo": "learner2/gdelt-flow", "tags": ["batch"]},
        ]
        records[1].pop("description")
        self._import([self._record(1)])
        expected = []
        for record in records:
            expected.append(set_project_enrichment({**record, "dry_run": True})["result"])

        result, _ = self._import(records)

        self.assertEqual([row["result"] for row in result["results"]], expected)
        self.assertEqual(
            [row["result"] for row in self._import(records)[0]["results"]],
            ["unchanged"] * len(records),
        )
        created = ProjectRepoEnrichment.objects.get(repo_lower=f"learner{REPOS + 1}/gdelt-flow")
        self.assertEqual(created.topics, "batch,bigquery")
        self.assertEqual(created.source, "agent-readme")
        self.assertIsNotNone(created.edited_at)
        updated = ProjectRepoEnrichment.objects.get(repo_lower="learner2/gdelt-flow")
        self.assertEqual(updated.topics, "batch")
        self.assertEqual(updated.edited_by, "unknown")

    def test_one_bad_record_still_writes_nothing(self) -> None:
        result, statements = self._import([self._record(0), self._record(1, tags=["Not Kebab"])])
        self.assertFalse(result["applied"])
        self.assertFalse(
            [sql for sql in statements if not sql.lstrip().upper().startswith("SELECT")]
        )

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_one_call_bumps_the_gallery_family_once(self) -> None:
        with self.assertLogs("core.page_cache", logging.INFO) as logs:
            self._import([self._record(index) for index in range(10)])
        bumps = [
            r.getMessage()
            for r in logs.records
            if "anonymous_page_cache_invalidated" in r.getMessage()
        ]
        self.assertEqual(len(bumps), 1, bumps)
        self.assertIn("family=project-gallery", bumps[0])


class TitlesApiCostTests(_Repositories):
    def _rows(self) -> list[dict[str, Any]]:
        # 35 rows as on 10 Dec: most name an existing repository, some a new folder.
        rows = [
            {"repo": f"learner{index}/gdelt-flow", "title": f"Events Pipeline {index}"}
            for index in range(30)
        ]
        rows += [
            {"repo": f"learner{index}/gdelt-flow/flights", "title": "Flight Delay Dashboard"}
            for index in range(5)
        ]
        return rows

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_35_row_call_runs_at_most_8_statements_and_6_cache_calls(self) -> None:
        staff = User.objects.create_user(
            username="titles-staff", email="titles@example.com", password="x", is_staff=True
        )
        auth = issue_staff_bearer(staff)

        def post(rows: list[dict[str, Any]]) -> Any:
            return self.client.post(
                "/api/project-gallery/titles/",
                data=json.dumps({"rows": rows}),
                content_type="application/json",
                HTTP_AUTHORIZATION=auth,
            )

        post([{"repo": "learner40/gdelt-flow", "title": "Warm Up"}])
        with (
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = post(self._rows())
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["counts"], {"created": 5, "updated": 30, "unchanged": 0})
        self.assertLessEqual(len(_statements(captured)), 8, _statements(captured))
        self.assertLessEqual(cache_calls.total, 6, cache_calls)

    def test_the_stored_rows_match_the_per_row_path(self) -> None:
        ProjectRepoEnrichment.objects.filter(repo_lower="learner3/gdelt-flow").update(
            availability="gone", is_unavailable=True
        )
        rows = self._rows() + [
            {
                "repo": "learner3/gdelt-flow/notes",
                "title": "Flight Delay Dashboard",
                "is_coursework": True,
            }
        ]
        report = upsert_project_titles(rows)
        self.assertEqual(report["counts"], {"created": 6, "updated": 30, "unchanged": 0})
        folder = ProjectRepoEnrichment.objects.get(repo_lower="learner3/gdelt-flow/notes")
        self.assertEqual((folder.availability, folder.is_unavailable), ("gone", True))
        self.assertTrue(folder.is_coursework)
        named = ProjectRepoEnrichment.objects.get(repo_lower="learner4/gdelt-flow")
        self.assertEqual((named.title, named.title_source), ("Events Pipeline 4", "readme"))
        self.assertIsNotNone(named.updated_at)
        replay = upsert_project_titles(rows)
        self.assertEqual(replay["counts"], {"created": 0, "updated": 0, "unchanged": 36})
        dry = upsert_project_titles(
            [{"repo": "learner9/gdelt-flow", "title": "Other Name"}], dry_run=True
        )
        self.assertEqual(dry["counts"]["updated"], 1)
        self.assertEqual(
            ProjectRepoEnrichment.objects.get(repo_lower="learner9/gdelt-flow").title,
            "Events Pipeline 9",
        )

    def test_the_showcase_preview_is_replaced_once(self) -> None:
        from courses.views.course_page_context import _GALLERY_PREVIEW_CACHE

        with (
            count_cache_calls(("default",)) as calls,
            self.captureOnCommitCallbacks(execute=True),
        ):
            upsert_project_titles(self._rows())
        replaced = [
            key
            for call, key in zip(calls.calls, calls.keys, strict=True)
            if call == "default.set" and key == _GALLERY_PREVIEW_CACHE._generation_key()
        ]
        self.assertEqual(len(replaced), 1, calls)
