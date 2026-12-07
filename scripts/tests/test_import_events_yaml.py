"""``import_events.py --source``: the legacy site's ``_data/events.yaml``, read directly."""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from community_base.events.models import Event, EventHost
from django.test import TestCase

from content.models import EventSource
from event_registrants.models import EventOperatorConfig
from events.identity import create_event_identity
from scripts.prod import import_events
from test_support.event_pictures import TEST_EVENT_PICTURE

PICTURE_BYTES = TEST_EVENT_PICTURE.data
NEW_KEY = "2030-01-08-ship-it"
MOVED_TITLE = "Hireable With AI #9: Shipping Agents"


def _yaml(*entries: str) -> str:
    return "\n".join(entries) + "\n"


NEW_ENTRY = """- time: 2030-01-08 17:00:00
  title: "Ship It"
  speakers: [janedoe]
  type: podcast
  link: https://luma.com/abc123
  youtube: https://www.youtube.com/watch?v=new"""


class LegacyEventsYamlTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.checkout = self.root / "checkout"
        (self.checkout / "_data").mkdir(parents=True)
        self.pictures = self.root / "pictures"
        self.pictures.mkdir()
        self.descriptions = self.root / "descriptions"
        self.descriptions.mkdir()
        revision = mock.patch.object(import_events, "_checkout_revision", return_value="rev1")
        revision.start()
        self.addCleanup(revision.stop)

    def _write(self, text: str) -> None:
        (self.checkout / "_data" / "events.yaml").write_text(text, encoding="utf-8")

    def _stage(self, key: str, *, description: str = "What we will talk about.") -> None:
        (self.pictures / f"{key}.png").write_bytes(PICTURE_BYTES)
        if description:
            (self.descriptions / f"{key}.md").write_text(description, encoding="utf-8")

    def _run(self, *, apply: bool = True) -> dict:
        return import_events.import_legacy_events_yaml(
            source=self.checkout,
            apply=apply,
            pictures=self.pictures,
            descriptions=self.descriptions,
        )

    def _existing(self, title: str, starts_at: datetime, **kwargs) -> Event:
        return create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title=title,
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="Already described.",
            starts_at=starts_at,
            source_repository=import_events.LEGACY_EVENTS_YAML_REPOSITORY,
            source_revision="rev0",
            source_key=kwargs.pop("source_key", f"key-{title}"),
            **kwargs,
        )

    def test_a_new_entry_is_created_with_its_description_and_picture(self) -> None:
        self._write(_yaml(NEW_ENTRY))
        self._stage(NEW_KEY)

        report = self._run()

        self.assertEqual(report["created_total"], 1, report)
        event = Event.objects.get(title="Ship It")
        self.assertEqual(event.start_datetime, datetime(2030, 1, 8, 16, tzinfo=UTC))
        self.assertEqual(event.description, "What we will talk about.")
        self.assertIn("What we will talk about.", event.description_html)
        self.assertTrue(EventOperatorConfig.objects.get(event=event).banner_object_key)
        self.assertEqual(
            list(EventHost.objects.filter(event=event).values_list("host__slug", flat=True)),
            ["janedoe"],
        )
        source = EventSource.objects.get(event=event)
        self.assertEqual(
            (source.repository, source.revision, source.source_key, source.source_path),
            (import_events.LEGACY_EVENTS_YAML_REPOSITORY, "rev1", NEW_KEY, "_data/events.yaml"),
        )
        self.assertEqual(
            event.materials,
            [{"label": "Watch on YouTube", "url": "https://www.youtube.com/watch?v=new"}],
        )

    def test_a_new_entry_without_a_description_or_picture_is_pending(self) -> None:
        self._write(_yaml(NEW_ENTRY))
        (self.pictures / f"{NEW_KEY}.png").write_bytes(PICTURE_BYTES)

        report = self._run()

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["pending_events"][0]["missing"], ["description"])
        self.assertEqual(report["pending_events"][0]["source_key"], NEW_KEY)
        self.assertFalse(Event.objects.filter(title="Ship It").exists())

    def test_the_entry_description_wins_over_a_staged_file(self) -> None:
        self._write(_yaml(NEW_ENTRY + '\n  description: "From the file."'))
        self._stage(NEW_KEY)

        self._run()

        self.assertEqual(Event.objects.get(title="Ship It").description, "From the file.")

    def test_no_registration_link_is_ever_written(self) -> None:
        entries = [NEW_ENTRY]
        for day, link in (
            ("09", "https://lu.ma/xyz"),
            ("10", "https://www.eventbrite.com/e/123456789"),
            ("11", "https://datatalks.club/academy/sessions/?x=1#register"),
        ):
            entries.append(
                f"""- time: 2030-01-{day} 17:00:00
  title: "Talk {day}"
  speakers: [janedoe]
  type: webinar
  link: {link}"""
            )
            self._stage(f"2030-01-{day}-talk-{day}")
        self._write(_yaml(*entries))
        self._stage(NEW_KEY)

        report = self._run()

        self.assertEqual(report["created_total"], 4, report)
        for event in Event.objects.all():
            for item in event.materials:
                with self.subTest(event=event.title, url=item["url"]):
                    self.assertNotIn("luma", item["url"])
                    self.assertNotIn("eventbrite", item["url"])
                    self.assertNotIn("/academy/sessions/", item["url"])

    def test_a_moved_entry_reschedules_the_event_it_names(self) -> None:
        event = self._existing(
            MOVED_TITLE,
            datetime(2030, 1, 1, 16, tzinfo=UTC),
            ends_at=datetime(2030, 1, 1, 17, tzinfo=UTC),
        )
        self._write(
            _yaml(
                f"""- time: 2030-01-15 16:30:00
  title: "{MOVED_TITLE}"
  speakers: [janedoe]
  type: webinar"""
            )
        )

        report = self._run()

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["matched_by"], {import_events.YAML_MATCH_MOVED: 1})
        event.refresh_from_db()
        self.assertEqual(event.start_datetime, datetime(2030, 1, 15, 15, 30, tzinfo=UTC))
        self.assertEqual(event.end_datetime, datetime(2030, 1, 15, 16, 30, tzinfo=UTC))
        self.assertEqual(Event.objects.filter(title=MOVED_TITLE).count(), 1)

    def test_a_same_day_placeholder_time_never_overrides_the_scheduled_time(self) -> None:
        event = self._existing("Same Day", datetime(2030, 1, 8, 11, 30, tzinfo=UTC))
        self._write(
            _yaml(
                """- time: 2030-01-08 17:00:00
  title: "Same Day"
  speakers: [janedoe]
  type: webinar"""
            )
        )

        report = self._run()

        self.assertEqual(report["changed_total"], 0, report)
        event.refresh_from_db()
        self.assertEqual(event.start_datetime, datetime(2030, 1, 8, 11, 30, tzinfo=UTC))

    def test_a_matched_event_gains_the_recording_and_keeps_its_edits(self) -> None:
        event = self._existing(
            "Edited Elsewhere", datetime(2030, 1, 8, 16, tzinfo=UTC), source_key=NEW_KEY
        )
        self._write(
            _yaml(
                """- time: 2030-01-08 17:00:00
  title: "Ship It"
  speakers: [someoneelse]
  type: podcast
  youtube: https://www.youtube.com/watch?v=rec"""
            )
        )

        report = self._run()

        self.assertEqual(report["matched_by"], {import_events.YAML_MATCH_SOURCE_KEY: 1})
        event.refresh_from_db()
        self.assertEqual(event.title, "Edited Elsewhere")
        self.assertEqual(event.description, "Already described.")
        self.assertEqual(
            event.materials,
            [{"label": "Watch on YouTube", "url": "https://www.youtube.com/watch?v=rec"}],
        )
        self.assertEqual(
            list(EventHost.objects.filter(event=event).values_list("host__slug", flat=True)),
            ["janedoe"],
        )

    def test_unchanged_entries_replay_as_a_no_op(self) -> None:
        self._write(_yaml(NEW_ENTRY))
        self._stage(NEW_KEY)
        self._run()
        updated_at = Event.objects.get(title="Ship It").updated_at

        report = self._run()

        self.assertEqual(report["created_total"], 0)
        self.assertEqual(report["changed_total"], 0)
        self.assertEqual(report["matched_by"], {import_events.YAML_MATCH_SOURCE_KEY: 1})
        self.assertEqual(Event.objects.get(title="Ship It").updated_at, updated_at)

    def test_a_dry_run_writes_nothing(self) -> None:
        event = self._existing(MOVED_TITLE, datetime(2030, 1, 1, 16, tzinfo=UTC))
        self._write(
            _yaml(
                NEW_ENTRY,
                f"""- time: 2030-01-15 16:30:00
  title: "{MOVED_TITLE}"
  speakers: [janedoe]
  type: webinar""",
            )
        )
        self._stage(NEW_KEY)

        report = self._run(apply=False)

        self.assertEqual(report["created_total"], 1)
        self.assertEqual(report["changed_total"], 1)
        self.assertFalse(report["applied"])
        self.assertFalse(Event.objects.filter(title="Ship It").exists())
        event.refresh_from_db()
        self.assertEqual(event.start_datetime, datetime(2030, 1, 1, 16, tzinfo=UTC))

    def test_the_cli_reads_a_checkout(self) -> None:
        options = {
            option
            for action in import_events._parser()._actions
            for option in action.option_strings
        }
        self.assertTrue({"--source", "--event-descriptions", "--event-pictures"} <= options)
