from __future__ import annotations

from io import BytesIO
from urllib.parse import urlsplit

from community_base.events.models import Event, EventSeries
from community_base.kernel.access import LEVEL_REGISTERED
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from event_qna import security, services
from event_qna.models import EventQnaSession
from events.cohorts import attendee_qna_link, public_qna_link, set_event_cohort
from events.identity import canonical_detail_path
from events.qna_links import render_native_qna_links
from events.series_admin_services import (
    attach_event_to_series_admin,
    detach_event_from_series_admin,
)
from events.tests.cohort_fixtures import make_event
from test_support.course_catalog import make_cohort, make_family
from test_support.event_pictures import TEST_EVENT_DESCRIPTION


class SeriesRoomTests(TestCase):
    def setUp(self) -> None:
        self.series = EventSeries.objects.create(name="Synthetic Media Series", cadence="none")
        self.first = make_event("Synthetic Media Series Kickoff")
        self.second = make_event("Synthetic Media Series Workshop", days=9)
        self.attach(self.first)
        self.attach(self.second)
        self.room = EventQnaSession.objects.get(series=self.series)

    def attach(self, event) -> None:
        attach_event_to_series_admin({"event": str(event.content_id)}, series_ref=self.series.pk)
        event.refresh_from_db()

    def test_cold_conditional_series_read_then_zero_sql_across_participants(self) -> None:
        from event_qna.tests.test_qna_questions_standby import _app_sql, standby_routing

        cache.clear()
        path = f"{services.event_qna_path(self.first)}/api/questions/"
        viewers = [self.client_class() for _ in range(3)]
        validators = []
        for viewer in viewers:
            _, token = security.new_participant()
            viewer.cookies[security.PARTICIPANT_COOKIE] = token
            validators.append(viewer.get(path)["ETag"])
        self.assertEqual(len(set(validators)), len(viewers))
        cache.clear()
        for index, (viewer, validator) in enumerate(zip(viewers, validators, strict=True)):
            with standby_routing() as (primary, replica):
                response = viewer.get(path, {"known_etag": validator})
            self.assertEqual(response.status_code, 304)
            self.assertEqual(response["ETag"], validator)
            self.assertEqual(_app_sql(primary), [])
            self.assertEqual(len(_app_sql(replica)), 1 if index == 0 else 0)

    def test_conditional_series_poll_respects_curated_host_on_another_event(self) -> None:
        family = make_family("synthetic-poll-host", "Synthetic Poll Host")
        make_cohort(family, 2027)
        set_event_cohort(self.first, f"{family.slug}/2027", hosts_qna=True)
        participant, _ = security.new_participant()
        services.submit_question(self.first.pk, text="Curated", participant=participant)
        cache.clear()
        path = f"{services.event_qna_path(self.second)}/api/questions/"
        response = self.client.get(path, {"known_etag": "older"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["text"] for item in response.json()["items"]], ["Curated"])

    def test_share_codes_have_a_light_quiet_zone_and_valid_raster_pixels(self) -> None:
        path = services.event_qna_path(self.first)
        svg = self.client.get(f"{path}/qr.svg")
        self.assertContains(svg, 'fill="#fff"')
        self.assertContains(svg, 'fill="#000"')
        png = self.client.get(f"{path}/qr.png")
        self.assertEqual(png.status_code, 200)
        with Image.open(BytesIO(png.content)) as code:
            code.load()
            self.assertEqual(code.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(code.getextrema(), ((0, 255), (0, 255), (0, 255)))

    def test_attendee_studio_and_presenter_share_questions_votes_and_canonical_link(self) -> None:
        first = public_qna_link(self.first)
        second = public_qna_link(self.second)
        assert first is not None
        self.assertEqual(second, first)
        self.assertTrue(first.shared)
        canonical = self.client.get(first.path, follow=True)
        self.assertEqual(canonical.status_code, 200)
        self.assertContains(canonical, self.first.title)

        first_base = services.event_qna_path(self.first)
        second_base = services.event_qna_path(self.second)
        result = self.client.post(f"{first_base}/", {"text": "How does the native room work?"})
        self.assertEqual(result.status_code, 303)
        questions = self.client.get(f"{second_base}/api/questions/").json()["items"]
        self.assertEqual([item["text"] for item in questions], ["How does the native room work?"])
        question_id = self.room.questions.get().question_id
        vote = self.client_class().post(f"{second_base}/api/questions/{question_id}/vote/")
        self.assertEqual(vote.json()["score"], 2)
        user = make_studio_user(username="series-qna-operator", roles=("event_operator",))
        studio = authenticated_studio_client(user)
        studio_url = reverse("studio:event-qna-detail", args=[self.second.pk])
        response = studio.get(studio_url)
        self.assertContains(response, first.path)
        self.assertContains(response, "How does the native room work?")
        self.assertContains(studio.get(f"{second_base}/present/"), first.path)
        response = studio.post(
            reverse("studio:event-qna-moderate", args=[self.second.pk, question_id]),
            {
                "session_id": str(self.room.pk),
                "revision": response.context["qna"]["revision"],
                "idempotency_key": "series-moderation",
                "action": "answer",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.room.questions.get().status, "answered")
        attendee_url = canonical_detail_path(self.second)
        self.assertContains(studio.get(attendee_url), "Open in Studio")
        self.assertNotContains(self.client.get(attendee_url), "Open in Studio")

    def test_studio_switches_to_a_separate_room_and_back_without_deleting_it(self) -> None:
        user = make_studio_user(username="series-qna-scope", roles=("event_operator",))
        studio = authenticated_studio_client(user)
        detail = reverse("studio:event-qna-detail", args=[self.second.pk])
        update = reverse("studio:event-qna-update", args=[self.second.pk])
        displayed = studio.get(detail).context["qna"]
        response = studio.post(
            update,
            {
                "session_id": displayed["session_id"],
                "revision": displayed["revision"],
                "idempotency_key": "make-separate",
                "room_scope": "separate",
            },
        )
        self.assertEqual(response.status_code, 302)
        own = EventQnaSession.objects.get(event=self.second)
        self.assertTrue(own.is_event_override)
        shared_link = public_qna_link(self.first)
        separate_link = public_qna_link(self.second)
        self.assertNotEqual(separate_link, shared_link)
        stale = studio.post(
            update,
            {
                "session_id": displayed["session_id"],
                "revision": displayed["revision"],
                "idempotency_key": "stale-update",
                "state": "closed",
            },
        )
        self.assertEqual(stale.status_code, 409)
        participant, _token = security.new_participant()
        services.submit_question(self.second.pk, text="Separate question", participant=participant)
        own.refresh_from_db()
        response = studio.post(
            update,
            {
                "session_id": str(own.pk),
                "revision": own.revision,
                "idempotency_key": "use-series-again",
                "room_scope": "series",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(public_qna_link(self.second), shared_link)
        self.assertEqual(own.questions.get().text, "Separate question")

    def test_attach_existing_room_keeps_its_content_and_default_room_survives_detach(self) -> None:
        historical = make_event("Synthetic previously standalone event")
        existing = EventQnaSession.objects.get(event=historical)
        participant, _token = security.new_participant()
        services.submit_question(historical.pk, text="Original question", participant=participant)
        self.attach(historical)
        self.assertEqual(services.qna_session_for(historical).pk, existing.pk)
        link = public_qna_link(self.first)
        assert link is not None
        services.submit_question(self.first.pk, text="Shared question", participant=participant)
        detach_event_from_series_admin(
            {"event": str(self.first.content_id)}, series_ref=self.series.pk
        )
        self.first.refresh_from_db()
        self.assertEqual(public_qna_link(self.second), link)
        response = self.client.get(link.path, follow=True)
        self.assertContains(response, self.second.title)
        self.assertEqual(self.room.questions.get().text, "Shared question")

    def test_existing_attachment_repairs_series_created_by_an_old_replica(self) -> None:
        legacy = EventSeries.objects.bulk_create(
            [EventSeries(name="Synthetic old rollout series", slug="old-rollout", cadence="none")]
        )[0]
        event = make_event("Synthetic assembly logged by the old replica")
        Event.objects.filter(pk=event.pk).update(event_series_id=legacy.pk, series_position=1)
        event.refresh_from_db()
        self.assertIsNone(public_qna_link(event))
        self.assertEqual(self.client.get(f"{services.event_qna_path(event)}/").status_code, 404)
        self.assertFalse(EventQnaSession.objects.filter(series=legacy).exists())
        attach_event_to_series_admin({"event": str(event.content_id)}, series_ref=legacy.pk)
        self.assertIsNotNone(public_qna_link(event))
        self.assertEqual(self.client.get(f"{services.event_qna_path(event)}/").status_code, 200)

    def test_an_additional_curated_host_keeps_its_room_and_does_not_replace_the_default(
        self,
    ) -> None:
        family = make_family("synthetic-curated-series", "Synthetic Curated Series")
        make_cohort(family, 2027)
        make_cohort(family, 2028)
        set_event_cohort(self.first, f"{family.slug}/2027", hosts_qna=True)
        set_event_cohort(self.second, f"{family.slug}/2028", hosts_qna=True)
        third = make_event("Synthetic additional occurrence")
        self.attach(third)
        first_room = EventQnaSession.objects.get(event=self.first)
        second_room = EventQnaSession.objects.get(event=self.second)
        self.assertEqual(services.qna_session_for(third).pk, first_room.pk)
        self.assertEqual(services.qna_session_for(self.second).pk, second_room.pk)
        self.assertTrue(second_room.is_event_override)
        self.assertNotEqual(public_qna_link(self.first), public_qna_link(self.second))

    def test_detached_course_member_can_still_attend_its_curated_room(self) -> None:
        family = make_family("synthetic-linked-room", "Synthetic Linked Room")
        make_cohort(family, 2027)
        cohort_ref = f"{family.slug}/2027"
        set_event_cohort(self.first, cohort_ref, hosts_qna=True)
        set_event_cohort(self.second, cohort_ref)
        detach_event_from_series_admin(
            {"event": str(self.second.content_id)}, series_ref=self.series.pk
        )
        self.second.refresh_from_db()
        self.assertIsNone(self.second.event_series_id)
        self.assertEqual(public_qna_link(self.first), public_qna_link(self.second))
        services.transition_session(self.first.pk, EventQnaSession.State.ARCHIVED)
        link = public_qna_link(self.second)
        assert link is not None
        self.assertEqual(link.path, f"{services.event_qna_path(self.second)}/")
        self.assertFalse(link.shared)

    def test_restricted_occurrence_and_wrong_slug_cannot_reveal_shared_room(self) -> None:
        self.first.required_level = LEVEL_REGISTERED
        self.first.save(update_fields=("required_level",))
        self.assertIsNone(public_qna_link(self.first))
        allowed_user = make_studio_user(username="series-qna-reader", roles=())
        self.assertEqual(
            attendee_qna_link(self.first, user=allowed_user), public_qna_link(self.second)
        )
        base = services.event_qna_path(self.first)
        for path in (f"{base}/", f"{base}/api/questions/", f"{base}/qr.svg", f"{base}/present/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, self.first.title, status_code=404)
        wrong_path = f"/events/{self.first.public_id}/incorrect-slug/qna/"
        self.assertEqual(self.client.get(wrong_path).status_code, 404)
        canonical = public_qna_link(self.second)
        assert canonical is not None
        self.assertEqual(
            self.client.get(canonical.path)["Location"], f"{services.event_qna_path(self.second)}/"
        )

    def test_rewrites_retired_display_href_only_and_keeps_stored_description(self) -> None:
        event = make_event(
            "Synthetic event with an old Q&A link",
            description=(
                f"{TEST_EVENT_DESCRIPTION}\n\n"
                "Bring your questions to [the Q&A](https://qna.dtcdev.click/r/classroom). "
                "Read the [notes](https://example.com/lesson) beforehand."
            ),
            fields={
                "description_html": (
                    '<p>Bring your questions to <a href="https://qna.dtcdev.click/r/classroom">'
                    'the Q&amp;A</a>. Read the <a href="https://example.com/lesson">notes</a>'
                    " beforehand.</p>"
                )
            },
        )
        self.attach(event)
        link = public_qna_link(event)
        assert link is not None
        response = self.client.get(canonical_detail_path(event))
        self.assertContains(response, f'href="{link.path}">the Q&amp;A</a>')
        self.assertContains(response, "https://example.com/lesson")
        self.assertNotContains(response, "qna.dtcdev.click")
        event.refresh_from_db()
        self.assertIn("qna.dtcdev.click", event.description)
        self.assertEqual(urlsplit(services.event_qna_share_url(event)).path, link.path)

    def test_retired_urls_in_unrelated_attributes_do_not_change(self) -> None:
        unrelated = (
            '<a href="https://example.com/archive?source=https://qna.dtcdev.click/r/classroom" '
            'title="Original archive > reference">Archive notes</a>'
        )
        original = (
            '<p>Use <a href="https://qna.dtcdev.click/r/classroom">the room</a> '
            f"or read {unrelated}. The old address was https://qna.dtcdev.click/r/classroom</p>"
        )
        rendered = render_native_qna_links(original, native_path="/native/qna/")
        self.assertIn(unrelated, rendered)
        self.assertIn('<a href="/native/qna/">the room</a>', rendered)
        self.assertIn("The old address was on-site Q&amp;A", rendered)
