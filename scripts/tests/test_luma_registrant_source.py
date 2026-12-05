"""Tests for the Luma attendee-level registrant reader.

Every address here is synthetic (``example.invalid``) -- no real registrant
export is read or copied in this suite.  The consolidation and write behaviour
these rows feed is tested in ``events/tests/test_registrant_import.py``; what is
tested here is the file half: pairing, safety refusals, and column handling.
"""

from __future__ import annotations

import csv
import json
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from community_base.events.models import Event
from django.conf import settings
from django.test import SimpleTestCase, TestCase

from accounts.models import User
from content.models import EventSource
from event_registrants.models import EventRegistrantIdentity, EventRegistration
from events.identity import create_event_identity
from scripts.prod.registrant_import import (
    RegistrantImportError,
    create_provider_event_identity,
    import_registrants,
)
from scripts.prod.registration_sources.luma_registrants import (
    PROVIDER,
    CanonicalLumaIdentity,
    NativeLumaIdentity,
    discover_luma_registrant_files,
    load_resolved_luma_identities,
    luma_registrant_sources,
    read_luma_event_metadata,
    read_luma_registrant_rows,
)
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

STARTS_AT = datetime(2026, 8, 10, 15, 0, tzinfo=UTC)

_COLUMNS = (
    "guest_id",
    "user_id",
    "email",
    "first_name",
    "last_name",
    "name",
    "phone_number",
    "company",
    "job_title",
    "approval_status",
    "registered_at",
    "utm_source",
    "event_id",
    "event_name",
    "event_start_at",
)


def scratch_root() -> tempfile.TemporaryDirectory[str]:
    scratch = Path(settings.BASE_DIR) / ".tmp"
    scratch.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(dir=scratch)


class LumaRegistrantExportMixin:
    root: Path

    def _write_event(
        self,
        *,
        stem: str,
        event_id: str,
        rows: list[dict[str, str]],
    ) -> None:
        (self.root / f"{stem}.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "event_id": event_id,
                    "event_url": f"https://luma.test/{stem}",
                }
            ),
            encoding="utf-8",
        )
        with (self.root / f"{stem}.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=_COLUMNS)
            writer.writeheader()
            for row in rows:
                full = dict.fromkeys(_COLUMNS, "")
                full.update(row)
                full["event_id"] = event_id
                writer.writerow(full)

    def _row(
        self,
        *,
        guest_id: str,
        email: str,
        status: str = "approved",
        registered_at: str = "2026-01-01T00:00:00.000Z",
    ) -> dict[str, str]:
        return {
            "guest_id": guest_id,
            "email": email,
            "approval_status": status,
            "registered_at": registered_at,
        }


class LumaRegistrantReaderTestCase(LumaRegistrantExportMixin, SimpleTestCase):
    """Reading an export needs no database -- these never write a row."""

    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)


class DiscoveryTests(LumaRegistrantReaderTestCase):
    def test_pairs_csv_and_json_by_stem_sorted(self) -> None:
        self._write_event(stem="b-event", event_id="evt-b", rows=[])
        self._write_event(stem="a-event", event_id="evt-a", rows=[])

        discovered = discover_luma_registrant_files(self.root)

        self.assertEqual(
            [item.external_event_identifier for item in discovered], ["evt-a", "evt-b"]
        )

    def test_mismatched_pair_refuses(self) -> None:
        self._write_event(stem="solo", event_id="evt-solo", rows=[])
        (self.root / "orphan.csv").write_text("event_id\n", encoding="utf-8")

        with self.assertRaises(RegistrantImportError):
            discover_luma_registrant_files(self.root)

    def test_a_missing_directory_refuses(self) -> None:
        with self.assertRaises(RegistrantImportError):
            discover_luma_registrant_files(self.root / "absent")

    def test_a_hidden_entry_is_ignored_not_paired(self) -> None:
        self._write_event(stem="visible", event_id="evt-visible", rows=[])
        (self.root / ".hidden.csv").write_text("event_id\n", encoding="utf-8")

        discovered = discover_luma_registrant_files(self.root)

        self.assertEqual([item.external_event_identifier for item in discovered], ["evt-visible"])

    def test_an_unsupported_checkpoint_schema_refuses(self) -> None:
        self._write_event(stem="one", event_id="evt-one", rows=[])
        (self.root / "one.json").write_text(json.dumps({"schema_version": 2}), encoding="utf-8")

        with self.assertRaises(RegistrantImportError):
            discover_luma_registrant_files(self.root)


class RowReadingTests(LumaRegistrantReaderTestCase):
    def test_reads_normalized_email_status_and_registered_at(self) -> None:
        self._write_event(
            stem="one",
            event_id="evt-one",
            rows=[self._row(guest_id="g1", email="  Person@Example.INVALID  ")],
        )
        rows = read_luma_registrant_rows(self.root / "one.csv", external_event_identifier="evt-one")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].normalized_email, "person@example.invalid")
        self.assertEqual(rows[0].status, "approved")
        self.assertEqual(rows[0].external_registrant_identifier, "g1")

    def test_duplicate_guest_id_keeps_first_row_only(self) -> None:
        self._write_event(
            stem="dupe",
            event_id="evt-dupe",
            rows=[
                self._row(guest_id="g1", email="first@example.invalid"),
                self._row(guest_id="g1", email="second@example.invalid"),
            ],
        )
        rows = read_luma_registrant_rows(
            self.root / "dupe.csv", external_event_identifier="evt-dupe"
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].normalized_email, "first@example.invalid")

    def test_missing_guest_id_refuses(self) -> None:
        self._write_event(
            stem="bad", event_id="evt-bad", rows=[self._row(guest_id="", email="a@example.invalid")]
        )
        with self.assertRaises(RegistrantImportError):
            read_luma_registrant_rows(self.root / "bad.csv", external_event_identifier="evt-bad")

    def test_blank_email_is_read_as_no_normalized_email_not_an_error(self) -> None:
        self._write_event(
            stem="blank", event_id="evt-blank", rows=[self._row(guest_id="g1", email="")]
        )
        rows = read_luma_registrant_rows(
            self.root / "blank.csv", external_event_identifier="evt-blank"
        )
        self.assertIsNone(rows[0].normalized_email)

    def test_a_row_belonging_to_another_event_refuses(self) -> None:
        self._write_event(
            stem="one",
            event_id="evt-one",
            rows=[self._row(guest_id="g1", email="a@example.invalid")],
        )
        with self.assertRaises(RegistrantImportError):
            read_luma_registrant_rows(self.root / "one.csv", external_event_identifier="evt-other")

    def test_a_missing_required_column_refuses(self) -> None:
        (self.root / "thin.csv").write_text("event_id,guest_id\nevt-thin,g1\n", encoding="utf-8")

        with self.assertRaises(RegistrantImportError):
            read_luma_registrant_rows(self.root / "thin.csv", external_event_identifier="evt-thin")

    def test_a_symlinked_csv_refuses(self) -> None:
        self._write_event(
            stem="real",
            event_id="evt-real",
            rows=[self._row(guest_id="g1", email="a@example.invalid")],
        )
        link = self.root / "link.csv"
        link.symlink_to(self.root / "real.csv")

        with self.assertRaises(RegistrantImportError):
            read_luma_registrant_rows(link, external_event_identifier="evt-real")

    def test_a_missing_csv_refuses(self) -> None:
        with self.assertRaises(RegistrantImportError):
            read_luma_registrant_rows(
                self.root / "absent.csv", external_event_identifier="evt-absent"
            )


class LumaRegistrantSourceTests(LumaRegistrantExportMixin, TestCase):
    """The reader and the domain writer, wired the way the entry point wires them."""

    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_discovery_reads_no_registrant_row_until_the_import_asks(self) -> None:
        self._write_event(
            stem="e1",
            event_id="evt-1",
            rows=[self._row(guest_id="g1", email="lazy@example.invalid")],
        )

        pending = luma_registrant_sources(self.root)
        # Discovery has read the JSON checkpoint and nothing else, so removing
        # the registrant CSV afterwards cannot affect what it found.
        (self.root / "e1.csv").unlink()

        self.assertEqual([item.external_event_identifier for item in pending], ["evt-1"])
        self.assertEqual(EventRegistration.objects.count(), 0)

    def test_an_export_is_imported_and_consolidated_end_to_end(self) -> None:
        account = User.objects.create(username="existing-learner", email="learner@example.invalid")
        create_provider_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            provider=PROVIDER,
            external_event_identifier="evt-1",
            title="Event One",
        )
        self._write_event(
            stem="e1",
            event_id="evt-1",
            rows=[
                self._row(guest_id="g1", email="learner@example.invalid"),
                self._row(guest_id="g2", email="stranger@example.invalid"),
            ],
        )

        report = import_registrants(provider=PROVIDER, pending=luma_registrant_sources(self.root))

        self.assertEqual(report.provider, PROVIDER)
        self.assertEqual(report.events_completed, 1)
        self.assertEqual(report.rows_written, 2)
        self.assertEqual(report.matched_account_total, 1)
        self.assertEqual(report.new_identity_total, 1)
        self.assertEqual(EventRegistrantIdentity.objects.filter(account=account).count(), 1)

    def test_a_completed_event_replays_without_its_file(self) -> None:
        """The resume guarantee, observed from outside: no file, no reopen."""

        create_provider_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            provider=PROVIDER,
            external_event_identifier="evt-1",
            title="Event One",
        )
        self._write_event(
            stem="e1",
            event_id="evt-1",
            rows=[self._row(guest_id="g1", email="once@example.invalid")],
        )

        import_registrants(provider=PROVIDER, pending=luma_registrant_sources(self.root))
        pending = luma_registrant_sources(self.root)
        (self.root / "e1.csv").unlink()

        second = import_registrants(provider=PROVIDER, pending=pending)

        self.assertEqual(second.events_already_completed, 1)
        self.assertEqual(second.rows_written, 0)
        self.assertEqual(EventRegistration.objects.count(), 1)


def _canonical_event(*, source_key: str) -> Event:
    event = Event(
        content_id=uuid.uuid4(),
        public_id=9_001,
        title="Synthetic canonical event",
        slug="synthetic-canonical-event",
        status="upcoming",
        start_datetime=STARTS_AT,
        source_repo="DataTalksClub/datatalksclub.github.io",
        source_commit="a" * 40,
    )
    event.save()
    EventSource.objects.create(
        event=event,
        repository="DataTalksClub/datatalksclub.github.io",
        revision="a" * 40,
        source_key=source_key,
    )
    return event


def _write_luma_identities(root: Path, *, entries: list[dict[str, str]]) -> Path:
    # A sibling directory, not `root` itself -- `root` is also a Luma export
    # directory in these tests, and dropping a bare `.json` file into it would
    # be picked up as an orphaned, unpaired checkpoint by
    # `discover_luma_registrant_files`.
    identities_dir = root.parent / f"{root.name}-identities"
    identities_dir.mkdir(exist_ok=True)
    path = identities_dir / "luma-event-identities.json"
    path.write_text(json.dumps({"events": entries}), encoding="utf-8")
    return path


class LoadResolvedLumaIdentitiesTests(SimpleTestCase):
    def test_only_resolved_entries_are_kept(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(settings.BASE_DIR) / ".tmp") as root:
            directory = Path(root)
            path = _write_luma_identities(
                directory,
                entries=[
                    {
                        "luma_event_id": "evt-1",
                        "status": "resolved",
                        "canonical_repository": "DataTalksClub/datatalksclub.github.io",
                        "canonical_revision": "a" * 40,
                        "canonical_source_key": "2020-11-10-example",
                    },
                    {
                        "luma_event_id": "evt-2",
                        "status": "ambiguous",
                        "canonical_repository": "",
                        "canonical_revision": "",
                        "canonical_source_key": "",
                    },
                ],
            )
            resolved = load_resolved_luma_identities(path)
        self.assertEqual(set(resolved), {"evt-1"})
        self.assertEqual(
            resolved["evt-1"],
            CanonicalLumaIdentity(
                repository="DataTalksClub/datatalksclub.github.io",
                revision="a" * 40,
                source_key="2020-11-10-example",
            ),
        )

    def test_malformed_payload_is_refused(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(settings.BASE_DIR) / ".tmp") as root:
            path = Path(root) / "identities.json"
            path.write_text("not json", encoding="utf-8")
            with self.assertRaises(RegistrantImportError):
                load_resolved_luma_identities(path)


class NativeLumaIdentityLoadTests(SimpleTestCase):
    """A resolved entry may name a site-native event by its UUID instead of a source triple."""

    def _load(
        self, entries: list[dict[str, str]]
    ) -> dict[str, CanonicalLumaIdentity | NativeLumaIdentity]:
        with tempfile.TemporaryDirectory(dir=Path(settings.BASE_DIR) / ".tmp") as root:
            return load_resolved_luma_identities(
                _write_luma_identities(Path(root), entries=entries)
            )

    def test_a_canonical_event_id_entry_resolves_to_a_native_identity(self) -> None:
        event_id = uuid.uuid4()
        resolved = self._load(
            [{"luma_event_id": "evt-n", "status": "resolved", "canonical_event_id": str(event_id)}]
        )
        self.assertEqual(resolved, {"evt-n": NativeLumaIdentity(event_id=event_id)})

    def test_an_entry_naming_both_a_uuid_and_a_source_triple_is_refused(self) -> None:
        with self.assertRaises(RegistrantImportError):
            self._load(
                [
                    {
                        "luma_event_id": "evt-n",
                        "status": "resolved",
                        "canonical_event_id": str(uuid.uuid4()),
                        "canonical_repository": "DataTalksClub/datatalksclub.github.io",
                        "canonical_revision": "a" * 40,
                        "canonical_source_key": "2020-11-10-example",
                    }
                ]
            )

    def test_a_malformed_uuid_is_refused(self) -> None:
        with self.assertRaises(RegistrantImportError):
            self._load(
                [{"luma_event_id": "evt-n", "status": "resolved", "canonical_event_id": "471"}]
            )

    def test_an_unresolved_entry_with_a_uuid_is_ignored(self) -> None:
        resolved = self._load(
            [{"luma_event_id": "evt-n", "status": "unresolved", "canonical_event_id": "x"}]
        )
        self.assertEqual(resolved, {})


def _native_event(*, title: str = "Synthetic native event, Wednesday 9 December") -> Event:
    """An event created on the site itself: no ``EventSource`` row, no provider identity."""

    event = Event(
        content_id=uuid.uuid4(),
        public_id=9_002,
        title=title,
        slug="synthetic-native-event",
        status="upcoming",
        start_datetime=STARTS_AT,
    )
    event.save()
    return event


class LumaIdentityResolutionIntegrationTests(LumaRegistrantExportMixin, TestCase):
    """``--luma-identities`` attaches rows to an existing canonical Event."""

    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_resolved_id_attaches_rows_to_the_existing_canonical_event(self) -> None:
        event = _canonical_event(source_key="2020-11-10-example")
        self._write_event(
            stem="e1",
            event_id="evt-1",
            rows=[self._row(guest_id="g1", email="one@example.invalid")],
        )
        identities_path = _write_luma_identities(
            self.root,
            entries=[
                {
                    "luma_event_id": "evt-1",
                    "status": "resolved",
                    "canonical_repository": event.source_identity.repository,
                    "canonical_revision": event.source_identity.revision,
                    "canonical_source_key": event.source_identity.source_key,
                }
            ],
        )

        report = import_registrants(
            provider=PROVIDER,
            pending=luma_registrant_sources(self.root, identities_path=identities_path),
        )

        self.assertEqual(report.events_completed, 1)
        self.assertEqual(report.events_awaiting_identity, 0)
        self.assertEqual(
            EventRegistration.objects.filter(event=event, provider=PROVIDER).count(), 1
        )
        # No provider-minted identity was created for this export id -- the
        # resolved mapping's canonical Event is the only Event this event id
        # ever attaches to.
        self.assertEqual(EventSource.objects.filter(source_key="evt-1").count(), 0)

    def test_an_id_absent_from_the_mapping_still_falls_back_to_a_provider_minted_identity(
        self,
    ) -> None:
        """Unlike Eventbrite, an unmapped Luma id is not left awaiting identity.

        Luma events have always minted their own provider identity by default
        (`scripts/prod/import_events.py`'s discovery step); the mapping only
        redirects ids it actually resolved, an id it did not is unaffected --
        never left worse off than before the mapping existed.
        """

        create_provider_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            provider=PROVIDER,
            external_event_identifier="evt-2",
            title="Event Two",
        )
        self._write_event(
            stem="e2",
            event_id="evt-2",
            rows=[self._row(guest_id="g1", email="two@example.invalid")],
        )
        identities_path = _write_luma_identities(self.root, entries=[])

        report = import_registrants(
            provider=PROVIDER,
            pending=luma_registrant_sources(self.root, identities_path=identities_path),
        )

        self.assertEqual(report.events_completed, 1)
        self.assertEqual(report.events_awaiting_identity, 0)
        self.assertEqual(
            EventRegistration.objects.filter(provider=PROVIDER).values("event").distinct().count(),
            1,
        )


class NativeLumaIdentityIntegrationTests(LumaRegistrantExportMixin, TestCase):
    """Rows for a Luma event attach to the native site event its reviewed UUID names."""

    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _identities(self, event_id: str) -> Path:
        return _write_luma_identities(
            self.root,
            entries=[
                {
                    "luma_event_id": "evt-native",
                    "status": "resolved",
                    "canonical_event_id": event_id,
                }
            ],
        )

    def test_rows_attach_to_the_native_event_named_by_uuid(self) -> None:
        event = _native_event()
        events_before = Event.objects.count()
        self._write_event(
            stem="native",
            event_id="evt-native",
            rows=[
                self._row(guest_id="g1", email="one@example.invalid"),
                self._row(guest_id="g2", email="two@example.invalid"),
            ],
        )

        report = import_registrants(
            provider=PROVIDER,
            pending=luma_registrant_sources(
                self.root, identities_path=self._identities(str(event.content_id))
            ),
        )

        self.assertEqual(report.events_completed, 1)
        self.assertEqual(report.events_awaiting_identity, 0)
        self.assertEqual(
            EventRegistration.objects.filter(event=event, provider=PROVIDER).count(), 2
        )
        # No second event and no provider identity were minted for the Luma id.
        self.assertEqual(Event.objects.count(), events_before)
        self.assertEqual(EventSource.objects.filter(source_key="evt-native").count(), 0)

    def test_an_unknown_uuid_leaves_the_event_awaiting_and_attaches_nothing(self) -> None:
        bystander = _native_event()
        events_before = Event.objects.count()
        self._write_event(
            stem="native",
            event_id="evt-native",
            rows=[self._row(guest_id="g1", email="one@example.invalid")],
        )

        report = import_registrants(
            provider=PROVIDER,
            pending=luma_registrant_sources(
                self.root, identities_path=self._identities(str(uuid.uuid4()))
            ),
        )

        self.assertEqual(report.events_completed, 0)
        self.assertEqual(report.awaiting_identity_events, ("evt-native",))
        self.assertEqual(EventRegistration.objects.count(), 0)
        self.assertFalse(EventRegistration.objects.filter(event=bystander).exists())
        self.assertEqual(Event.objects.count(), events_before)


class LumaTitleAndStartFallbackTests(LumaRegistrantExportMixin, TestCase):
    """The reader supplies the event's own title and start for the fallback."""

    def setUp(self) -> None:
        temporary = scratch_root()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _event_row(self, guest_id: str, email: str) -> dict[str, str]:
        return {
            **self._row(guest_id=guest_id, email=email),
            "event_name": "The Synthetic Luma Fallback Event",
            "event_start_at": "2023-10-17T10:30:00.000Z",
        }

    def test_metadata_is_the_first_rows_event_columns_only(self) -> None:
        self._write_event(
            stem="e1",
            event_id="evt-1",
            rows=[self._event_row("g1", "first@example.invalid")],
        )

        title, start = read_luma_event_metadata(
            self.root / "e1.csv", external_event_identifier="evt-1"
        )

        self.assertEqual(title, "The Synthetic Luma Fallback Event")
        self.assertEqual(start, "2023-10-17T10:30:00.000Z")

    def test_an_event_with_no_rows_has_no_metadata(self) -> None:
        self._write_event(stem="e1", event_id="evt-1", rows=[])

        self.assertEqual(
            read_luma_event_metadata(self.root / "e1.csv", external_event_identifier="evt-1"),
            ("", ""),
        )

    def test_an_unminted_event_attaches_to_the_manifest_event_it_is(self) -> None:
        # The legacy site's nominal 17:00 Berlin; Luma held it at 12:30 that day.
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Synthetic Luma Fallback Event",
            starts_at=datetime(2023, 10, 17, 15, 0, tzinfo=UTC),
            source_repository="DataTalksClub/datatalksclub.github.io",
            source_revision="a" * 40,
            source_key="2023-10-17-synthetic-luma-fallback-event",
        )
        self._write_event(
            stem="e1",
            event_id="evt-unminted",
            rows=[self._event_row("g1", "fallback@example.invalid")],
        )

        report = import_registrants(
            provider=PROVIDER, pending=luma_registrant_sources(self.root)
        ).as_dict()

        self.assertEqual(report["events_awaiting_identity"], 0)
        self.assertEqual(report["fallback_matched_total"], 1)
        self.assertEqual(
            report["fallback_matched_events"][0]["matched_event_public_id"], event.public_id
        )
        self.assertEqual(
            EventRegistration.objects.filter(event=event, provider=PROVIDER).count(), 1
        )
        # The report names the event, never an attendee value.
        self.assertNotIn("example.invalid", json.dumps(report))
