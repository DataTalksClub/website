"""The retired Academy signup backend's confirmed requests move into the site."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from community_base.mail.models import EmailDelivery
from django.test import TestCase
from django.utils import timezone

from academy.models import AcademySignup
from academy.tests import content as fixture
from academy.tests.test_academy import _clear_academy
from scripts.prod import import_academy_signups as entry_point


def _typed(item: dict) -> dict:
    """An item as ``aws dynamodb scan`` prints it."""

    def value(raw):
        if isinstance(raw, bool):
            return {"BOOL": raw}
        if isinstance(raw, int):
            return {"N": str(raw)}
        if isinstance(raw, set):
            return {"SS": sorted(raw)}
        if isinstance(raw, list):
            return {"L": [value(entry) for entry in raw]}
        if isinstance(raw, dict):
            return {"M": {key: value(entry) for key, entry in raw.items()}}
        return {"S": raw}

    return {key: value(raw) for key, raw in item.items()}


ITEMS = [
    {
        "pk": "SIGNUP#wait@example.invalid",
        "sk": "TRACK#ai-engineering",
        "email": "Wait@Example.invalid",
        "track": "ai-engineering",
        "name": "Wait",
        "payment_plan": "Self-funded",
        "answers": {"german_level": "native"},
        "first_utm": {"utm_source": "newsletter"},
        "last_utm": {},
        "source_tag": "newsletter",
        "consent_version": "2026-11-13.v1",
        "submissions": 2,
        "created_at": "2026-11-18T10:00:00+00:00",
        "confirmed": True,
        "confirmed_at": "2026-11-18T10:05:00+00:00",
        "is_test": False,
    },
    {
        "pk": "SIGNUP#syl@example.invalid",
        "sk": "SOURCE#syllabus-agentic-engineering",
        "email": "syl@example.invalid",
        "source": "syllabus-agentic-engineering",
        "lang": "de",
        "confirmed": True,
        "confirmed_at": "2026-11-29T09:00:00+00:00",
        "is_test": False,
    },
    {
        "pk": "SIGNUP#lead@example.invalid",
        "sk": "SOURCE#layoff_proof",
        "email": "lead@example.invalid",
        "sessions": ["session-1", "session-2"],
        "qr_sessions": {"session-1", "session-9"},
        "status": "job_hunting",
        "academy_optin": "yes",
        "confirmed": True,
        "is_test": False,
    },
    {
        "pk": "SIGNUP#pending@example.invalid",
        "sk": "TRACK#agentic-engineering",
        "email": "pending@example.invalid",
        "confirmed": False,
        "is_test": False,
    },
    {
        "pk": "SIGNUP#gone@example.invalid",
        "sk": "SOURCE#layoff_proof",
        "email": "gone@example.invalid",
        "qr_sessions": {"session-2"},
        "confirmed": True,
        "unsubscribed": True,
        "is_test": False,
    },
    {
        "pk": "SIGNUP#dev+x@dtcdev.click",
        "sk": "TRACK#ai-engineering",
        "email": "dev+x@dtcdev.click",
        "confirmed": True,
        "is_test": True,
    },
    {
        "pk": "SIGNUP#old@example.invalid",
        "sk": "TRACK#data-engineering",
        "email": "old@example.invalid",
        "confirmed": True,
        "is_test": False,
    },
]


class AcademySignupsImportTests(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        fixture.publish()
        self.directory = Path(tempfile.mkdtemp())

    def _export(self, payload) -> Path:
        path = self.directory / "export.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _scan(self) -> Path:
        return self._export({"Items": [_typed(item) for item in ITEMS], "Count": len(ITEMS)})

    def test_a_dry_run_reports_and_writes_nothing(self) -> None:
        report = entry_point.run(signups=self._scan(), apply=False)
        self.assertFalse(report["applied"])
        self.assertEqual(report["created"], {"recording": 1, "syllabus": 1, "waitlist": 1})
        self.assertFalse(AcademySignup.objects.exists())

    def test_confirmed_requests_move_and_nothing_else(self) -> None:
        report = entry_point.run(signups=self._scan(), apply=True)
        self.assertEqual(report["items"], 7)
        self.assertEqual(report["skipped_unconfirmed"], 1)
        self.assertEqual(report["skipped_unsubscribed"], 1)
        self.assertEqual(report["skipped_test"], 1)
        self.assertEqual(report["skipped_unknown_program"], 1)
        self.assertEqual(report["skipped_unknown_session"], 1)
        self.assertEqual(report["session_registrations_left_to_section_24"], 1)
        # Counts only: no address, name or answer reaches the report.
        self.assertNotIn("example.invalid", json.dumps(report))

        wait = AcademySignup.objects.get(kind="waitlist")
        self.assertEqual(
            (wait.normalized_email, wait.original_email, wait.program),
            ("wait@example.invalid", "Wait@Example.invalid", "ai-engineering"),
        )
        self.assertEqual(wait.payment_plan, "Self-funded")
        self.assertEqual(wait.answers, {"german_level": "native"})
        self.assertEqual(wait.attribution["first_utm"], {"utm_source": "newsletter"})
        self.assertEqual(wait.submissions, 2)
        self.assertEqual(wait.origin, "academy-backend")
        assert wait.confirmed_at is not None
        self.assertEqual(wait.confirmed_at.isoformat(), "2026-11-18T10:05:00+00:00")
        self.assertEqual(wait.confirmation_token_digest, "")
        syllabus = AcademySignup.objects.get(kind="syllabus")
        self.assertEqual((syllabus.program, syllabus.pdf_lang), ("agentic-engineering", "de"))
        recording = AcademySignup.objects.get(kind="recording")
        self.assertEqual((recording.session, recording.status), ("session-1", "job_hunting"))
        self.assertTrue(recording.academy_optin)
        self.assertIsNotNone(recording.confirmed_at)
        self.assertFalse(EmailDelivery.objects.exists())

        again = entry_point.run(signups=self._scan(), apply=True)
        self.assertEqual(again["created"], {})
        self.assertEqual(again["already_present"], 3)

    def test_an_unconfirmed_site_request_is_confirmed_by_the_backend(self) -> None:
        AcademySignup.objects.create(
            kind="waitlist",
            program="ai-engineering",
            original_email="wait@example.invalid",
            normalized_email="wait@example.invalid",
            created_at=timezone.now(),
        )
        report = entry_point.run(signups=self._scan(), apply=True)
        self.assertEqual(report["already_present_now_confirmed"], 1)
        self.assertIsNotNone(AcademySignup.objects.get(kind="waitlist").confirmed_at)

    def test_the_earlier_flat_sessions_export_moves_nothing_here(self) -> None:
        rows = [
            {
                "email": "lead@example.invalid",
                "sessions": ["session-1"],
                "confirmed": True,
                "is_test": False,
            }
        ]
        report = entry_point.run(signups=self._export(rows), apply=True)
        self.assertEqual(report["created"], {})
        self.assertEqual(report["session_registrations_left_to_section_24"], 1)

    def test_it_is_a_one_time_dry_run_first_entry_point(self) -> None:
        self.assertEqual(entry_point.SYNC_MODEL, "one-time")
        args = entry_point._parser().parse_args(
            ["--database", ".tmp/x.sqlite3", "--signups", "x.json"]
        )
        self.assertFalse(args.apply)
