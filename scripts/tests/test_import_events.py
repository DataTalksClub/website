"""Event identity replay, content replay, and registration-aggregate coverage.

The adapters work; the per-event mapping decisions are the backlog.  These tests
lock in that a run reports the ratio rather than a bare success, and that the
reviewed content records land on the identities they describe.
"""

from __future__ import annotations

import csv
import json
from unittest.mock import patch
import pkgutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import TestCase

import scripts.prod
from content.models import EventSource
from test_support.reference_data import EVENT_CONTENT, EVENT_IDENTITY_MANIFEST
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

PROD_ROOT = Path(scripts.prod.__file__).resolve().parent


def _entry_point_names() -> list[str]:
    return sorted(
        module.name for module in pkgutil.iter_modules([str(PROD_ROOT)]) if not module.ispkg
    )


class EventImportTests(TestCase):
    """Identity and content replay against the current Event tables."""

    def setUp(self) -> None:
        from scripts.prod.import_events import import_content, import_identities

        import_identities(manifest=EVENT_IDENTITY_MANIFEST, content=EVENT_CONTENT, apply=True)
        import_content(source=EVENT_CONTENT, apply=True)

    def test_the_identity_manifest_replays_without_creating_a_row(self) -> None:
        """The test database already holds the reviewed set, so importing is a reconcile.

        ``import_identities``'s own default reads the real, external reviewed
        manifest (``~/prod/dtc-data/content-staging/``), which this checkout
        may not have; the reference-data fixture that already seeded this test
        database is a different, small synthetic set
        (``test_support/fixtures/reference/``), so this passes it explicitly to
        replay against what is actually here.
        """

        from community_base.events.models import Event
        from scripts.prod.import_events import import_identities

        before = Event.objects.count()

        report = import_identities(
            manifest=EVENT_IDENTITY_MANIFEST, content=EVENT_CONTENT, apply=True
        )

        self.assertTrue(report["replayed"])
        self.assertEqual(report["events_created"], 0)
        self.assertEqual(Event.objects.count(), before)

    def test_a_dry_run_writes_nothing(self) -> None:
        from scripts.prod.import_events import import_identities

        report = import_identities(
            manifest=EVENT_IDENTITY_MANIFEST, content=EVENT_CONTENT, apply=False
        )

        self.assertFalse(report["applied"])

    def test_the_content_records_replay_onto_the_identities_they_describe(self) -> None:
        """The test database already holds them, so importing is a reconcile."""

        from community_base.events.models import Event
        from scripts.prod.import_events import import_content

        before = (
            Event.objects.count(),
            Event.objects.exclude(description_html="").count(),
        )

        report = import_content(source=EVENT_CONTENT, apply=True)

        self.assertTrue(report["replayed"])
        self.assertEqual(report["created"], 0)
        self.assertEqual(report["updated"], 0)
        self.assertEqual(report["events"], report["unchanged"])
        self.assertEqual(
            (
                Event.objects.count(),
                Event.objects.exclude(description_html="").count(),
            ),
            before,
        )

    def test_every_identity_gets_content_and_the_reviewed_share_is_described(self) -> None:
        """Some of the synthetic set carry a reviewed description; the rest correctly carry none."""

        from community_base.events.models import Event
        from scripts.prod.import_events import import_content

        report = import_content(source=EVENT_CONTENT, apply=True)

        self.assertEqual(report["events"], Event.objects.count())
        self.assertEqual(
            report["described"],
            Event.objects.exclude(description_html="").count(),
        )
        self.assertGreater(report["described"], 0)
        self.assertLess(report["described"], report["events"])

    def test_a_content_dry_run_writes_nothing(self) -> None:
        from community_base.events.models import Event, EventHost
        from scripts.prod.import_events import import_content

        # Reduce every row to the manifest-only state the identity leg leaves:
        # scheduled but undescribed, so the content leg would create content.
        EventHost.objects.all().delete()
        Event.objects.update(description_html="", description="", materials=[])
        pending = Event.objects.count()

        report = import_content(source=EVENT_CONTENT, apply=False)

        self.assertFalse(report["applied"])
        self.assertGreater(report["created"], 0)
        self.assertEqual(Event.objects.exclude(description_html="").count(), 0)

    def test_no_production_import_reads_the_legacy_site(self) -> None:
        """The repository must function without DataTalksClub/datatalksclub.github.io."""

        from scripts.prod import import_events

        for path in sorted(PROD_ROOT.rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            for line in source.splitlines():
                stripped = line.strip()
                if "datatalksclub.github.io" not in stripped:
                    continue
                with self.subTest(module=path.name, line=stripped[:60]):
                    # Naming the retired source in prose is how the gap stays
                    # visible; reading from it is what is ruled out.
                    self.assertFalse(
                        stripped.startswith(("import ", "from ")),
                        "a production importer must not read the legacy site",
                    )
        # The content records name that repository as provenance and are read
        # from a local, reviewed file -- never a live fetch of the legacy
        # site -- which is the distinction the rule draws. That file lives
        # outside this checkout now, at ~/prod/dtc-data/content-staging/ (see
        # _docs/architecture/database-only-content.md), so the check is that
        # it resolves under the operator's local data directory, not this
        # repository.
        self.assertTrue(
            import_events.EVENT_CONTENT_PATH.is_relative_to(Path.home() / "prod" / "dtc-data"),
            "event content must be staged locally, outside the live legacy site",
        )


class OrchestratorEventLegTests(TestCase):
    """The rehearsal composes this module rather than keeping a second copy."""

    def test_the_orchestrator_has_one_registration_implementation(self) -> None:
        """It composes scripts/prod/import_events.py rather than copying it."""

        source = (PROD_ROOT.parents[1] / "scripts" / "prepare_local_data.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("from scripts.prod.import_events import", source)
        self.assertNotIn("stage_derived_source(", source)
        self.assertNotIn("activate_explicit_current_source(", source)


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_luma_pair(
    root: Path,
    stem: str,
    *,
    event_id: str,
    event_url: str,
    title: str,
    start_at: str,
    statuses: tuple[str, ...],
) -> None:
    """One synthetic Luma CSV/JSON export pair. The guest values are canaries."""

    (root / f"{stem}.json").write_text(
        json.dumps({"schema_version": 1, "event_id": event_id, "event_url": event_url}),
        encoding="utf-8",
    )
    _write_csv(
        root / f"{stem}.csv",
        ["guest_id", "email", "approval_status", "event_id", "event_name", "event_start_at"],
        [
            {
                "guest_id": f"guest-{index}",
                "email": f"canary-{index}@example.test",
                "approval_status": status,
                "event_id": event_id,
                "event_name": title,
                "event_start_at": start_at,
            }
            for index, status in enumerate(statuses)
        ],
    )


class NewEventIdentityDiscoveryTests(TestCase):
    """A genuinely new provider event gets a real identity; an already-known one does not.

    "Already known" means this database already has a `HistoricalEventMapping` row
    for the (provider, external id) pair -- whether `review_required` or `mapped` --
    which is the existing, separately tracked mapping-review backlog.  Racing ahead
    of that with a second, auto-created identity would very likely duplicate an
    event the reviewed manifest already describes under a different source key.
    """

    def setUp(self) -> None:
        scratch = Path(settings.BASE_DIR) / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temporary.name) / "luma"
        self.root.mkdir()
        # The reviewed source of every new event's type and speakers; the Luma
        # export directory itself may hold nothing but the export pairs.
        self.events_yaml = Path(self.temporary.name) / "events.yaml"
        self.events_yaml.write_text("[]\n", encoding="utf-8")
        self.yaml_entries: list[str] = []
        # Every event is created with its picture, looked up by provider event id.
        self.pictures = Path(self.temporary.name) / "event-pictures"
        self.pictures.mkdir()
        patcher = patch("scripts.prod.event_pictures.EVENT_PICTURES_ROOT", self.pictures)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write_luma_event(
        self,
        stem: str,
        *,
        event_id: str,
        event_url: str,
        title: str,
        start_at: str,
        statuses: tuple[str, ...],
        described: bool = True,
    ) -> None:
        _write_luma_pair(
            self.root,
            stem,
            event_id=event_id,
            event_url=event_url,
            title=title,
            start_at=start_at,
            statuses=statuses,
        )
        if described:
            self.yaml_entries.append(
                f"- time: 2000-01-01 00:00:00\n"
                f"  title: {json.dumps(title)}\n"
                f"  type: webinar\n"
                f"  speakers: [synthetic-speaker]\n"
                f"  description: {json.dumps(title + ' is about things.')}\n"
                f"  link: {event_url}\n"
            )
            self.events_yaml.write_text("".join(self.yaml_entries), encoding="utf-8")
            (self.pictures / f"{event_id}.png").write_bytes(TEST_EVENT_PICTURE.data)

    def test_creates_an_identity_for_a_genuinely_new_event(self) -> None:
        from community_base.events.models import Event
        from events.identity import canonical_detail_path
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "2026-09-08_a-brand-new-event_evt-brandnew",
            event_id="evt-BrandNew",
            event_url="https://luma.com/brandnew",
            title="A Brand New Event",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved", "approved", "declined"),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["provider"], "luma")
        self.assertEqual(report["candidate_total"], 1)
        self.assertEqual(report["already_tracked_total"], 0)
        self.assertEqual(report["created_total"], 1)
        created = report["created_events"][0]
        self.assertEqual(created["title"], "A Brand New Event")
        self.assertEqual(created["start_at"], "2026-09-08T10:00:00.000Z")
        self.assertEqual(created["eligible_count"], 2)
        self.assertIsInstance(created["public_id"], int)
        self.assertIn("Auto-created", created["reason"])
        self.assertEqual(Event.objects.count(), before + 1)

        source = EventSource.objects.get(source_key="evt-BrandNew")
        event = source.event
        self.assertEqual(event.source_identity.repository, "dtc-historical-source/luma")
        self.assertEqual(event.public_id, created["public_id"])
        self.assertEqual(canonical_detail_path(event.content_id), created["canonical_path"])

    def test_a_new_event_is_created_with_the_type_and_speakers_its_source_names(self) -> None:
        from events.identity import decode_event_tags
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "2026-09-09_described_evt-described",
            event_id="evt-Described",
            event_url="https://luma.com/described",
            title="A Described Event",
            start_at="2026-09-09T10:00:00.000Z",
            statuses=("approved",),
        )

        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 1)
        event = EventSource.objects.get(source_key="evt-Described").event
        self.assertEqual(decode_event_tags(event.tags)[0], "webinar")
        self.assertEqual(
            list(event.hosts.values_list("external_ref", flat=True)), ["synthetic-speaker"]
        )
        self.assertEqual(event.status, "upcoming")

    def test_a_new_event_no_source_describes_is_reported_and_not_created(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "2026-09-10_undescribed_evt-undescribed",
            event_id="evt-Undescribed",
            event_url="https://luma.com/undescribed",
            title="An Undescribed Event",
            start_at="2026-09-10T10:00:00.000Z",
            statuses=("approved",),
            described=False,
        )
        before = Event.objects.count()

        with_source = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )
        without_source = discover_new_luma_event_identities(luma_source=self.root)

        for report in (with_source, without_source):
            self.assertEqual(report["created_total"], 0)
            self.assertEqual(report["pending_total"], 1)
            self.assertEqual(
                report["pending_events"][0]["external_event_identifier"], "evt-Undescribed"
            )
        self.assertEqual(Event.objects.count(), before)

    def _canonical_event(self, *, title: str, source_key: str):
        """One event shaped like a reviewed-manifest entry: a dated legacy source key."""

        from events.identity import create_event_identity

        return create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title=title,
            source_repository="DataTalksClub/datatalksclub.github.io",
            source_revision="a" * 40,
            source_key=source_key,
        )

    def test_an_event_we_already_have_creates_nothing(self) -> None:
        """The bug: on a database built in production order nothing else caught this.

        Identities import first, discovery runs next and the aggregates are staged
        only afterwards, so the aggregate-revision guard is empty exactly when it
        is needed.  The export names the event by a Luma event id; the reviewed
        manifest describes it under a legacy ``_data/events.yaml`` source key.  The
        date and the exact title are the only thing the two share.
        """

        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        existing = self._canonical_event(
            title="An Event We Already Have",
            source_key="2026-09-08-an-event-we-already-have",
        )
        self._write_luma_event(
            "2026-09-08_an-event-we-already-have_evt-known",
            event_id="evt-Known",
            event_url="https://luma.com/known",
            title="an event   we ALREADY have",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved", "approved"),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["existing_event_total"], 1)
        matched = report["existing_events"][0]
        self.assertEqual(matched["external_event_identifier"], "evt-Known")
        self.assertEqual(matched["matched_event_public_id"], existing.public_id)
        self.assertEqual(matched["matched_date"], "2026-09-08")
        self.assertEqual(Event.objects.count(), before)
        # Recognising it must not have attached anything to the event we kept.
        existing.refresh_from_db()
        self.assertEqual(existing.source_identity.source_key, "2026-09-08-an-event-we-already-have")
        self.assertEqual(
            existing.source_identity.repository, "DataTalksClub/datatalksclub.github.io"
        )

    def test_recognising_an_event_we_already_have_replays_as_a_no_op(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._canonical_event(
            title="An Event We Already Have",
            source_key="2026-09-08-an-event-we-already-have",
        )
        self._write_luma_event(
            "2026-09-08_an-event-we-already-have_evt-known",
            event_id="evt-Known",
            event_url="https://luma.com/known",
            title="An Event We Already Have",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )

        first = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )
        before = Event.objects.count()
        second = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual((first["created_total"], second["created_total"]), (0, 0))
        self.assertEqual((first["existing_event_total"], second["existing_event_total"]), (1, 1))
        self.assertEqual(Event.objects.count(), before)

    def test_two_events_sharing_the_date_and_title_are_reported_not_resolved(self) -> None:
        """Folding two real events into one is worse than a duplicate, so neither wins."""

        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._canonical_event(
            title="An Event With A Twin", source_key="2026-09-08-an-event-with-a-twin"
        )
        self._canonical_event(
            title="An Event With A Twin", source_key="2026-09-08-an-event-with-a-twin-second"
        )
        self._write_luma_event(
            "2026-09-08_an-event-with-a-twin_evt-twin",
            event_id="evt-Twin",
            event_url="https://luma.com/twin",
            title="An Event With A Twin",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["existing_event_total"], 0)
        self.assertEqual(report["ambiguous_total"], 1)
        ambiguous = report["ambiguous_events"][0]
        self.assertEqual(ambiguous["external_event_identifier"], "evt-Twin")
        self.assertEqual(ambiguous["candidate_event_total"], 2)
        self.assertEqual(Event.objects.count(), before)

    def test_the_same_title_on_another_date_is_still_a_new_event(self) -> None:
        """A recurring series repeats its title; a different date is a different session."""

        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._canonical_event(title="Monthly Meetup", source_key="2026-09-08-monthly-meetup")
        self._write_luma_event(
            "2026-10-08_monthly-meetup_evt-october",
            event_id="evt-October",
            event_url="https://luma.com/october",
            title="Monthly Meetup",
            start_at="2026-10-08T10:00:00.000Z",
            statuses=("approved",),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 1)
        self.assertEqual(report["existing_event_total"], 0)
        created = report["created_events"][0]
        # Flagged for an operator, because a rescheduled event looks like this too.
        self.assertEqual(created["existing_event_dates_with_this_title"], ["2026-09-08"])
        self.assertEqual(Event.objects.count(), before + 1)

    def test_an_export_event_with_no_readable_date_is_reported_not_created(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "undated_event_evt-undated",
            event_id="evt-Undated",
            event_url="https://luma.com/undated",
            title="An Undated Export Event",
            start_at="whenever",
            statuses=("approved",),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["undated_total"], 1)
        self.assertEqual(report["undated_events"][0]["external_event_identifier"], "evt-Undated")
        self.assertEqual(Event.objects.count(), before)

    def test_a_second_run_creates_nothing_new(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "2026-09-08_a-replayed-event_evt-replayed",
            event_id="evt-Replayed",
            event_url="https://luma.com/replayed",
            title="A Replayed Event",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )

        first = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )
        self.assertEqual(first["created_total"], 1)
        after_first = Event.objects.count()

        second = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(second["created_total"], 0)
        self.assertEqual(second["already_tracked_total"], 1)
        self.assertEqual(Event.objects.count(), after_first)

    def test_dry_run_creates_nothing(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        self._write_luma_event(
            "2026-09-08_a-preview-event_evt-preview",
            event_id="evt-Preview",
            event_url="https://luma.com/preview",
            title="A Preview Event",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, apply=False, events_yaml=self.events_yaml
        )

        self.assertEqual(report["applied"], False)
        self.assertEqual(report["created_total"], 1)
        self.assertTrue(report["created_events"][0]["dry_run"])
        self.assertEqual(Event.objects.count(), before)

    def test_a_zero_registration_event_is_reported_not_created_or_dropped(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import discover_new_luma_event_identities

        (self.root / "2026-09-08_empty-event_evt-empty.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "event_id": "evt-Empty",
                    "event_url": "https://luma.com/empty",
                }
            ),
            encoding="utf-8",
        )
        _write_csv(
            self.root / "2026-09-08_empty-event_evt-empty.csv",
            ["guest_id", "email", "approval_status", "event_id", "event_name", "event_start_at"],
            [],
        )

        before = Event.objects.count()
        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["already_tracked_total"], 0)
        self.assertEqual(report["no_metadata_total"], 1)
        self.assertEqual(report["no_metadata_events"][0]["external_event_identifier"], "evt-Empty")
        self.assertEqual(Event.objects.count(), before)

    def test_reported_eligible_count_matches_the_raw_export_exactly(self) -> None:
        """The owner asked specifically that registration numbers match reality."""

        from scripts.prod.import_events import discover_new_luma_event_identities

        statuses = ("approved", "approved", "approved", "declined", "pending")
        self._write_luma_event(
            "2026-09-08_a-counted-event_evt-counted",
            event_id="evt-Counted",
            event_url="https://luma.com/counted",
            title="A Counted Event",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=statuses,
        )
        raw_csv_row_total = len(statuses)
        raw_approved_total = sum(1 for status in statuses if status == "approved")

        report = discover_new_luma_event_identities(
            luma_source=self.root, events_yaml=self.events_yaml
        )

        created = report["created_events"][0]
        self.assertEqual(created["eligible_count"], raw_approved_total)
        self.assertEqual(created["eligible_count"], 3)
        # The raw export's own row count, read independently of the pipeline.
        with (self.root / "2026-09-08_a-counted-event_evt-counted.csv").open(
            newline="", encoding="utf-8"
        ) as handle:
            independently_counted_rows = sum(1 for _ in csv.DictReader(handle))
        self.assertEqual(independently_counted_rows, raw_csv_row_total)
        self.assertEqual(independently_counted_rows, 5)


class DuplicateProviderIdentityReconciliationTests(TestCase):
    """Naming, and only conditionally removing, the duplicates an earlier run wrote.

    Fixing discovery stops new duplicates; it does nothing for a database that
    already holds them.  Deleting an ``Event`` that carries a public id and a
    Q&A session is destructive, so the default is a report and the removal is
    narrow: no alias, no registration, no aggregate revision, no Q&A question
    and no co-host invite, or the row stays and a human decides.
    """

    def setUp(self) -> None:
        scratch = Path(settings.BASE_DIR) / ".tmp"
        scratch.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _duplicate_pair(self):
        """One reviewed-manifest event and the duplicate an unguarded run minted."""

        from events.identity import create_event_identity
        from scripts.prod.registrant_import import create_provider_event_identity

        keep = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="An Event We Already Have",
            source_repository="DataTalksClub/datatalksclub.github.io",
            source_revision="a" * 40,
            source_key="2026-09-08-an-event-we-already-have",
        )
        duplicate = create_provider_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            provider="luma",
            external_event_identifier="evt-Known",
            title="An Event We Already Have",
        )
        _write_luma_pair(
            self.root,
            "2026-09-08_an-event-we-already-have_evt-known",
            event_id="evt-Known",
            event_url="https://luma.com/known",
            title="An Event We Already Have",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )
        return keep, duplicate

    def test_reporting_names_the_duplicate_and_changes_nothing(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import reconcile_duplicate_luma_identities

        keep, duplicate = self._duplicate_pair()
        before = Event.objects.count()

        report = reconcile_duplicate_luma_identities(luma_source=self.root)

        self.assertEqual(report["duplicate_total"], 1)
        self.assertEqual(report["removed"], False)
        self.assertEqual(report["removed_total"], 0)
        entry = report["duplicates"][0]
        self.assertEqual(entry["external_event_identifier"], "evt-Known")
        self.assertEqual(entry["duplicate_public_id"], duplicate.public_id)
        self.assertEqual(entry["keep_public_id"], keep.public_id)
        self.assertEqual(entry["dependent_rows"], {})
        self.assertTrue(entry["removable"])
        self.assertEqual(Event.objects.count(), before)

    def test_removal_deletes_the_inert_duplicate_and_keeps_the_event_we_had(self) -> None:
        from community_base.events.models import Event
        from scripts.prod.import_events import reconcile_duplicate_luma_identities

        keep, duplicate = self._duplicate_pair()

        report = reconcile_duplicate_luma_identities(luma_source=self.root, remove=True)

        self.assertEqual(report["removed_total"], 1)
        self.assertEqual(report["retained_total"], 0)
        self.assertFalse(Event.objects.filter(pk=duplicate.id).exists())
        self.assertTrue(Event.objects.filter(pk=keep.id).exists())

    def test_a_second_removal_run_finds_nothing_left_to_do(self) -> None:
        from scripts.prod.import_events import reconcile_duplicate_luma_identities

        self._duplicate_pair()
        reconcile_duplicate_luma_identities(luma_source=self.root, remove=True)

        replayed = reconcile_duplicate_luma_identities(luma_source=self.root, remove=True)

        self.assertEqual(replayed["duplicate_total"], 0)
        self.assertEqual(replayed["removed_total"], 0)

    def test_a_duplicate_carrying_dependent_rows_is_reported_and_kept(self) -> None:
        """Deleting this would destroy a real Q&A question, so a human decides."""

        from event_qna.ids import opaque_id
        from event_qna.models import EventQnaQuestion, EventQnaSession
        from community_base.events.models import Event
        from scripts.prod.import_events import reconcile_duplicate_luma_identities

        _keep, duplicate = self._duplicate_pair()
        session = EventQnaSession.objects.get(event=duplicate)
        EventQnaQuestion.objects.create(
            question_id=opaque_id(),
            session=session,
            text="Will this be recorded?",
            participant_digest="a" * 64,
        )

        report = reconcile_duplicate_luma_identities(luma_source=self.root, remove=True)

        self.assertEqual(report["duplicate_total"], 1)
        self.assertEqual(report["removable_total"], 0)
        self.assertEqual(report["retained_total"], 1)
        self.assertEqual(report["removed_total"], 0)
        self.assertEqual(report["duplicates"][0]["dependent_rows"], {"qna_question": 1})
        self.assertTrue(Event.objects.filter(pk=duplicate.id).exists())

    def test_a_provider_event_we_never_duplicated_is_not_reported(self) -> None:
        """Only an exact date-and-title twin counts; a genuinely new event is left alone."""

        from community_base.events.models import Event
        from scripts.prod.import_events import reconcile_duplicate_luma_identities
        from scripts.prod.registrant_import import create_provider_event_identity

        created = create_provider_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            provider="luma",
            external_event_identifier="evt-GenuinelyNew",
            title="A Genuinely New Event",
        )
        _write_luma_pair(
            self.root,
            "2026-09-08_a-genuinely-new-event_evt-genuinelynew",
            event_id="evt-GenuinelyNew",
            event_url="https://luma.com/genuinely-new",
            title="A Genuinely New Event",
            start_at="2026-09-08T10:00:00.000Z",
            statuses=("approved",),
        )

        report = reconcile_duplicate_luma_identities(luma_source=self.root, remove=True)

        self.assertEqual(report["duplicate_total"], 0)
        self.assertEqual(report["removed_total"], 0)
        self.assertTrue(Event.objects.filter(pk=created.id).exists())


class RetiredEventsYamlOptionsTests(TestCase):
    """The #505 events.yaml options, which wrote "Register on Luma" materials, stay
    gone. The file is read through ``--source`` (scripts/tests/test_import_events_yaml.py),
    which never writes a registration link."""

    def test_the_retired_events_yaml_options_stay_gone(self) -> None:
        from scripts.prod import import_events

        options = {
            option
            for action in import_events._parser()._actions
            for option in action.option_strings
        }
        for retired in ("--events-yaml", "--events-yaml-enrich-only", "--events-yaml-revision"):
            with self.subTest(option=retired):
                self.assertNotIn(retired, options)
        self.assertFalse(hasattr(import_events, "import_events_yaml"))
        self.assertFalse(hasattr(import_events, "_events_yaml_materials"))
