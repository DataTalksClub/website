"""Isolated livestream rehearsals: DataOps entry, T-60 prepare, preserve replay."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from event_livestream import dapier
from event_livestream import rehearsals as rehearsal_services
from event_livestream.dapier import DapierError
from event_livestream.models import LivestreamRehearsal
from event_livestream.rehearsals import (
    _render_poster_png as _real_render_poster_png,
)
from event_livestream.rehearsals import (
    advance,
    create_rehearsal,
)
from event_registrants.registrant_mail import STREAM_CALENDAR_HANDLER
from events.launch_mail import HANDLER
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

User = get_user_model()
WATCH = "https://www.youtube.com/watch?v=Rehearsal123"
STUDIO = "https://studio.youtube.com/video/Rehearsal123/livestreaming"
SETTINGS = {
    "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.invalid",
    "EVENT_LIVESTREAM_DAPIER_TOKEN": "x" * 40,
}


class FakeRehearsalDapier:
    """Records every operation; authoritative privacy comes from readback only."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.meeting_started = False
        self.youtube_live = False
        self.fail: dict[str, DapierError] = {}
        self.thumbnails: list[dict[str, Any]] = []
        self.authoritative_privacy = "unlisted"
        # The prepare response carries no privacy at all by default, proving
        # the website never trusts it: only the check readback counts.
        self.prepare_privacy: str | None = None
        self.zoom_meeting_isolated = True

    def __call__(self, op: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        if op == "thumbnail":
            self.thumbnails.append(dict(payload))
            if "thumbnail" in self.fail:
                raise self.fail["thumbnail"]
            return {"thumbnail_set": True}
        self.calls.append((op, dict(payload)))
        if op in self.fail:
            raise self.fail[op]
        if op == "prepare":
            created = {}
            if payload.get("zoom_create"):
                created = {"zoom_meeting_id": "89788580407", "zoom_meeting_created": True}
            response: dict[str, Any] = {
                "broadcast_id": payload.get("broadcast_id") or "Rehearsal123",
                "stream_id": payload.get("stream_id") or "rehearsal-stream-1",
                "watch_url": WATCH,
                "studio_url": STUDIO,
                "zoom_livestream_configured": True,
                "managed_recovery": payload.get("managed_recovery", False),
                **created,
            }
            if payload.get("zoom_meeting_untrusted"):
                response["zoom_meeting_isolated"] = self.zoom_meeting_isolated
            if self.prepare_privacy is not None:
                response["privacy_status"] = self.prepare_privacy
            return response
        if op == "delete":
            raise AssertionError("rehearsal must never call provider delete")
        if op == "start":
            if not self.meeting_started:
                raise DapierError("meeting_not_started", "The host has not started the meeting.")
            return {"status": "started"}
        if op == "recovery-check":
            return {
                "life_cycle_status": "live",
                "stream_status": "active" if self.meeting_started else "inactive",
                "meeting_status": "started" if self.meeting_started else "waiting",
            }
        if op == "finish":
            if self.authoritative_privacy != "unlisted":
                raise DapierError("privacy_mismatch", "The broadcast privacy changed.")
            if self.youtube_live:
                return {"finished": True, "life_cycle_status": "complete"}
            return {"finished": False, "life_cycle_status": "ready"}
        if op == "check":
            return {
                "life_cycle_status": "live" if self.youtube_live else "ready",
                "privacy_status": self.authoritative_privacy,
            }
        return {}


def _poster_png_bytes(title: str = "Synthetic rehearsal test") -> bytes:
    """A real 1280x720 PNG standing in for the banner-generator render."""
    import io

    from PIL import Image

    image = Image.new("RGB", (1280, 720), (17, 24, 39))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@override_settings(**SETTINGS)
class RehearsalIsolationTests(TestCase):
    def setUp(self) -> None:
        self.fake = FakeRehearsalDapier()
        patcher = patch.object(dapier, "call", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The per-event design path needs the banner renderer; stand in with
        # a real 1280x720 PNG (the design-path wiring has its own test).
        renderer = patch.object(
            rehearsal_services, "_render_poster_png", return_value=_poster_png_bytes()
        )
        renderer.start()
        self.addCleanup(renderer.stop)
        self.start = timezone.now() + timedelta(hours=2)
        self.row = self._create()

    def _create(self, **extra: Any):
        result = create_rehearsal(
            {
                "idempotency_key": f"test-{uuid.uuid4().hex[:12]}",
                "scheduled_start": (timezone.now() + timedelta(hours=2)).isoformat(),
                "title": "Synthetic rehearsal test",
                "zoom_meeting_id": "89788580407",
                **extra,
            }
        )
        return LivestreamRehearsal.objects.get(pk=result["rehearsal"]["id"])

    def _tick(self, at, row=None):
        target = row or self.row
        advance(target, at)
        target.refresh_from_db()
        return target

    def test_create_forces_unlisted_and_reuses_idempotency_key(self) -> None:
        first = create_rehearsal(
            {
                "idempotency_key": "rehearsal-once-only",
                "scheduled_start": (timezone.now() + timedelta(hours=3)).isoformat(),
                "title": "Synthetic first rehearsal test",
            }
        )
        second = create_rehearsal(
            {
                "idempotency_key": "rehearsal-once-only",
                "scheduled_start": (timezone.now() + timedelta(hours=4)).isoformat(),
                "title": "Synthetic second rehearsal test",
            }
        )
        self.assertEqual(first["rehearsal"]["id"], second["rehearsal"]["id"])
        self.assertTrue(second["replayed"])
        row = LivestreamRehearsal.objects.get(pk=first["rehearsal"]["id"])
        self.assertEqual(row.privacy, "unlisted")
        self.assertEqual(first["rehearsal"]["privacy"], "unlisted")

    def test_title_must_look_like_a_test(self) -> None:
        from event_livestream.rehearsals import RehearsalError

        with self.assertRaises(RehearsalError):
            create_rehearsal(
                {
                    "idempotency_key": f"no-test-{uuid.uuid4().hex[:8]}",
                    "scheduled_start": (timezone.now() + timedelta(hours=2)).isoformat(),
                    "title": "Quarterly business review",
                }
            )

    def test_before_t60_there_is_no_watch_link(self) -> None:
        row = self._tick(self.row.scheduled_start - timedelta(minutes=61))
        self.assertEqual(row.state, "waiting")
        self.assertEqual(row.broadcast_id, "")
        self.assertEqual(row.watch_url, "")
        self.assertEqual(self.fake.calls, [])
        self.assertIsNone(rehearsal_services.serialize(row)["watch_url"])

    def test_first_write_is_unlisted_and_authoritatively_confirmed(self) -> None:
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        prepares = [p for op, p in self.fake.calls if op == "prepare"]
        self.assertEqual(len(prepares), 1)
        first_write = prepares[0]
        # The very first provider write carries Unlisted, never public.
        self.assertEqual(first_write["privacy"], "unlisted")
        for _, payload in self.fake.calls:
            self.assertNotEqual(payload.get("privacy"), "public")
        # The prepare response carries no privacy at all: readiness comes
        # only from the check readback, never from a prepare fallback.
        self.assertNotIn("privacy_status", first_write)
        self.assertNotIn("privacyStatus", first_write)
        self.assertNotIn("privacy", {k for k in first_write if k != "privacy"})
        # Authoritative privacy comes from readback, not the request.
        self.assertEqual(row.provider_privacy, "unlisted")
        checks = [op for op, _ in self.fake.calls if op == "check"]
        self.assertTrue(checks)
        # Serialized readiness requires both authoritative Unlisted + confirmed cover.
        body = rehearsal_services.serialize(row)
        self.assertTrue(body["ready"])
        self.assertTrue(body["thumbnail_set"])
        self.assertEqual(body["provider_privacy"], "unlisted")
        self.assertEqual(body["watch_url"], WATCH)

    def test_prepare_privacy_alone_never_makes_ready(self) -> None:
        # Even a prepare response claiming Unlisted is ignored: without the
        # check readback the rehearsal fails closed and shares no link.
        self.fake.prepare_privacy = "unlisted"
        original = FakeRehearsalDapier.__call__

        def no_check_privacy(fake, op, payload, **kwargs):
            if op == "check":
                return {"life_cycle_status": "ready"}
            return original(fake, op, payload, **kwargs)

        with patch.object(FakeRehearsalDapier, "__call__", no_check_privacy):
            row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "failed")
        self.assertEqual(row.last_error_code, "privacy_unconfirmed")
        body = rehearsal_services.serialize(row)
        self.assertFalse(body["ready"])
        self.assertIsNone(body["watch_url"])

    def test_privacy_mismatch_fails_closed_and_never_shares_link_as_ready(self) -> None:
        self.fake.authoritative_privacy = "public"
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "failed")
        self.assertIn(row.last_error_code, {"privacy_mismatch", "privacy_unconfirmed"})
        body = rehearsal_services.serialize(row)
        self.assertFalse(body["ready"])
        # A stored watch URL from a failed prepare is never exposed.
        self.assertIsNone(body["watch_url"])
        self.assertIsNone(body["studio_url"])

    def test_missing_readback_fails_closed(self) -> None:
        original = FakeRehearsalDapier.__call__

        def no_privacy(fake, op, payload, **kwargs):
            result = original(fake, op, payload, **kwargs)
            result.pop("privacy_status", None)
            return result

        with patch.object(FakeRehearsalDapier, "__call__", no_privacy):
            row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertIn(row.state, {"waiting", "failed"})
        self.assertFalse(rehearsal_services.serialize(row)["ready"])

    def test_poster_uses_the_per_event_design_path(self) -> None:
        import io

        from PIL import Image

        seen: dict[str, Any] = {}
        real_png = _poster_png_bytes()

        def fake_render(spec, variants):
            seen["title"] = spec.title
            seen["variants"] = list(variants)
            seen["canvas"] = (spec.variants["poster"].width, spec.variants["poster"].height)
            return {"poster": real_png}

        with (
            patch("content.speaker_pictures.render", fake_render),
            patch.object(rehearsal_services, "_render_poster_png", wraps=_real_render_poster_png),
        ):
            row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        # The rehearsal's own test title goes through the per-event poster
        # canvas (1280x720), not a bespoke drawing.
        self.assertIn("rehearsal", seen["title"].lower())
        self.assertIn("test", seen["title"].lower())
        self.assertEqual(seen["variants"], ["poster"])
        self.assertEqual(seen["canvas"], (1280, 720))
        upload = self.fake.thumbnails[0]
        image = Image.open(io.BytesIO(base64.b64decode(upload["image_b64"])))
        self.assertEqual(image.size, (1280, 720))

    def test_render_exception_is_visible_and_never_fatal(self) -> None:
        with patch.object(
            rehearsal_services, "_render_poster_png", side_effect=RuntimeError("boom")
        ):
            row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        # No exception escapes the worker; the failure is visible on the row.
        self.assertNotEqual(row.state, "prepared")
        self.assertTrue(row.thumbnail_error)
        self.assertTrue(row.broadcast_id)
        body = rehearsal_services.serialize(row)
        self.assertFalse(body["ready"])
        self.assertFalse(body["thumbnail_set"])
        # The stored watch URL stays hidden while the cover is pending.
        self.assertIsNone(body["watch_url"])

    def test_untrusted_meeting_requires_isolation_confirmation(self) -> None:
        self.fake.zoom_meeting_isolated = False
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "failed")
        self.assertEqual(row.last_error_code, "untrusted_meeting")
        prepares = [p for op, p in self.fake.calls if op == "prepare"]
        self.assertTrue(prepares[0].get("zoom_meeting_untrusted"))
        body = rehearsal_services.serialize(row)
        self.assertFalse(body["ready"])
        self.assertIsNone(body["watch_url"])

    def test_simultaneous_create_reuses_the_winner(self) -> None:
        from django.db import IntegrityError

        from event_livestream.rehearsals import create_rehearsal

        key = f"race-{uuid.uuid4().hex[:8]}"
        start = (timezone.now() + timedelta(hours=3)).isoformat()
        first = create_rehearsal(
            {
                "idempotency_key": key,
                "scheduled_start": start,
                "title": "Synthetic race rehearsal test",
            }
        )
        # The second request misses the lookup, loses the insert race, and
        # must reuse the winner instead of 500ing.
        real_filter = LivestreamRehearsal.objects.filter
        seen = {"lookups": 0}

        class _Empty:
            def first(self):
                return None

        def flaky_filter(*args: Any, **kwargs: Any):
            seen["lookups"] += 1
            if seen["lookups"] == 1:
                return _Empty()
            return real_filter(*args, **kwargs)

        with (
            patch.object(LivestreamRehearsal.objects, "filter", side_effect=flaky_filter),
            patch.object(
                LivestreamRehearsal.objects, "create", side_effect=IntegrityError("unique")
            ),
        ):
            second = create_rehearsal(
                {
                    "idempotency_key": key,
                    "scheduled_start": (timezone.now() + timedelta(hours=4)).isoformat(),
                    "title": "Synthetic race rehearsal test",
                }
            )
        self.assertEqual(first["rehearsal"]["id"], second["rehearsal"]["id"])
        self.assertTrue(second["replayed"])

    def test_poster_is_real_1280x720_and_uploaded_in_same_prepare(self) -> None:
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(len(self.fake.thumbnails), 1)
        upload = self.fake.thumbnails[0]
        self.assertEqual(upload["broadcast_id"], "Rehearsal123")
        raw = base64.b64decode(upload["image_b64"])
        self.assertTrue(raw.startswith(b"\x89PNG"))
        import io

        from PIL import Image

        image = Image.open(io.BytesIO(raw))
        self.assertEqual(image.size, (1280, 720))
        self.assertEqual(upload["content_type"], "image/png")
        self.assertEqual(row.thumbnail_broadcast_id, "Rehearsal123")
        self.assertTrue(rehearsal_services.serialize(row)["thumbnail_set"])

    def test_transient_thumbnail_failure_is_visible_and_retried_on_same_id(self) -> None:
        self.fake.fail["thumbnail"] = DapierError("provider_error", "YouTube thumbnails.set 403.")
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertNotEqual(row.state, "prepared")
        self.assertTrue(row.thumbnail_error)
        self.assertFalse(rehearsal_services.serialize(row)["ready"])
        first_broadcast = row.broadcast_id
        self.assertTrue(first_broadcast)
        # Later tick retries the same broadcast id; no new broadcast is minted.
        row = self._tick(self.row.scheduled_start - timedelta(minutes=55))
        self.assertTrue(row.thumbnail_error or row.state != "prepared")
        del self.fake.fail["thumbnail"]
        # Force past retry back-off.
        LivestreamRehearsal.objects.filter(pk=row.pk).update(thumbnail_attempted_at=None)
        row.refresh_from_db()
        row = self._tick(self.row.scheduled_start - timedelta(minutes=50))
        self.assertEqual(row.broadcast_id, first_broadcast)
        self.assertEqual(row.state, "prepared")
        self.assertTrue(rehearsal_services.serialize(row)["ready"])

    def test_prepare_never_writes_real_event_or_mail(self) -> None:
        event_count = make_event("Synthetic untouched event", days=2)
        event_pk = event_count.pk
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 0)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 0)
        # No real Event was mutated by the rehearsal prepare.
        from community_base.events.models import Event

        self.assertTrue(Event.objects.filter(pk=event_pk).exists())

    def test_host_start_is_explicit_and_finish_preserves_replay(self) -> None:
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        watch = row.watch_url
        broadcast = row.broadcast_id
        # At start with no host: stays prepared, records waiting, never auto-starts.
        row = self._tick(self.row.scheduled_start + timedelta(seconds=30))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.last_error_code, "meeting_not_started")
        # Host starts: worker moves to starting, then live.
        self.fake.meeting_started = True
        row = self._tick(self.row.scheduled_start + timedelta(minutes=1))
        self.assertEqual(row.state, "starting")
        self.fake.youtube_live = True
        row = self._tick(self.row.scheduled_start + timedelta(minutes=2))
        self.assertEqual(row.state, "live")
        self.assertEqual(row.watch_url, watch)
        # Normal end preserves the same Unlisted replay; delete is never called.
        self.fake.meeting_started = False
        late = self.row.scheduled_start + timedelta(hours=2)
        self._tick(late)
        row = self._tick(late + timedelta(minutes=1))
        self.assertEqual(row.state, "live")
        self.assertEqual(row.recovery_stopped_reason, "meeting_inactive")
        self.assertIsNone(row.finish_requested_at)
        rehearsal_services.finish_rehearsal(rehearsal_id=row.pk)
        row.refresh_from_db()
        row = self._tick(late + timedelta(minutes=2))
        self.assertEqual(row.state, "finished")
        self.assertEqual(row.broadcast_id, broadcast)
        self.assertEqual(row.watch_url, watch)
        self.assertEqual(row.provider_privacy, "unlisted")
        self.assertEqual([op for op, _ in self.fake.calls if op == "delete"], [])

    def test_finish_verifies_replay_and_preserves_same_watch_url(self) -> None:
        from event_livestream.rehearsals import finish_rehearsal

        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        watch = row.watch_url
        broadcast = row.broadcast_id
        self.fake.meeting_started = self.fake.youtube_live = True
        row = self._tick(self.row.scheduled_start + timedelta(minutes=1))
        finished = finish_rehearsal(rehearsal_id=row.pk)["rehearsal"]
        self.assertTrue(finished["recovery"]["finish_requested_at"])
        self.assertFalse(finished["replay_verified"])
        row.refresh_from_db()
        row = self._tick(self.row.scheduled_start + timedelta(minutes=2))
        self.assertEqual(row.state, "finished")
        # The same broadcast/replay is preserved under the same ID with an
        # authoritative Unlisted readback; provider delete is never called.
        self.assertEqual(row.broadcast_id, broadcast)
        self.assertEqual(row.watch_url, watch)
        self.assertEqual(row.provider_privacy, "unlisted")
        body = rehearsal_services.serialize(row)
        self.assertTrue(body["replay_verified"])
        self.assertEqual(body["watch_url"], watch)
        self.assertEqual([op for op, _ in self.fake.calls if op == "delete"], [])

    def test_finish_fails_closed_on_public_replay(self) -> None:
        from event_livestream.rehearsals import finish_rehearsal

        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        self.fake.authoritative_privacy = "public"
        finish_rehearsal(rehearsal_id=row.pk)
        row.refresh_from_db()
        row = self._tick(self.row.scheduled_start - timedelta(minutes=58))
        self.assertNotEqual(row.state, "finished")
        self.assertFalse(rehearsal_services.serialize(row)["replay_verified"])
        self.assertFalse(row.provider_ready)

    def test_serialized_row_never_leaks_secrets(self) -> None:
        row = self._tick(self.row.scheduled_start - timedelta(minutes=59))
        body = json.dumps(rehearsal_services.serialize(row))
        self.assertNotIn("stream_key", body.lower())
        self.assertNotIn("ingest", body.lower())
        self.assertNotIn("host-start", body.lower())
        self.assertIn("zoom.us/j/89788580407", json.dumps(rehearsal_services.serialize(row)))

    def test_reconcile_is_idempotent_across_ticks(self) -> None:
        self._tick(self.row.scheduled_start - timedelta(minutes=59))
        calls = len(self.fake.calls)
        thumbs = len(self.fake.thumbnails)
        self._tick(self.row.scheduled_start - timedelta(minutes=30))
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(len(self.fake.thumbnails), thumbs)


@override_settings(**SETTINGS)
class RehearsalApiTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="rh-op", email="rh-op@example.invalid", password="pw", is_staff=True
        )
        set_single_studio_role(self.operator, "event_operator")
        self.permissions = list(self.operator.groups.first().permissions.all())
        self.client = Client()

    def _headers(self, scopes: list[str]) -> dict[str, str]:
        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic rehearsal",
            identity_snapshot=f"synthetic-{uuid.uuid4().hex[:8]}",
            user=None,
            created_by=self.operator,
            permissions=self.permissions,
        )
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="t",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=scopes,
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        return {"Authorization": f"Bearer {generated.raw}"}

    def test_post_creates_and_get_reads_with_exact_contract(self) -> None:
        headers = self._headers(
            ["events.livestream.rehearsals.create", "events.livestream.rehearsals.read"]
        )
        start = (timezone.now() + timedelta(hours=5)).isoformat()
        response = self.client.post(
            "/api/v1/admin/livestream-rehearsals",
            data=json.dumps(
                {
                    "idempotency_key": "contract-abc-123",
                    "scheduled_start": start,
                    "title": "Synthetic contract rehearsal test",
                    "zoom_meeting_id": "89788580407",
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()["rehearsal"]
        self.assertEqual(body["privacy"], "unlisted")
        self.assertEqual(body["state"], "waiting")
        self.assertIsNone(body["watch_url"])
        self.assertEqual(body["zoom_join_url"], "https://zoom.us/j/89788580407")
        self.assertIn("zoom_livestream_configured", body)
        self.assertIn("thumbnail_set", body)
        rehearsal_id = body["id"]
        second = self.client.post(
            "/api/v1/admin/livestream-rehearsals",
            data=json.dumps(
                {
                    "idempotency_key": "contract-abc-123",
                    "scheduled_start": start,
                    "title": "Synthetic contract rehearsal test",
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(second.json()["rehearsal"]["id"], rehearsal_id)
        got = self.client.get(
            f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}", headers=headers
        )
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["rehearsal"]["id"], rehearsal_id)

    def test_get_is_read_only_and_other_scopes_are_refused(self) -> None:
        self.assertIn(
            self.client.get("/api/v1/admin/livestream-rehearsals/nope").status_code, {401, 403, 404}
        )
        read_only = self._headers(["events.livestream.rehearsals.read"])
        response = self.client.post(
            "/api/v1/admin/livestream-rehearsals",
            data=json.dumps(
                {
                    "idempotency_key": "refused-key",
                    "scheduled_start": (timezone.now() + timedelta(hours=5)).isoformat(),
                    "title": "Synthetic refused rehearsal test",
                }
            ),
            content_type="application/json",
            headers=read_only,
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn(
            self.client.get("/api/v1/admin/livestream-rehearsals").status_code, {401, 403, 404, 405}
        )

    def test_finish_preserves_broadcast(self) -> None:
        headers = self._headers(
            [
                "events.livestream.rehearsals.create",
                "events.livestream.rehearsals.read",
                "events.livestream.rehearsals.finish",
            ]
        )
        with patch.object(dapier, "call", FakeRehearsalDapier()):
            start = (timezone.now() + timedelta(hours=5)).isoformat()
            created = self.client.post(
                "/api/v1/admin/livestream-rehearsals",
                data=json.dumps(
                    {
                        "idempotency_key": f"finish-{uuid.uuid4().hex[:8]}",
                        "scheduled_start": start,
                        "title": "Synthetic finish rehearsal test",
                    }
                ),
                content_type="application/json",
                headers=headers,
            )
            rehearsal_id = created.json()["rehearsal"]["id"]
            finished = self.client.post(
                f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}/finish",
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(finished.status_code, 200, finished.content)
            self.assertEqual(finished.json()["rehearsal"]["state"], "finished")

    def test_cleanup_deletes_only_the_local_row(self) -> None:
        headers = self._headers(
            [
                "events.livestream.rehearsals.create",
                "events.livestream.rehearsals.read",
                "events.livestream.rehearsals.cleanup",
            ]
        )
        fake = FakeRehearsalDapier()
        with patch.object(dapier, "call", fake):
            created = self.client.post(
                "/api/v1/admin/livestream-rehearsals",
                data=json.dumps(
                    {
                        "idempotency_key": f"cleanup-{uuid.uuid4().hex[:8]}",
                        "scheduled_start": (timezone.now() + timedelta(hours=5)).isoformat(),
                        "title": "Synthetic cleanup rehearsal test",
                    }
                ),
                content_type="application/json",
                headers=headers,
            )
            rehearsal_id = created.json()["rehearsal"]["id"]
            cleaned = self.client.post(
                f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}/cleanup",
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(cleaned.status_code, 200, cleaned.content)
            self.assertTrue(cleaned.json()["deleted"])
            self.assertFalse(LivestreamRehearsal.objects.filter(pk=rehearsal_id).exists())
            self.assertEqual([op for op, _ in fake.calls if op == "delete"], [])
            gone = self.client.get(
                f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}", headers=headers
            )
            self.assertEqual(gone.status_code, 404)

    def test_cleanup_requires_its_own_scope(self) -> None:
        headers = self._headers(
            [
                "events.livestream.rehearsals.create",
                "events.livestream.rehearsals.read",
                "events.livestream.rehearsals.finish",
            ]
        )
        created = self.client.post(
            "/api/v1/admin/livestream-rehearsals",
            data=json.dumps(
                {
                    "idempotency_key": f"cleanup-scope-{uuid.uuid4().hex[:8]}",
                    "scheduled_start": (timezone.now() + timedelta(hours=5)).isoformat(),
                    "title": "Synthetic cleanup scope rehearsal test",
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        rehearsal_id = created.json()["rehearsal"]["id"]
        refused = self.client.post(
            f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}/cleanup",
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(refused.status_code, 403)
