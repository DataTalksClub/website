"""``--additive``: add only the people an event lacks, never delete or rewrite a row.

Every address is synthetic (``example.invalid``); no real export is read.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest import mock

from community_base.events.models import Event
from django.test import TestCase

from accounts.models import User
from event_registrants.models import EventRegistrantImportProgress, EventRegistration
from scripts.prod import import_event_registrants
from scripts.prod.registrant_import import (
    append_missing_registrants,
    import_registrants,
    resolve_registrant_identity,
)
from scripts.prod.registration_sources.luma_registrants import PROVIDER, luma_registrant_sources
from scripts.tests.test_luma_registrant_source import (
    LumaRegistrantExportMixin,
    _write_luma_identities,
    scratch_root,
)

STARTS_AT = datetime(2026, 11, 10, 16, 0, tzinfo=UTC)
HELD_AT = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


class AdditiveImportTests(LumaRegistrantExportMixin, TestCase):
    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.event = Event(
            content_id=uuid.uuid4(),
            public_id=9_465,
            title="Synthetic pre-course Q&A",
            slug="synthetic-pre-course-qa",
            status="upcoming",
            start_datetime=STARTS_AT,
        )
        self.event.save()
        # What an earlier, pre-attribution import left: two people still in the
        # export and one the provider no longer lists, all unattributed.
        for email, status in (
            ("kept@example.invalid", "approved"),
            ("also-kept@example.invalid", "declined"),
            ("gone-from-export@example.invalid", "approved"),
        ):
            identity, _ = resolve_registrant_identity(email)
            EventRegistration.objects.create(
                event=self.event,
                identity=identity,
                provider=PROVIDER,
                source_event_identifier="",
                status=status,
                registered_at=HELD_AT,
            )
        self.before = {
            row.pk: (row.identity_id, row.status, row.source_event_identifier, row.registered_at)
            for row in EventRegistration.objects.filter(event=self.event)
        }
        self._write_event(
            stem="newer",
            event_id="evt-newer",
            rows=[
                self._row(guest_id="g1", email="kept@example.invalid"),
                # A changed status on a held person is not this mode's to rewrite.
                self._row(guest_id="g2", email="also-kept@example.invalid", status="approved"),
                self._row(guest_id="g3", email="new-one@example.invalid"),
                self._row(guest_id="g4", email="new-two@example.invalid", status="declined"),
                self._row(guest_id="g5", email=""),
            ],
        )
        self.identities = _write_luma_identities(
            self.root,
            entries=[
                {
                    "luma_event_id": "evt-newer",
                    "status": "resolved",
                    "canonical_event_id": str(self.event.content_id),
                }
            ],
        )

    def _pending(self):
        return luma_registrant_sources(self.root, identities_path=self.identities)

    def _assert_held_rows_untouched(self) -> None:
        for pk, facts in self.before.items():
            row = EventRegistration.objects.get(pk=pk)
            self.assertEqual(
                (row.identity_id, row.status, row.source_event_identifier, row.registered_at),
                facts,
            )

    def test_dry_run_reports_only_the_missing_people_and_writes_nothing(self) -> None:
        report = append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=False)

        self.assertEqual(
            {
                k: report.as_dict()[k]
                for k in (
                    "events_appended",
                    "rows_total",
                    "rows_skipped",
                    "rows_already_present",
                    "rows_written",
                    "registrations_removed",
                )
            },
            {
                "events_appended": 1,
                "rows_total": 5,
                "rows_skipped": 1,
                "rows_already_present": 2,
                "rows_written": 2,
                "registrations_removed": 0,
            },
        )
        self.assertEqual(EventRegistration.objects.filter(event=self.event).count(), 3)
        self.assertFalse(EventRegistrantImportProgress.objects.exists())

    def test_apply_adds_the_missing_people_and_keeps_every_held_row(self) -> None:
        report = append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=True)

        self.assertEqual(report.rows_written, 2)
        self.assertEqual(report.rows_already_present, 2)
        self._assert_held_rows_untouched()
        added = EventRegistration.objects.filter(event=self.event).exclude(pk__in=self.before)
        self.assertEqual(
            sorted(
                (r.identity.normalized_email, r.status, r.source_event_identifier) for r in added
            ),
            [
                ("new-one@example.invalid", "approved", "evt-newer"),
                ("new-two@example.invalid", "declined", "evt-newer"),
            ],
        )
        progress = EventRegistrantImportProgress.objects.get(external_event_identifier="evt-newer")
        self.assertTrue(progress.completed)
        self.assertEqual(progress.event_id, self.event.pk)

    def test_a_second_additive_run_and_a_plain_resume_add_nothing(self) -> None:
        append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=True)

        again = append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=True)
        resumed = import_registrants(provider=PROVIDER, pending=self._pending())

        self.assertEqual(again.rows_written, 0)
        self.assertEqual(again.rows_already_present, 4)
        self.assertEqual(resumed.events_already_completed, 1)
        self.assertEqual(resumed.rows_written, 0)
        self.assertEqual(EventRegistration.objects.filter(event=self.event).count(), 5)
        self._assert_held_rows_untouched()

    def test_a_person_held_through_their_account_is_present(self) -> None:
        User.objects.create(username="held-account", email="account-held@example.invalid")
        identity, kind = resolve_registrant_identity("account-held@example.invalid")
        self.assertEqual(kind, "matched_account")
        EventRegistration.objects.create(
            event=self.event,
            identity=identity,
            provider=PROVIDER,
            source_event_identifier="",
            status="approved",
            registered_at=HELD_AT,
        )
        self._write_event(
            stem="newer",
            event_id="evt-newer",
            rows=[self._row(guest_id="g1", email="account-held@example.invalid")],
        )

        report = append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=True)

        self.assertEqual((report.rows_written, report.rows_already_present), (0, 1))
        self.assertEqual(
            EventRegistration.objects.filter(event=self.event, identity=identity).count(), 1
        )

    def test_an_unresolved_event_is_reported_and_untouched(self) -> None:
        self._write_event(
            stem="stray",
            event_id="evt-stray",
            rows=[self._row(guest_id="g1", email="stray@example.invalid")],
        )

        report = append_missing_registrants(provider=PROVIDER, pending=self._pending(), apply=True)

        self.assertEqual(report.awaiting_identity_events, ("evt-stray",))
        self.assertFalse(
            EventRegistration.objects.filter(source_event_identifier="evt-stray").exists()
        )


class AdditiveCliTests(TestCase):
    def test_additive_with_refresh_is_refused(self) -> None:
        with (
            mock.patch("sys.stderr", new_callable=StringIO) as stderr,
            self.assertRaises(SystemExit) as exit_,
        ):
            import_event_registrants.main(
                ["--database", "unused.sqlite3", "--additive", "--refresh", "--dry-run"]
            )
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("--additive", stderr.getvalue())
        self.assertNotIn("@", json.dumps(stderr.getvalue()))
