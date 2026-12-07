"""Every event must have a type, a speaker, a description and a picture.

The creation path refuses a missing type, speaker, description or picture
(``test_publication``); this module covers the model-level picture rule and the
full four-part rule where it is held beyond them: the
report (:func:`events.publication.incomplete_events`), the ``dtc_events.W001``
database system check, the ``/health/ready`` report, and -- on PostgreSQL only
-- the deferred constraint triggers of ``event_registrants`` migration 0005,
enabled by 0007.

Run the PostgreSQL half with ``DJANGO_SETTINGS_MODULE=website.settings.test_postgres``
against a PostgreSQL server (see the ``postgres-confirm-regression`` CI job).
"""

from __future__ import annotations

import base64
import importlib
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
from events.identity import EventIdentityError, create_event_identity
from events.pictures import EventPictureRequired
from events.publication import completeness_gaps, completeness_summary, incomplete_events
from test_support.event_pictures import TEST_EVENT_PICTURE

TRIGGERS = importlib.import_module("event_registrants.migrations.0005_event_completeness_triggers")


def _event(
    *,
    title: str = "Complete Event",
    description: str = "What the event is about.",
    picture: bytes | None = TEST_EVENT_PICTURE.data,
) -> Event:
    """A complete event, then degraded by queryset writes into a pre-rule row.

    The creation path refuses an event without a description or a picture, so
    an incomplete row can only be one written before the rule; queryset
    ``update``/``delete`` bypass the model-level guards to reproduce it.
    """

    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        title=title,
        event_type="webinar",
        speakers=[("janedoe", "Jane Doe")],
        description="What the event is about.",
    )
    if not description.strip():
        Event.objects.filter(pk=event.pk).update(description=description)
        event.refresh_from_db()
    if picture is None:
        EventOperatorConfig.objects.filter(event=event).delete()
    elif picture != TEST_EVENT_PICTURE.data:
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

    def test_each_missing_part_is_reported(self) -> None:
        no_picture = _event(title="No Picture", picture=None)
        no_description = _event(title="No Description", description="  ")
        empty_picture = _event(title="Empty Picture", picture=b"")
        untyped = _event(title="Untyped")
        Event.objects.filter(pk=untyped.pk).update(tags=[])
        speakerless = _event(title="Speakerless")
        EventHost.objects.filter(event=speakerless).delete()

        report = {row["id"]: row["missing"] for row in incomplete_events()}
        self.assertEqual(report[no_picture.pk], ["picture"])
        self.assertEqual(report[no_description.pk], ["description"])
        self.assertEqual(report[empty_picture.pk], ["picture"])
        self.assertEqual(report[untyped.pk], ["type"])
        self.assertEqual(report[speakerless.pk], ["speakers"])
        speakerless.refresh_from_db()
        self.assertEqual(completeness_gaps(speakerless), ("speakers",))

    def test_drafts_are_held_to_the_rule_too(self) -> None:
        draft = _event(title="Draft Without Picture", picture=None)
        Event.objects.filter(pk=draft.pk).update(status="draft")
        self.assertEqual(
            [(row["id"], row["status"]) for row in incomplete_events()], [(draft.pk, "draft")]
        )

    def test_the_database_check_warns_while_an_event_is_incomplete(self) -> None:
        _event()
        self.assertEqual(
            [m.id for m in run_checks(databases=["default"]) if m.id == "dtc_events.W001"], []
        )
        incomplete = _event(title="No Picture", picture=None)
        errors = [m for m in run_checks(databases=["default"]) if m.id == "dtc_events.W001"]
        self.assertEqual(len(errors), 1)
        self.assertIn("picture: 1", errors[0].msg)
        self.assertIn(str(incomplete.public_id), errors[0].hint or "")

    def test_the_check_does_not_run_without_a_database(self) -> None:
        _event(title="No Picture", picture=None)
        self.assertEqual([m for m in run_checks() if m.id == "dtc_events.W001"], [])

    def test_readiness_reports_incomplete_events_without_failing(self) -> None:
        import core.views

        core.views._event_completeness_cache = None
        self.addCleanup(setattr, core.views, "_event_completeness_cache", None)
        _event(title="No Picture", picture=None)
        response = self.client.get("/health/ready")
        report = response.json()["checks"]["event_completeness"]
        self.assertEqual(report["status"], "violations")
        self.assertEqual(report["missing"]["picture"], 1)
        self.assertEqual(response.json()["status"], "ready")

    def test_summary_lists_public_ids_not_people(self) -> None:
        _event(title="No Picture", picture=None)
        summary = completeness_summary()
        self.assertEqual(set(summary["events"][0]), {"public_id", "id", "missing"})


class PictureRuleTests(_WithoutSeedEvents):
    """The model-level picture rule, which holds on SQLite as well."""

    def test_an_event_cannot_be_created_without_a_picture(self) -> None:
        with self.assertRaises(EventIdentityError) as caught:
            create_event_identity(
                title="No Picture",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description="About it.",
            )
        self.assertEqual(str(caught.exception), "event_picture_required")
        self.assertFalse(Event.objects.exists())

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

    def test_the_picture_cannot_be_cleared_or_deleted(self) -> None:
        config = _event().operator_config
        config.banner_object_key = ""
        with self.assertRaises(EventPictureRequired):
            config.save()
        config.banner_object_key = ""
        with self.assertRaises(EventPictureRequired):
            config.save(update_fields=["banner_object_key"])
        with self.assertRaises(EventPictureRequired):
            config.delete()

    def test_an_existing_event_without_a_picture_cannot_be_saved(self) -> None:
        event = _event(picture=None)
        event.title = "Renamed"
        with self.assertRaises(EventPictureRequired):
            event.save()

    def test_deleting_the_event_takes_its_picture_with_it(self) -> None:
        event = _event()
        event.delete()
        self.assertFalse(EventOperatorConfig.objects.exists())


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
    """A legacy event without description or picture can still be taken down."""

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
    """A published legacy event missing both its description and its picture.

    Neither can be saved alone (an edit needs the picture, the picture needs
    the description), so one update carries both and commits them together.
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

    def test_the_picture_alone_is_still_refused_and_nothing_is_written(self) -> None:
        event = self._legacy_event()
        with self.assertRaises(EventAdminError) as caught:
            update_event({"picture": self._picture()}, event_id=event.content_id)
        self.assertEqual(caught.exception.code, "event_description_required")
        self.assertFalse(EventOperatorConfig.objects.filter(event=event).exists())

    def test_the_picture_is_validated_and_cannot_be_cleared(self) -> None:
        event = self._legacy_event()
        for picture, code in (
            ({"image_base64": base64.b64encode(b"not an image").decode()}, "event_picture_invalid"),
            (None, "event_picture_required"),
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
        self.assertIn(
            "must have a type, a speaker, a description and a picture", str(caught.exception)
        )

    def test_enabled_by_migration_0007(self) -> None:
        self.assertEqual(
            self.migrated_state,
            [
                ("dtc_event_complete", "O"),
                ("dtc_event_complete_picture", "O"),
                ("dtc_event_complete_speakers", "O"),
            ],
        )

    def test_a_complete_event_commits(self) -> None:
        with transaction.atomic():
            _event()
            self._commit_point()

    def test_an_event_without_a_picture_cannot_be_committed(self) -> None:
        self._assert_refused(lambda: _event(picture=None))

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

    def test_removing_the_last_speaker_or_the_picture_later_is_refused(self) -> None:
        with transaction.atomic():
            event = _event()
            self._commit_point()
        self._assert_refused(lambda: EventHost.objects.filter(event=event).delete())
        self._assert_refused(lambda: EventOperatorConfig.objects.filter(event=event).delete())
        self._assert_refused(
            lambda: EventOperatorConfig.objects.filter(event=event).update(banner_object_key="")
        )
        self._assert_refused(lambda: Event.objects.filter(pk=event.pk).update(description=" "))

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
