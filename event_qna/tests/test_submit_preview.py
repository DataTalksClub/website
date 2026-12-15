"""Only the private presenter can decrypt committed public submission previews."""

import base64
import json
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.db import transaction
from django.test import TestCase, override_settings

from event_qna import realtime, relay, services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity


@override_settings(QNA_WEBSOCKETS_ENABLED=True, QNA_REDIS_URL="redis://localhost")
class SubmitPreviewTests(TestCase):
    def setUp(self):
        self.event = create_event_identity(
            title="Preview timing",
            event_type="webinar",
            speakers=[("preview-speaker", "Preview speaker")],
            description="Synthetic room for testing presenter delivery.",
        )
        self.room = services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.root = services.event_qna_path(self.event) + "/"

    def test_public_submit_sealed_only_after_commit(self):
        self.assertNotContains(self.client.get(self.root), "presenter_key")
        with patch.object(realtime, "_publisher") as pub:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    self.root + "api/questions/",
                    {"text": "Synthetic timing sample?", "author_name": "Private name"},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 201)
                pub.assert_not_called()
            channel, message = pub.return_value.publish.call_args.args
        self.assertEqual(channel, relay.PREVIEW_CHANNEL)
        topic, payload = message.split(":")
        self.assertEqual(topic, realtime._topic(self.room.pk))
        self.assertNotIn("Synthetic", message)
        data = base64.b64decode(payload)
        key = bytes.fromhex(realtime.presenter_key(self.room.pk))
        decoded = json.loads(AESGCM(key).decrypt(data[:12], data[12:], None))
        self.assertEqual(decoded["text"], "Synthetic timing sample?")
        self.assertIsNone(decoded["author_name"])
        self.assertNotIn("participant_digest", decoded)
        self.room.refresh_from_db()
        self.assertEqual(decoded["revision"], self.room.revision)
        with self.assertRaises(InvalidTag):
            AESGCM(bytes.fromhex(topic)).decrypt(data[:12], data[12:], None)

    def test_rollback_and_old_relay(self):
        with patch.object(realtime, "_publisher") as pub:
            pub.return_value.publish.return_value = 0
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    realtime.notify_after_commit("rollback", lambda: None, preview={"text": "x"})
                    transaction.set_rollback(True)
                realtime.notify_after_commit("ok", lambda: None, preview={"text": "y"})
            self.assertEqual(pub.return_value.publish.call_count, 2)
            pub.return_value.publish.assert_called_with(relay.CHANNEL, realtime._topic("ok"))

    def test_without_public_access_only_an_opaque_hint(self):
        with patch.object(realtime, "_publisher") as pub:
            with self.captureOnCommitCallbacks(execute=True):
                services.submit_question(
                    self.event.pk,
                    session=self.room,
                    participant="sample",
                    text="No preview?",
                    public_preview=False,
                )
            pub.return_value.publish.assert_called_once_with(
                relay.CHANNEL, realtime._topic(self.room.pk)
            )

    def test_key_only_on_authorized_public_present_page(self):
        grant = services.create_cohost(self.event.pk, actor_ref="test", name="preview-host")
        self.assertNotContains(
            self.client.get(self.root + "present/"), "presenter_key", status_code=403
        )
        response = self.client.post(grant["join_url"], {"passcode": grant["passcode"]}, secure=True)
        self.assertEqual(response.status_code, 302)
        key = realtime.presenter_key(self.room.pk)
        self.assertContains(self.client.get(self.root + "present/", secure=True), key)
        self.assertNotContains(self.client.get(self.root + "host/", secure=True), key)
        self.assertNotContains(self.client.get(self.root, secure=True), key)
        self.event.required_level = 1
        self.event.save(update_fields=["required_level"])
        response = self.client.get(self.root + "present/", secure=True)
        self.assertNotIn(key.encode(), response.content)
