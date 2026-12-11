"""Site-wide testimonials are written through ``site.testimonials.write``.

The Django admin that used to edit them is gone; the management API and its
Studio twin add or edit one homepage/tour testimonial per call, keyed on its
placement and name, and a replay with equal values writes nothing.
"""

import json
import uuid
from collections.abc import Mapping

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.development_owner import bootstrap_development_owner
from accounts.studio_roles import MANAGE_API_CREDENTIALS
from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from core.bootstrap import RuntimeEnvironment
from courses.models import Testimonial, TestimonialPlacement
from management_auth.models import APIPrincipal
from management_auth.services import issue_credential_once

QUOTE = "The course gave me talking points in every interview."


@override_settings(RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST)
class TestimonialSetApiTests(TestCase):
    url = "/api/v1/admin/testimonials/set"

    def setUp(self) -> None:
        Testimonial.objects.all().delete()
        bootstrap_development_owner(
            email="testimonials-owner@example.test",
            password="testimonials-owner-password-311",
            reset_password=False,
            allow_test=True,
        )
        human = APIPrincipal.objects.get(kind=APIPrincipal.Kind.HUMAN)
        human.permissions.add(
            Permission.objects.get(content_type__app_label="courses", codename="change_testimonial")
        )
        issued = issue_credential_once(
            actor_principal=human,
            target_principal_id=human.id,
            name="Testimonials actor",
            scopes=("site.testimonials.write",),
            idempotency_key="testimonials-actor",
            actor_permission=MANAGE_API_CREDENTIALS,
            created_by=human.user,
        )
        self.bearer = f"Bearer {issued.response['token']}"
        Testimonial.objects.create(
            placement=TestimonialPlacement.HOMEPAGE,
            name="Existing Member",
            attribution="Data Engineer",
            quote="An earlier quote.",
            position=4,
            published=True,
        )

    def _set(self, payload: Mapping[str, object], bearer: str | None = None):  # type: ignore[no-untyped-def]
        return self.client.post(
            self.url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
            HTTP_AUTHORIZATION=bearer or self.bearer,
        )

    def test_adds_a_homepage_testimonial_that_renders_and_replays_cleanly(self) -> None:
        payload = {"name": "New Member", "attribution": "AI Solution Engineer", "quote": QUOTE}
        first = self._set(payload)
        self.assertEqual(first.status_code, 200, first.content)
        body = first.json()
        self.assertTrue(body["created"])
        self.assertTrue(body["changed"])
        self.assertEqual(body["testimonial"]["placement"], "homepage")
        self.assertEqual(body["testimonial"]["position"], 5)
        self.assertTrue(body["testimonial"]["published"])

        replay = self._set(payload)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertFalse(replay.json()["created"])
        self.assertFalse(replay.json()["changed"])
        self.assertEqual(Testimonial.objects.filter(name="New Member").count(), 1)

        home = self.client.get(reverse("home"))
        self.assertContains(home, QUOTE)
        self.assertContains(home, "AI Solution Engineer")

    def test_edits_only_the_fields_sent(self) -> None:
        response = self._set({"name": "Existing Member", "published": False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["changed"])
        row = Testimonial.objects.get(name="Existing Member")
        self.assertFalse(row.published)
        self.assertEqual(row.quote, "An earlier quote.")
        self.assertEqual(row.position, 4)

    def test_unpublishing_removes_the_quote_from_the_homepage(self) -> None:
        payload = {"name": "New Member", "attribution": "AI Solution Engineer", "quote": QUOTE}
        self.assertEqual(self._set(payload).status_code, 200)
        self.assertContains(self.client.get(reverse("home")), QUOTE)

        hidden = self._set({"name": "New Member", "published": False})
        self.assertEqual(hidden.status_code, 200, hidden.content)
        self.assertTrue(hidden.json()["changed"])
        self.assertNotContains(self.client.get(reverse("home")), QUOTE)

    def test_refuses_bad_input(self) -> None:
        cases = (
            ({"name": "X", "quote": "Q", "course": "data-engineering-zoomcamp"}, "unknown_fields"),
            ({"name": "X", "quote": "Q", "placement": "course"}, "invalid_placement"),
            ({"quote": "Q"}, "invalid_name"),
            ({"name": "Nobody Yet"}, "invalid_quote"),
            ({"name": "X", "quote": "Q", "position": -1}, "invalid_position"),
            (
                {"name": "X", "quote": "Q", "portrait_asset_key": "https://evil.example/a.jpg"},
                "invalid_testimonial",
            ),
        )
        for payload, code in cases:
            with self.subTest(code=code):
                response = self._set(payload)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["error"]["code"], code)
        self.assertEqual(Testimonial.objects.count(), 1)

    def test_a_token_without_the_scope_is_refused(self) -> None:
        response = self._set({"name": "X", "quote": "Q"}, bearer="Bearer nope")
        self.assertIn(response.status_code, (401, 403))
        self.assertEqual(Testimonial.objects.count(), 1)


class TestimonialSetStudioTests(TestCase):
    def _post(self, client, payload: Mapping[str, object]):  # type: ignore[no-untyped-def]
        return client.post(
            reverse("studio:testimonial-set"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_a_content_operator_adds_a_tour_testimonial(self) -> None:
        client = authenticated_studio_client(
            make_studio_user(username="content-op", roles=("content_operator",))
        )
        response = self._post(client, {"placement": "tour", "name": "Tour Member", "quote": QUOTE})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(
            Testimonial.objects.filter(
                placement=TestimonialPlacement.TOUR, name="Tour Member"
            ).exists()
        )

    def test_a_studio_user_without_the_permission_is_refused(self) -> None:
        client = authenticated_studio_client(
            make_studio_user(username="support-op", roles=("support_operator",))
        )
        response = self._post(client, {"name": "Someone", "quote": QUOTE})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Testimonial.objects.filter(name="Someone").exists())
