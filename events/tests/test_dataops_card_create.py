"""POST /api/v1/admin/events with the optional DataOps Card identity (synthetic data only)."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from community_base.events.models import Event, Host
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from event_registrants.models import EventOperatorConfig
from events.admin_services import DATAOPS_CARD_EVENT_NAMESPACE, DataOpsCardKey
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.event_pictures import TEST_PICTURE_PAYLOAD

User = get_user_model()
URL = "/api/v1/admin/events"
SPEAKER_UPDATE_SCOPE = "events.manage.speakers.update"


class DataOpsCardCreateTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="card-op", email="card-op@dtcdev.click", password="pw", is_staff=True
        )
        set_single_studio_role(self.operator, "event_operator")
        group = self.operator.groups.first()
        assert group is not None
        self.permissions = list(group.permissions.all())
        self.client = Client()
        self.service = self._principal(APIPrincipal.Kind.SERVICE, ["events.manage.create"])
        self.service_list = self._principal(
            APIPrincipal.Kind.SERVICE,
            [
                "events.manage.create",
                "events.manage.list",
                "events.manage.detail",
                "events.manage.update",
            ],
        )
        self.human = self._principal(APIPrincipal.Kind.HUMAN, ["events.manage.create"])
        self.no_scope = self._principal(APIPrincipal.Kind.SERVICE, ["events.manage.list"])
        self.speaker = self.client.post(
            URL + "/speakers",
            data=json.dumps({"short": "card-speaker", "name": "Card Speaker"}),
            content_type="application/json",
            headers=self._principal(APIPrincipal.Kind.SERVICE, ["events.manage.speakers.create"]),
        )
        self.assertEqual(self.speaker.status_code, 201, self.speaker.content)
        self.base = self._count()

    def _principal(self, kind: str, scopes: list[str]) -> dict[str, str]:
        human = kind == APIPrincipal.Kind.HUMAN
        user = (
            User.objects.create_user(username=f"h-{uuid.uuid4().hex[:8]}", is_staff=True)
            if human
            else None
        )
        if user is not None:
            set_single_studio_role(user, "event_operator")
        principal = create_principal(
            kind=kind,
            name="Synthetic",
            identity_snapshot=f"synthetic-{uuid.uuid4().hex[:8]}",
            user=user,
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

    def _body(self, **extra: Any) -> dict[str, Any]:
        start = (timezone.now() + timedelta(days=7)).replace(microsecond=0)
        body = {
            "picture": TEST_PICTURE_PAYLOAD,
            "title": "Synthetic Card Webinar",
            "type": "webinar",
            "description": "Synthetic.",
            "start_datetime": start.isoformat(),
            "speakers": ["card-speaker"],
            "publish": False,
        }
        body.update(extra)
        return body

    def _post(self, headers: dict[str, str], body: dict[str, Any]) -> Any:
        return self.client.post(
            URL, data=json.dumps(body), content_type="application/json", headers=headers
        )

    def _count(self) -> tuple[int, int]:
        return Event.objects.count(), EventOperatorConfig.objects.count()

    def test_speaker_title_update_only_changes_title_and_replay_skips_save(self) -> None:
        host = Host.objects.get(slug="card-speaker")
        host.slug = "card-speaker-slug"
        host.bio = "Keep this biography."
        host.photo_url = "https://example.test/portrait.jpg"
        host.is_active = False
        host.save()
        original = Host.objects.filter(pk=host.pk).values().get()
        headers = self._principal(APIPrincipal.Kind.SERVICE, [SPEAKER_UPDATE_SCOPE])
        title = "Staff Engineer at R&D"
        response = self.client.patch(
            URL + "/speakers/card-speaker",
            {"title": f"  {title}  "},
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {"speaker": self.speaker.json()["speaker"] | {"title": title}},
        )
        self.assertEqual(
            Host.objects.filter(pk=host.pk).values().get(), original | {"title": title}
        )
        with patch.object(Host, "save") as save:
            replay = self.client.patch(
                URL + "/speakers/card-speaker-slug",
                {"title": title},
                content_type="application/json",
                headers=headers,
            )
        save.assert_not_called()
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json(), response.json())

    def test_speaker_title_update_requires_its_own_scope(self) -> None:
        for headers, status in (
            ({}, 401),
            (self._principal(APIPrincipal.Kind.SERVICE, ["events.manage.speakers.create"]), 403),
        ):
            response = self.client.patch(
                URL + "/speakers/card-speaker",
                {"title": "Engineer"},
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(Host.objects.get(slug="card-speaker").title, "")

    def test_speaker_title_update_rejects_unknown_speaker(self) -> None:
        headers = self._principal(APIPrincipal.Kind.SERVICE, [SPEAKER_UPDATE_SCOPE])
        response = self.client.patch(
            URL + "/speakers/missing-speaker",
            {"title": "Engineer"},
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(Host.objects.filter(slug="missing-speaker").exists())

    def test_speaker_title_update_validates_payload(self) -> None:
        headers = self._principal(APIPrincipal.Kind.SERVICE, [SPEAKER_UPDATE_SCOPE])
        invalid_payloads = [
            {},
            {"title": "Engineer", "bio": "Overwrite"},
            *(
                {"title": value}
                for value in (None, 42, "", "   ", "a" * 81, "<x", "x>", "x\t", "a\x7fb", "Инженер")
            ),
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.client.patch(
                    URL + "/speakers/card-speaker",
                    payload,
                    content_type="application/json",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(Host.objects.get(slug="card-speaker").title, "")
        for title in ("x", "é" * 80):
            response = self.client.patch(
                URL + "/speakers/card-speaker",
                {"title": f" {title} "},
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["speaker"]["title"], title)

    def test_create_and_repeat_return_same_event_without_picture(self) -> None:
        card = str(uuid.uuid4())
        first = self._post(self.service, self._body(dataops_card_id=card))
        self.assertEqual(first.status_code, 201, first.content)
        event = first.json()["event"]
        self.assertEqual(event["id"], str(uuid.uuid5(DATAOPS_CARD_EVENT_NAMESPACE, card)))
        counts = self._count()
        self.assertEqual(counts, (self.base[0] + 1, self.base[1] + 1))
        # Replay returns current state before requiring the picture or title.
        replay_body = {"dataops_card_id": card.upper()}
        replay = self._post(self.service, replay_body)
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertEqual(replay.json()["event"]["id"], event["id"])
        self.assertEqual(replay.json()["event"]["public_id"], event["public_id"])
        self.assertEqual(self._count(), counts)

    def test_create_only_replay_does_not_disclose_later_event_details(self) -> None:
        card = str(uuid.uuid4())
        created = self._post(self.service, self._body(dataops_card_id=card))
        self.assertEqual(created.status_code, 201, created.content)
        event_id = created.json()["event"]["id"]
        join_url = "https://example.com/join/synthetic-private-meeting"
        updated = self.client.patch(
            f"{URL}/{event_id}",
            data=json.dumps({"zoom_join_url": join_url}),
            content_type="application/json",
            headers=self.service_list,
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(
            self.client.get(f"{URL}/{event_id}", headers=self.service).status_code, 403
        )

        limited = self._post(self.service, {"dataops_card_id": card})
        self.assertEqual(limited.status_code, 201, limited.content)
        self.assertEqual(set(limited.json()["event"]), {"id", "public_id", "public_url", "status"})
        privileged = self._post(self.service_list, {"dataops_card_id": card})
        self.assertEqual(privileged.status_code, 201, privileged.content)
        self.assertEqual(privileged.json()["event"]["zoom_join_url"], join_url)
        self.assertIn("registration_counts", privileged.json()["event"])

    def test_distinct_cards_make_distinct_events(self) -> None:
        a = self._post(self.service, self._body(dataops_card_id=str(uuid.uuid4())))
        b = self._post(self.service, self._body(dataops_card_id=str(uuid.uuid4())))
        self.assertNotEqual(a.json()["event"]["id"], b.json()["event"]["id"])
        self.assertEqual(self._count(), (self.base[0] + 2, self.base[1] + 2))

    def test_without_card_id_behaviour_is_unchanged(self) -> None:
        a = self._post(self.service, self._body())
        b = self._post(self.service, self._body())
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertNotEqual(a.json()["event"]["id"], b.json()["event"]["id"])
        # No uploaded picture is needed: the event's picture is its HTML/CSS event-art.
        without = self._post(
            self.service, {k: v for k, v in self._body().items() if k != "picture"}
        )
        self.assertEqual(without.status_code, 201, without.content)
        self.assertEqual(without.json()["event"]["banner_url"], "")

    def test_new_card_needs_no_picture_and_replays(self) -> None:
        body = self._body(dataops_card_id=str(uuid.uuid4()))
        del body["picture"]
        first = self._post(self.service, body)
        self.assertEqual(first.status_code, 201, first.content)
        again = self._post(self.service, body)
        self.assertEqual(again.json()["event"]["id"], first.json()["event"]["id"])
        self.assertEqual(self._count(), (self.base[0] + 1, self.base[1] + 1))

    def test_invalid_ids_rejected(self) -> None:
        for bad in [
            "",
            "nope",
            5,
            None,
            ["x"],
            "{" + str(uuid.uuid4()) + "}",
            uuid.uuid4().hex,
            "00000000-0000-0000-0000-000000000000",
        ]:
            resp = self._post(self.service, self._body(dataops_card_id=bad))
            self.assertEqual(resp.status_code, 400, (bad, resp.content))
            self.assertEqual(resp.json()["error"]["code"], "invalid_dataops_card_id")
        self.assertEqual(self._count(), self.base)

    def test_human_and_unscoped_callers_cannot_use_field(self) -> None:
        card = str(uuid.uuid4())
        for headers in (self.human, self.no_scope):
            resp = self._post(headers, self._body(dataops_card_id=card))
            self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(self._count(), self.base)

    def test_client_cannot_inject_internal_key(self) -> None:
        resp = self._post(self.human, self._body(_dataops_card_key=str(uuid.uuid4())))
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_race_recovers_after_savepoint_rollback(self) -> None:
        card = str(uuid.uuid4())
        first = self._post(self.service, self._body(dataops_card_id=card))
        counts = self._count()
        from events import admin_services

        real = admin_services._existing_card_event
        calls = {"n": 0}

        def stale(key: DataOpsCardKey) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else real(key)

        with patch.object(admin_services, "_existing_card_event", stale):
            resp = self._post(self.service, self._body(dataops_card_id=card))
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(resp.json()["event"]["id"], first.json()["event"]["id"])
        self.assertEqual(self._count(), counts)

    def test_unrelated_integrity_error_is_not_swallowed(self) -> None:
        from django.db import IntegrityError

        with patch("events.admin_services._create_event", side_effect=IntegrityError("x")):
            resp = self._post(self.service, self._body(dataops_card_id=str(uuid.uuid4())))
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self._count(), self.base)

    def test_failure_after_create_rolls_back_event_and_picture(self) -> None:
        with patch("events.admin_services._audit_event_write", side_effect=RuntimeError("boom")):
            resp = self._post(self.service, self._body(dataops_card_id=str(uuid.uuid4())))
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(self._count(), self.base)

    def test_public_id_lookup_finds_card_event(self) -> None:
        card = str(uuid.uuid4())
        created = self._post(self.service_list, self._body(dataops_card_id=card)).json()["event"]
        found = self.client.get(URL, {"public_id": created["public_id"]}, headers=self.service_list)
        self.assertEqual(found.status_code, 200, found.content)
        self.assertEqual([i["id"] for i in found.json()["items"]], [created["id"]])

    def test_consumed_picture_race_returns_committed_event(self) -> None:
        card = str(uuid.uuid4())
        upload = str(uuid.uuid4())
        staged = self._post(
            self.service,
            {
                "picture_chunk": {
                    "upload_id": upload,
                    "chunk_index": 0,
                    "chunk_count": 1,
                    "content_type": TEST_PICTURE_PAYLOAD["content_type"],
                    "chunk_base64": TEST_PICTURE_PAYLOAD["image_base64"],
                }
            },
        )
        self.assertEqual(staged.status_code, 200, staged.content)
        body = self._body(dataops_card_id=card, picture={"upload_id": upload})
        first = self._post(self.service, body)
        self.assertEqual(first.status_code, 201, first.content)
        counts = self._count()
        from events import admin_services

        real = admin_services._existing_card_event
        calls = {"n": 0}

        def stale(key: DataOpsCardKey) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else real(key)

        # Simulate the loser of a race which missed the event on its first
        # lookup but reads the upload after the winning transaction deleted it.
        with patch.object(admin_services, "_existing_card_event", stale):
            resp = self._post(self.service, body)
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["event"]["id"], first.json()["event"]["id"])
        self.assertEqual(self._count(), counts)

    def test_replay_preserves_published_url_and_reports_current_event(self) -> None:
        card = str(uuid.uuid4())
        body = self._body(dataops_card_id=card, publish=True)
        created = self._post(self.service_list, body)
        self.assertEqual(created.status_code, 201, created.content)
        original = created.json()["event"]
        self.assertTrue(original["public_url"].endswith(original["public_path"]))
        updated = self.client.patch(
            f"{URL}/{original['id']}",
            data=json.dumps({"title": "Synthetic Edit"}),
            content_type="application/json",
            headers=self.service_list,
        )
        self.assertEqual(updated.status_code, 200, updated.content)
        replay = self._post(self.service_list, body)
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertEqual(replay.json()["event"]["title"], "Synthetic Edit")
        self.assertEqual(replay.json()["event"]["public_url"], original["public_url"])

    def test_merged_identity_is_not_resurrected(self) -> None:
        from content.models import EventMergedIdentity

        card = str(uuid.uuid4())
        survivor = self._post(self.service, self._body()).json()["event"]
        cid = uuid.uuid5(DATAOPS_CARD_EVENT_NAMESPACE, card)
        EventMergedIdentity.objects.create(
            event=Event.objects.get(content_id=survivor["id"]),
            merged_row_id=999999,
            content_id=cid,
            slug="retired",
        )
        counts = self._count()
        resp = self._post(self.service, self._body(dataops_card_id=card))
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(self._count(), counts)

        # Simulate the initial check preceding a concurrent merge transaction.
        from events import admin_services

        real = admin_services._refuse_retired_card_identity
        calls = 0

        def stale_first_read(content_id: uuid.UUID) -> None:
            nonlocal calls
            calls += 1
            if calls > 1:
                real(content_id)

        with patch.object(admin_services, "_refuse_retired_card_identity", stale_first_read):
            resp = self._post(self.service, self._body(dataops_card_id=card))
        self.assertEqual(resp.status_code, 409, resp.content)
        self.assertEqual(resp.json()["error"]["code"], "dataops_card_identity_retired")
        self.assertEqual(calls, 2)
        self.assertEqual(self._count(), counts)
