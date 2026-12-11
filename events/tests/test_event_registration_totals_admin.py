"""Event registration totals through the management API."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from community_base.events.models import Event
from community_base.events.models import EventRegistration as NativeRegistration
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from event_registrants.models import EventOperatorConfig, EventRegistrantIdentity
from event_registrants.models import EventRegistration as ProviderRegistration
from events.pictures import banner_object_key_for
from events.registration_totals_admin import (
    EventRegistrationTotalsError,
    event_registration_totals,
)
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.event_pictures import TEST_EVENT_PICTURE

User = get_user_model()

STARTS_AT = datetime(2026, 8, 22, tzinfo=ZoneInfo("Europe/Berlin"))
SCOPES = ["events.registrations.totals"]


def _event(index: int, **overrides) -> Event:
    values: dict = {
        "content_id": uuid.uuid4(),
        "public_id": 97_000 + index,
        "title": f"Registration totals event {index}",
        "slug": f"registration-totals-event-{index}",
        "status": "upcoming",
        "start_datetime": STARTS_AT + timedelta(hours=index),
        "kind": "standard",
        "tags": ["dtc-type:webinar"],
    }
    values.update(overrides)
    event = Event.objects.create(**values)
    object_key, sha256_hex, size_bytes = banner_object_key_for(event, TEST_EVENT_PICTURE)
    EventOperatorConfig.objects.create(
        event=event,
        banner_object_key=object_key,
        banner_sha256=sha256_hex,
        banner_size_bytes=size_bytes,
        banner_content_type=TEST_EVENT_PICTURE.content_type,
    )
    return event


def _provider(event: Event, email: str, *, provider: str = "luma", status: str = "approved"):
    identity, _ = EventRegistrantIdentity.objects.get_or_create(normalized_email=email)
    return ProviderRegistration.objects.create(
        event=event, identity=identity, provider=provider, status=status
    )


def _native(event: Event, email: str, *, status: str = "confirmed"):
    return NativeRegistration.objects.create(
        event=event,
        original_email=email,
        normalized_email=email.lower(),
        status=status,
    )


def _headers() -> dict[str, str]:
    staff = User.objects.create_user(
        username="event-totals-staff", email="event-totals-staff@example.com", is_staff=True
    )
    perms = Permission.objects.filter(
        content_type__app_label="event_registrants", codename__in=["view_event_admin"]
    )
    staff.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name="event-totals",
        identity_snapshot="event-totals",
        user=staff,
        created_by=staff,
    )
    principal.permissions.set(perms)
    generated = generate_token()
    APICredential.objects.create(
        principal=principal,
        name="event-totals-token",
        prefix=generated.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(generated.secret),
        scopes=SCOPES,
        expires_at=timezone.now() + timedelta(days=1),
        created_by=staff,
    )
    return {"Authorization": f"Bearer {generated.raw}"}


class EventRegistrationTotalsTests(TestCase):
    live: Event
    draft: Event
    quiet: Event
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.live = _event(0)
        cls.draft = _event(1, status="draft", public_id=None)
        cls.quiet = _event(2)
        # Live event: two eligible provider rows plus one ineligible luma row;
        # one Eventbrite attending row; natives overlap one provider email.
        _provider(cls.live, "luma-one@example.test")
        _provider(cls.live, "luma-two@example.test")
        _provider(cls.live, "luma-waitlisted@example.test", status="waitlisted")
        _provider(cls.live, "brite-one@example.test", provider="eventbrite", status="attending")
        _native(cls.live, "site-one@example.test")
        _native(cls.live, "luma-one@example.test")
        _native(cls.live, "attended-one@example.test", status="attended")
        _native(cls.live, "noshow-one@example.test", status="no_show")
        _native(cls.live, "pending-one@example.test", status="pending_verification")
        _native(cls.live, "cancelled-one@example.test", status="cancelled")
        _provider(cls.draft, "draft-one@example.test")
        cls.headers = _headers()

    def test_service_reuses_the_public_site_count_and_reports_raw_statuses(self) -> None:
        body = event_registration_totals({})
        by_id = {item["event_id"]: item for item in body["events"]}
        live = by_id[self.live.pk]
        self.assertEqual(live["public_id"], self.live.public_id)
        self.assertTrue(live["is_published"])
        # 3 eligible provider + 4 counted natives, minus the one overlap.
        self.assertEqual(live["site_count"], 3 + 4 - 1)
        self.assertEqual(live["provider"]["eligible"], 3)
        self.assertEqual(live["provider"]["total"], 4)
        self.assertEqual(live["provider"]["by_status"]["luma:waitlisted"], 1)
        self.assertEqual(live["native"]["counted"], 4)
        self.assertEqual(live["native"]["total"], 6)
        self.assertEqual(live["native"]["by_status"]["pending_verification"], 1)
        self.assertEqual(live["no_dedup_count"], 7)
        self.assertEqual(live["all_status_count"], 10)
        # The draft row keeps its raw counts but is not published.
        draft = by_id[self.draft.pk]
        self.assertFalse(draft["is_published"])
        self.assertEqual(draft["site_count"], 1)
        totals = body["totals"]
        self.assertEqual(totals["events"], Event.objects.count())
        self.assertEqual(totals["site_total"], sum(item["site_count"] for item in body["events"]))
        self.assertEqual(
            totals["no_dedup_total"], sum(item["no_dedup_count"] for item in body["events"])
        )
        self.assertEqual(
            totals["all_status_total"], sum(item["all_status_count"] for item in body["events"])
        )
        self.assertGreaterEqual(totals["site_total"], live["site_count"] + 1)

    def test_service_top_and_published_only(self) -> None:
        full = event_registration_totals({})
        top = event_registration_totals({"top": "1"})
        self.assertEqual(len(top["events"]), 1)
        best = max(full["events"], key=lambda item: (item["site_count"], item["public_id"] or 0))
        self.assertEqual(top["events"][0]["event_id"], best["event_id"])
        # Grand totals still cover every event, not just the top slice.
        self.assertEqual(top["totals"], full["totals"])
        published = event_registration_totals({"published_only": "true"})
        self.assertTrue(all(item["is_published"] for item in published["events"]))
        self.assertEqual(
            published["totals"]["events"],
            sum(1 for item in full["events"] if item["is_published"]),
        )
        live_ids = {self.live.pk, self.quiet.pk}
        self.assertTrue(live_ids <= {item["event_id"] for item in published["events"]})
        self.assertNotIn(self.draft.pk, {item["event_id"] for item in published["events"]})
        with self.assertRaises(EventRegistrationTotalsError):
            event_registration_totals({"top": "0"})

    def test_api_returns_totals_and_requires_scope(self) -> None:
        response = self.client.get(
            "/api/v1/admin/events/registrations/totals", headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["totals"]["events"], Event.objects.count())
        live = next(item for item in body["events"] if item["event_id"] == self.live.pk)
        self.assertEqual(live["site_count"], 6)
        top = self.client.get(
            "/api/v1/admin/events/registrations/totals",
            {"top": "1", "published_only": "true"},
            headers=self.headers,
        )
        self.assertEqual(top.status_code, 200, top.content)
        self.assertEqual(len(top.json()["events"]), 1)
        bad = self.client.get(
            "/api/v1/admin/events/registrations/totals", {"top": "nope"}, headers=self.headers
        )
        self.assertEqual(bad.status_code, 400)
        unauthenticated = self.client.get("/api/v1/admin/events/registrations/totals")
        self.assertEqual(unauthenticated.status_code, 401)
