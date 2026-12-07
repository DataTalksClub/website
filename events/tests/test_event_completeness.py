"""Every event must have a type, a speaker and a description -- not a stored picture.

An event's picture is our HTML/CSS event-art (``templates/public/_event_art.html``),
drawn from its type, speakers and date, so an uploaded banner is optional and
never counted (t4310u).  The creation path refuses a missing type, speaker or
description (``test_publication``); this module covers the three-part rule
where it is held beyond it: the report
(:func:`events.publication.incomplete_events`), the ``dtc_events.W001`` database
system check, the ``/health/ready`` report, the optional banner on the model and
admin service, the rendered event-art, and -- on PostgreSQL only -- the
deferred constraint triggers of ``event_registrants`` migration 0005, enabled
by 0007, with the picture taken out by 0016.

Run the PostgreSQL half with ``DJANGO_SETTINGS_MODULE=website.settings.test_postgres``
against a PostgreSQL server (see the ``postgres-confirm-regression`` CI job).
"""

from __future__ import annotations

import base64
import importlib
import re
import unittest
from datetime import timedelta

from community_base.events.models import Event, EventHost
from django.core import mail
from django.core.checks import run_checks
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from core.models import AuditEvent
from event_registrants.models import EventBannerUploadChunk, EventOperatorConfig
from events.admin_services import (
    EventAdminError,
    stage_event_picture_chunk,
    update_event,
    upload_event_banner,
)
from events.identity import canonical_detail_path, create_event_identity
from events.publication import (
    REQUIRED_PARTS,
    completeness_gaps,
    completeness_summary,
    incomplete_events,
)
from test_support.event_pictures import TEST_EVENT_PICTURE

TRIGGERS = importlib.import_module("event_registrants.migrations.0016_event_art_satisfies_picture")


def _event(
    *,
    title: str = "Complete Event",
    description: str = "What the event is about.",
    picture: bytes | None = TEST_EVENT_PICTURE.data,
    starts_at: object = None,
) -> Event:
    """An event with a type, a speaker and a description; ``picture`` is optional.

    ``picture=None`` creates it without an uploaded banner (allowed);
    ``picture=b""`` clears a stored one afterwards.  The creation path refuses
    an event without a description, so a blank one can only be a row written
    before the rule; a queryset ``update`` reproduces it.
    """

    event = create_event_identity(
        picture=TEST_EVENT_PICTURE if picture is not None else None,
        title=title,
        event_type="webinar",
        speakers=[("janedoe", "Jane Doe")],
        description="What the event is about.",
        starts_at=starts_at,
    )
    if not description.strip():
        Event.objects.filter(pk=event.pk).update(description=description)
        event.refresh_from_db()
    if picture is not None and picture != TEST_EVENT_PICTURE.data:
        EventOperatorConfig.objects.filter(event=event).update(
            banner_object_key="",
            banner_sha256="",
            banner_size_bytes=0,
        )
    return event


class _WithoutSeedEvents(TestCase):
    """The owned test database is seeded with reference events; start from none."""

    def setUp(self) -> None:
        super().setUp()
        Event.objects.all().delete()
        # Several tests write rows the rule would refuse (that is the point of
        # them).  On PostgreSQL the completeness triggers are deferred to the
        # commit point, which Django's TestCase forces at teardown; deleting a
        # whole event is always allowed, so leave none behind.
        self.addCleanup(Event.objects.all().delete)


class CompletenessReportTests(_WithoutSeedEvents):
    def test_a_complete_event_is_not_reported(self) -> None:
        event = _event()
        self.assertEqual(completeness_gaps(event), ())
        self.assertEqual(incomplete_events(), [])

    def test_the_rule_is_type_speakers_and_description(self) -> None:
        self.assertEqual(REQUIRED_PARTS, ("type", "speakers", "description"))

    def test_a_missing_uploaded_picture_is_not_a_gap(self) -> None:
        no_picture = _event(title="No Picture", picture=None)
        empty_picture = _event(title="Empty Picture", picture=b"")
        orphan = _event(title="No Config Row")
        EventOperatorConfig.objects.filter(event=orphan).delete()
        for event in (no_picture, empty_picture, orphan):
            event.refresh_from_db()
            self.assertEqual(completeness_gaps(event), (), event.title)
        self.assertEqual(incomplete_events(), [])
        summary = completeness_summary()
        self.assertEqual(summary["incomplete"], 0)
        self.assertNotIn("picture", summary["missing"])

    def test_each_missing_part_is_reported(self) -> None:
        no_description = _event(title="No Description", description="  ", picture=None)
        untyped = _event(title="Untyped")
        Event.objects.filter(pk=untyped.pk).update(tags=[])
        speakerless = _event(title="Speakerless")
        EventHost.objects.filter(event=speakerless).delete()

        report = {row["id"]: row["missing"] for row in incomplete_events()}
        self.assertEqual(report[no_description.pk], ["description"])
        self.assertEqual(report[untyped.pk], ["type"])
        self.assertEqual(report[speakerless.pk], ["speakers"])
        speakerless.refresh_from_db()
        self.assertEqual(completeness_gaps(speakerless), ("speakers",))

    def test_drafts_are_held_to_the_rule_too(self) -> None:
        draft = _event(title="Draft Without Description", description="")
        Event.objects.filter(pk=draft.pk).update(status="draft")
        self.assertEqual(
            [(row["id"], row["status"]) for row in incomplete_events()], [(draft.pk, "draft")]
        )

    def test_the_database_check_warns_while_an_event_is_incomplete(self) -> None:
        _event()
        self.assertEqual(
            [m.id for m in run_checks(databases=["default"]) if m.id == "dtc_events.W001"], []
        )
        _event(title="No Picture", picture=None)
        self.assertEqual(
            [m.id for m in run_checks(databases=["default"]) if m.id == "dtc_events.W001"], []
        )
        incomplete = _event(title="No Description", description="")
        errors = [m for m in run_checks(databases=["default"]) if m.id == "dtc_events.W001"]
        self.assertEqual(len(errors), 1)
        self.assertIn("description: 1", errors[0].msg)
        self.assertNotIn("picture", errors[0].msg)
        self.assertIn(str(incomplete.public_id), errors[0].hint or "")

    def test_the_check_does_not_run_without_a_database(self) -> None:
        _event(title="No Description", description="")
        self.assertEqual([m for m in run_checks() if m.id == "dtc_events.W001"], [])

    def test_readiness_reports_incomplete_events_without_failing(self) -> None:
        import core.views

        core.views._event_completeness_cache = None
        self.addCleanup(setattr, core.views, "_event_completeness_cache", None)
        _event(title="No Picture", picture=None)
        _event(title="No Description", description="")
        response = self.client.get("/health/ready")
        report = response.json()["checks"]["event_completeness"]
        self.assertEqual(report["status"], "violations")
        self.assertEqual(report["incomplete"], 1)
        self.assertEqual(report["missing"], {"type": 0, "speakers": 0, "description": 1})
        self.assertNotIn("picture", response.content.decode())
        self.assertEqual(response.json()["status"], "ready")

    def test_summary_lists_public_ids_not_people(self) -> None:
        _event(title="No Description", description="")
        summary = completeness_summary()
        self.assertEqual(set(summary["events"][0]), {"public_id", "id", "missing"})


class OptionalPictureTests(_WithoutSeedEvents):
    """The uploaded banner is optional on every write path, and still supported."""

    def test_an_event_is_created_without_a_picture(self) -> None:
        event = create_event_identity(
            title="No Picture",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="About it.",
        )
        config = EventOperatorConfig.objects.get(event=event)
        self.assertEqual(config.banner_object_key, "")
        self.assertEqual(completeness_gaps(event), ())

    def test_an_event_is_created_with_its_picture(self) -> None:
        from content.media_store import media_store, read_media_object
        from events.pictures import banner_media_record

        event = _event()
        config = event.operator_config
        self.assertTrue(config.banner_object_key.startswith("images/events/banners/"))
        payload = read_media_object(
            media_store(),
            banner_media_record(
                object_key=config.banner_object_key,
                content_type=config.banner_content_type,
                sha256_hex=config.banner_sha256,
            ),
        )
        self.assertEqual(payload, TEST_EVENT_PICTURE.data)

    def test_the_operator_config_saves_and_deletes_without_a_picture(self) -> None:
        config = _event().operator_config
        config.banner_object_key = ""
        config.save()
        config.save(update_fields=["banner_object_key"])
        config.reminders_enabled = False
        config.save()
        config.delete()
        self.assertFalse(EventOperatorConfig.objects.exists())

    def test_an_existing_event_without_a_picture_saves(self) -> None:
        event = _event(picture=None)
        event.title = "Renamed"
        event.save()
        event.refresh_from_db()
        self.assertEqual(event.title, "Renamed")

    def test_an_admin_edit_needs_no_picture(self) -> None:
        event = _event(title="Edited", picture=None)
        EventOperatorConfig.objects.filter(event=event).delete()
        result = update_event(
            {"title": "Edited Again", "reminder_intervals": []}, event_id=event.content_id
        )
        self.assertEqual(result["event"]["title"], "Edited Again")
        self.assertEqual(result["event"]["banner_url"], "")
        self.assertEqual(EventOperatorConfig.objects.get(event=event).banner_object_key, "")

    def test_a_picture_can_still_be_uploaded_to_an_event_without_one(self) -> None:
        event = _event(title="Later Banner", picture=None)
        result = upload_event_banner(
            {
                "image_base64": base64.b64encode(TEST_EVENT_PICTURE.data).decode(),
                "content_type": TEST_EVENT_PICTURE.content_type,
            },
            event_id=event.content_id,
        )
        self.assertTrue(result["complete"])
        config = EventOperatorConfig.objects.get(event=event)
        self.assertTrue(config.banner_object_key.startswith("images/events/banners/"))

    def test_an_empty_upload_is_still_refused(self) -> None:
        event = _event(title="Empty Upload", picture=None)
        with self.assertRaises(EventAdminError) as caught:
            upload_event_banner(
                {"image_base64": "", "content_type": "image/png"}, event_id=event.content_id
            )
        self.assertEqual(caught.exception.code, "event_picture_required")

    def test_deleting_the_event_takes_its_picture_with_it(self) -> None:
        event = _event()
        event.delete()
        self.assertFalse(EventOperatorConfig.objects.exists())


class EventArtIsThePictureTests(_WithoutSeedEvents):
    """The event page and cards draw .event-art and never an uploaded banner <img> (AC4)."""

    BANNER_IMG = re.compile(r"<img[^>]+(?:images/events/banners/|/banner\b)[^>]*>")

    def setUp(self) -> None:
        super().setUp()
        from events.queries import _cached_published_records

        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)

    def _assert_art_without_banner(self, path: str) -> str:
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        body = response.content.decode()
        self.assertIn('class="event-art', body, path)
        self.assertEqual(self.BANNER_IMG.findall(body), [], path)
        self.assertNotIn('data-testid="event-banner"', body, path)
        return body

    def test_with_and_without_an_uploaded_banner(self) -> None:
        soon = timezone.now() + timedelta(days=7)
        bare = _event(title="Art Without Banner", picture=None, starts_at=soon)
        uploaded = _event(title="Art With Banner", starts_at=soon + timedelta(days=1))
        self.assertEqual(incomplete_events(), [])
        for event in (bare, uploaded):
            with self.subTest(event=event.title):
                body = self._assert_art_without_banner(canonical_detail_path(event.content_id))
                self.assertIn('data-testid="event-art"', body)
        listing = self._assert_art_without_banner("/events")
        self.assertIn("Art Without Banner", listing)
        self.assertIn("Art With Banner", listing)


class DescriptionRuleTests(_WithoutSeedEvents):
    """The description rule on edits through the event admin service.

    Creation already refuses a blank description (``create_event_identity``),
    and on PostgreSQL the triggers refuse an incomplete commit.  The admin
    service holds the rule itself, so an edit on SQLite (local development and
    the prep dataset) cannot leave an event without one either.
    """

    def test_the_admin_update_refuses_to_leave_an_event_without_one(self) -> None:
        event = _event(description="")
        with self.assertRaises(EventAdminError) as caught:
            update_event(
                {"zoom_join_url": "https://example.invalid/zoom"}, event_id=event.content_id
            )
        self.assertEqual(caught.exception.code, "event_description_required")
        with self.assertRaises(EventAdminError):
            update_event({"description": ""}, event_id=_event(title="Other").content_id)

    def test_the_admin_update_completes_it_in_the_same_write(self) -> None:
        event = _event(description="")
        update_event(
            {"zoom_join_url": "https://example.invalid/zoom", "description": "About it."},
            event_id=event.content_id,
        )
        event.refresh_from_db()
        self.assertEqual(event.description, "About it.")


class UnpublishIncompleteEventTests(_WithoutSeedEvents):
    """A legacy event without a description (or a picture) can still be taken down."""

    def _past_legacy_event(self) -> Event:
        event = _event(description="", picture=None)
        Event.objects.filter(pk=event.pk).update(
            start_datetime=timezone.now() - timedelta(days=5),
            end_datetime=timezone.now() - timedelta(days=5) + timedelta(hours=1),
        )
        return event

    def test_publish_false_archives_a_past_event_without_picture_or_mail(self) -> None:
        event = self._past_legacy_event()
        mail.outbox.clear()
        result = update_event({"publish": False}, event_id=event.content_id)
        self.assertEqual(result["event"]["status"], "archived")
        event.refresh_from_db()
        self.assertEqual(event.status, "archived")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(incomplete_events(), [])
        self.assertEqual(completeness_gaps(event), ())

    def test_publish_false_cannot_be_combined_with_other_edits(self) -> None:
        event = self._past_legacy_event()
        with self.assertRaises(EventAdminError) as caught:
            update_event({"publish": False, "title": "Other"}, event_id=event.content_id)
        self.assertEqual(caught.exception.code, "unpublish_exclusive")

    def test_banner_upload_names_the_missing_parts_instead_of_an_integrity_error(self) -> None:
        event = self._past_legacy_event()
        with self.assertRaises(EventAdminError) as caught:
            upload_event_banner(
                {
                    "image_base64": base64.b64encode(TEST_EVENT_PICTURE.data).decode(),
                    "content_type": TEST_EVENT_PICTURE.content_type,
                },
                event_id=event.content_id,
            )
        self.assertEqual(caught.exception.code, "event_incomplete")
        self.assertIn("description", str(caught.exception))


class LegacyDescriptionAndPictureTests(_WithoutSeedEvents):
    """A published legacy event missing its description and any uploaded picture.

    The description completes it on its own; a picture may ride along in the
    same update (or come later) and is never required.
    """

    def _picture(self) -> dict[str, str]:
        return {
            "image_base64": base64.b64encode(TEST_EVENT_PICTURE.data).decode(),
            "content_type": TEST_EVENT_PICTURE.content_type,
        }

    def _legacy_event(self) -> Event:
        event = _event(description="", picture=None)
        Event.objects.filter(pk=event.pk).update(status="published")
        event.refresh_from_db()
        return event

    def test_the_description_alone_completes_it(self) -> None:
        event = self._legacy_event()
        update_event({"description": "About it."}, event_id=event.content_id)
        event.refresh_from_db()
        self.assertEqual(completeness_gaps(event), ())
        self.assertEqual(EventOperatorConfig.objects.get(event=event).banner_object_key, "")

    def test_one_update_commits_the_description_and_the_picture(self) -> None:
        event = self._legacy_event()
        identity = (event.content_id, event.public_id, event.slug, event.start_datetime)
        sequence = event.ics_sequence
        mail.outbox.clear()
        result = update_event(
            {"description": "About it.", "picture": self._picture()},
            event_id=event.content_id,
        )
        event.refresh_from_db()
        self.assertEqual(
            (event.content_id, event.public_id, event.slug, event.start_datetime), identity
        )
        self.assertEqual(event.ics_sequence, sequence)
        self.assertEqual(event.status, "published")
        self.assertEqual(event.description, "About it.")
        from content.media_store import media_store, read_media_object
        from events.pictures import banner_media_record

        config = EventOperatorConfig.objects.get(event=event)
        self.assertTrue(
            config.banner_object_key.startswith(f"images/events/banners/{event.public_id}/")
        )
        payload = read_media_object(
            media_store(),
            banner_media_record(
                object_key=config.banner_object_key,
                content_type=config.banner_content_type,
                sha256_hex=config.banner_sha256,
            ),
        )
        self.assertEqual(payload, TEST_EVENT_PICTURE.data)
        self.assertEqual(result["event"]["banner_url"], f"/{config.banner_object_key}")
        self.assertEqual(completeness_gaps(event), ())
        self.assertEqual(mail.outbox, [])

    def test_the_picture_may_be_staged_in_chunks_first(self) -> None:
        event = self._legacy_event()
        staged = stage_event_picture_chunk(
            {
                "upload_id": "22222222-2222-4222-8222-222222222222",
                "chunk_index": 0,
                "chunk_count": 1,
                "content_type": TEST_EVENT_PICTURE.content_type,
                "chunk_base64": base64.b64encode(TEST_EVENT_PICTURE.data).decode(),
            }
        )
        upload_id = staged["picture_upload"]["upload_id"]
        update_event(
            {"description": "About it.", "picture": {"upload_id": upload_id}},
            event_id=event.content_id,
        )
        event.refresh_from_db()
        self.assertEqual(completeness_gaps(event), ())
        self.assertFalse(EventBannerUploadChunk.objects.filter(upload_id=upload_id).exists())

    def test_the_picture_alone_does_not_supply_the_description(self) -> None:
        event = self._legacy_event()
        with self.assertRaises(EventAdminError) as caught:
            update_event({"picture": self._picture()}, event_id=event.content_id)
        self.assertEqual(caught.exception.code, "event_description_required")
        # The whole edit rolled back: no banner was recorded.
        self.assertFalse(
            EventOperatorConfig.objects.filter(event=event).exclude(banner_object_key="").exists()
        )

    def test_a_sent_picture_is_validated(self) -> None:
        event = self._legacy_event()
        for picture, code in (
            ({"image_base64": base64.b64encode(b"not an image").decode()}, "event_picture_invalid"),
            ({}, "event_picture_required"),
        ):
            with self.subTest(code=code), self.assertRaises(EventAdminError) as caught:
                update_event(
                    {"description": "About it.", "picture": picture}, event_id=event.content_id
                )
            self.assertEqual(caught.exception.code, code)
        event.refresh_from_db()
        self.assertEqual(event.description, "")

    def test_the_audit_trail_records_a_picture_digest_not_bytes(self) -> None:
        event = self._legacy_event()
        update_event(
            {"description": "About it.", "picture": self._picture()}, event_id=event.content_id
        )
        audit = AuditEvent.objects.filter(action="events.admin.updated").latest("pk")
        change = audit.changes["picture_sha256_12"]
        self.assertEqual(change["before"], "")
        self.assertEqual(len(change["after"]), 12)


@unittest.skipUnless(connection.vendor == "postgresql", "constraint triggers are PostgreSQL-only")
class CompletenessTriggerTests(_WithoutSeedEvents):
    """The triggers, enabled for the test, refuse a commit that leaves an event incomplete."""

    def setUp(self) -> None:
        super().setUp()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgname, tgenabled FROM pg_trigger WHERE tgname LIKE 'dtc_event_complete%%'"
                " ORDER BY tgname"
            )
            self.migrated_state = cursor.fetchall()
            cursor.execute(TRIGGERS.ENABLE_SQL)

    def _commit_point(self) -> None:
        """Fire the deferred triggers now, as COMMIT would."""

        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")

    def _assert_refused(self, write) -> None:
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            write()
            self._commit_point()
        self.assertIn("must have a type, a speaker and a description", str(caught.exception))

    def test_enabled_without_the_picture_trigger_after_migration_0016(self) -> None:
        self.assertEqual(
            self.migrated_state,
            [
                ("dtc_event_complete", "O"),
                ("dtc_event_complete_speakers", "O"),
            ],
        )

    def test_a_complete_event_commits(self) -> None:
        with transaction.atomic():
            _event()
            self._commit_point()

    def test_an_event_without_a_stored_picture_commits(self) -> None:
        with transaction.atomic():
            event = _event(picture=None)
            self._commit_point()
        with transaction.atomic():
            EventOperatorConfig.objects.filter(event=event).delete()
            self._commit_point()

    def test_an_event_without_a_description_cannot_be_committed(self) -> None:
        self._assert_refused(lambda: _event(description=""))

    def test_an_event_without_a_speaker_cannot_be_committed(self) -> None:
        def write() -> None:
            event = _event()
            EventHost.objects.filter(event=event).delete()

        self._assert_refused(write)

    def test_an_event_without_a_type_cannot_be_committed(self) -> None:
        def write() -> None:
            event = _event()
            Event.objects.filter(pk=event.pk).update(tags=["dtc-season:1"])

        self._assert_refused(write)

    def test_removing_the_last_speaker_later_is_refused_but_the_picture_is_not(self) -> None:
        with transaction.atomic():
            event = _event()
            self._commit_point()
        self._assert_refused(lambda: EventHost.objects.filter(event=event).delete())
        self._assert_refused(lambda: Event.objects.filter(pk=event.pk).update(description=" "))
        with transaction.atomic():
            EventOperatorConfig.objects.filter(event=event).update(banner_object_key="")
            Event.objects.filter(pk=event.pk).update(title="Touched")
            self._commit_point()
        with transaction.atomic():
            EventOperatorConfig.objects.filter(event=event).delete()
            self._commit_point()

    def test_deleting_a_whole_event_is_allowed(self) -> None:
        with transaction.atomic():
            event = _event()
            self._commit_point()
        with transaction.atomic():
            event.delete()
            self._commit_point()

    def test_the_sql_rule_matches_the_python_rule(self) -> None:
        # Incomplete rows must survive to the comparison, and TestCase teardown
        # sets constraints IMMEDIATE, so the triggers stay off for this one.
        with connection.cursor() as cursor:
            cursor.execute(TRIGGERS.DISABLE_SQL)
        events = [
            _event(title="Complete"),
            _event(title="No Picture", picture=None),
            _event(title="Cleared Picture", picture=b""),
            _event(title="No Description", description=""),
        ]
        untyped = _event(title="Untyped")
        Event.objects.filter(pk=untyped.pk).update(tags=[])
        speakerless = _event(title="Speakerless")
        EventHost.objects.filter(event=speakerless).delete()
        for event in [*events, untyped, speakerless]:
            event.refresh_from_db()
            with connection.cursor() as cursor:
                cursor.execute("SELECT dtc_event_completeness_gaps(%s)", [event.pk])
                (sql_gaps,) = cursor.fetchone()
            self.assertEqual(tuple(sql_gaps), completeness_gaps(event), event.title)
