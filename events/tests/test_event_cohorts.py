"""Events in a course cohort: the cohort chip and the shared Q&A room.

Covers ``events.cohorts`` (link, host, which room an event's Q&A link opens)
and the public surfaces that read it: the event page, the ``/events`` card and
the Q&A page's redirect into the shared room.
"""

from __future__ import annotations

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
from event_qna import qr
from event_qna import services as qna_services
from event_qna.models import EventQnaRateLimit, EventQnaSession
from event_qna.security import new_participant
from event_registrants.models import EventCohort
from events.cohorts import (
    UnknownEventCohort,
    cohort_entry,
    parse_cohort_ref,
    public_qna_link,
    set_event_cohort,
    shared_room_redirect,
)
from events.tests.cohort_fixtures import CohortFixture, make_event


class CohortLinkTests(CohortFixture):
    def test_cohort_ref_parses_both_spellings(self) -> None:
        self.assertEqual(parse_cohort_ref("de-zoomcamp/2027"), ("de-zoomcamp", "2027"))
        self.assertEqual(parse_cohort_ref("/courses/de-zoomcamp/2027"), ("de-zoomcamp", "2027"))
        for bad in ("de-zoomcamp", "de-zoomcamp/", "/2027", "a/b/c"):
            with self.subTest(bad=bad), self.assertRaises(UnknownEventCohort):
                parse_cohort_ref(bad)

    def test_link_unlink_and_the_entry_shape(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027")
        self.assertEqual(
            cohort_entry(self.first),
            {
                "ref": "de-zoomcamp/2027",
                "course_slug": "de-zoomcamp",
                "identifier": "2027",
                "title": "Data Engineering Zoomcamp 2027",
                "path": "/courses/de-zoomcamp/2027",
                "hosts_qna": False,
            },
        )
        set_event_cohort(self.first, "")
        self.assertIsNone(cohort_entry(self.first))
        self.assertFalse(EventCohort.objects.exists())

    def test_unknown_cohort_writes_nothing(self) -> None:
        with self.assertRaises(UnknownEventCohort):
            set_event_cohort(self.first, "de-zoomcamp/1999")
        self.assertFalse(EventCohort.objects.exists())

    def test_one_qna_host_per_cohort_moves_with_the_flag(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027", hosts_qna=True)
        set_event_cohort(self.second, "de-zoomcamp/2027", hosts_qna=True)
        hosts = EventCohort.objects.filter(hosts_cohort_qna=True)
        self.assertEqual([link.event_id for link in hosts], [self.second.pk])
        # Moving to another cohort drops the host flag unless asked again.
        set_event_cohort(self.second, "de-zoomcamp/2026")
        self.assertFalse(EventCohort.objects.filter(hosts_cohort_qna=True).exists())

    def test_hosting_requires_a_cohort(self) -> None:
        with self.assertRaises(UnknownEventCohort):
            set_event_cohort(self.first, None, hosts_qna=True)


class QnaLinkTests(CohortFixture):
    def test_new_events_have_an_open_room_and_link_their_own(self) -> None:
        session = EventQnaSession.objects.get(event=self.first)
        self.assertEqual(session.state, EventQnaSession.State.OPEN)
        link = public_qna_link(self.first)
        assert link is not None
        self.assertEqual(link.path, f"/events/{self.first.public_id}/{self.first.slug}/qna/")
        self.assertFalse(link.shared)

    def test_a_past_event_links_its_room_only_when_it_holds_questions(self) -> None:
        past = make_event("Past Webinar", days=-3)
        self.assertIsNone(public_qna_link(past))
        participant, _token = new_participant()
        qna_services.submit_question(
            past.content_id, text="Late question?", participant=participant
        )
        self.assertIsNotNone(public_qna_link(past))

    def test_a_draft_room_is_never_linked(self) -> None:
        EventQnaSession.objects.filter(event=self.first).update(state="draft")
        self.assertIsNone(public_qna_link(self.first))

    def test_cohort_events_share_the_host_room(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027", hosts_qna=True)
        set_event_cohort(self.second, "de-zoomcamp/2027")
        host_path = f"/events/{self.first.public_id}/{self.first.slug}/qna/"
        for event in (self.first, self.second):
            with self.subTest(event=event.title):
                link = public_qna_link(event)
                assert link is not None
                self.assertEqual(link.path, host_path)
                self.assertTrue(link.shared)
                self.assertEqual(link.cohort_title, "Data Engineering Zoomcamp 2027")
        self.assertEqual(shared_room_redirect(self.second), host_path)
        self.assertIsNone(shared_room_redirect(self.first))

    def test_a_cohort_without_a_host_uses_its_series_room(self) -> None:
        set_event_cohort(self.second, "de-zoomcamp/2027")
        link = public_qna_link(self.second)
        assert link is not None
        self.assertTrue(link.shared)
        self.assertTrue(link.path.startswith("/events/series/qna/"))

    def test_an_archived_host_room_is_unavailable_for_the_series(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027", hosts_qna=True)
        set_event_cohort(self.second, "de-zoomcamp/2027")
        EventQnaSession.objects.filter(event=self.first).update(state="archived")
        self.assertIsNone(public_qna_link(self.second))
        self.assertIsNone(shared_room_redirect(self.second))


class PublicSurfaceTests(CohortFixture):
    def _sign_in_as_registered_attendee(self, event) -> None:
        """An upcoming event shows its Q&A link only to a confirmed registrant.

        Owner, 2026-12-11 (``content/tests/test_event_register_form.py``): an
        upcoming event gates its Q&A to registered attendees, so the link is
        read the way an attendee sees it.
        """

        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model

        member = get_user_model().objects.create_user(
            username="cohort-attendee", email="cohort-attendee@example.invalid"
        )
        EventRegistration.objects.create(
            event=event,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        self.client.force_login(member)

    def test_event_page_shows_the_chip_and_the_shared_qna_link(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027", hosts_qna=True)
        set_event_cohort(self.second, "de-zoomcamp/2027")
        self._sign_in_as_registered_attendee(self.second)
        response = self.client.get(f"/events/{self.second.public_id}/{self.second.slug}")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('data-testid="event-cohort-chip"', body)
        self.assertIn('href="/courses/de-zoomcamp/2027"', body)
        self.assertIn("<strong>Course Q&amp;A</strong>", body)
        self.assertIn(f'href="/events/{self.first.public_id}/{self.first.slug}/qna/"', body)
        self.assertIn("One room for every event of this course", body)
        self.assertNotIn("qna.dtcdev.click", body)

    def test_event_page_without_cohort_links_its_own_room(self) -> None:
        self._sign_in_as_registered_attendee(self.first)
        response = self.client.get(f"/events/{self.first.public_id}/{self.first.slug}")
        body = response.content.decode()
        self.assertNotIn('data-testid="event-cohort-chip"', body)
        self.assertIn(f'href="/events/{self.first.public_id}/{self.first.slug}/qna/"', body)
        self.assertNotIn("<strong>Course Q&amp;A</strong>", body)

    def test_events_card_carries_the_cohort_chip(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027")
        body = self.client.get("/events").content.decode()
        self.assertIn('class="event-item-cohort"', body)
        self.assertIn('href="/courses/de-zoomcamp/2027"', body)

    def test_a_non_host_qna_page_redirects_into_the_shared_room(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2027", hosts_qna=True)
        set_event_cohort(self.second, "de-zoomcamp/2027")
        response = self.client.get(f"/events/{self.second.public_id}/{self.second.slug}/qna/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"/events/{self.first.public_id}/{self.first.slug}/qna/"
        )
        self.assertIn("no-store", response["Cache-Control"])
        host = self.client.get(response["Location"])
        self.assertEqual(host.status_code, 200)
        host_body = host.content.decode()
        self.assertIn('<h1 class="qna-title">Data Engineering Zoomcamp 2027</h1>', host_body)
        self.assertNotIn('<h1 class="qna-title">Course Q&amp;A</h1>', host_body)


class QnaReadBudgetTests(CohortFixture):
    def test_public_board_and_qr_read_the_event_and_room_once(self) -> None:
        # 36628289 rides the own Q&A session on the event row, so a
        # standalone room resolves in memory via _preloaded_standalone_room
        # with no separate session read: one event FROM, zero session FROM,
        # with the session JOINed into that single event read.
        path = f"/events/{self.first.public_id}/{self.first.slug}/qna/"
        event_table = self.first._meta.db_table
        session_table = EventQnaSession._meta.db_table
        for suffix in ("", "qr.svg", "qr.png"):
            with self.subTest(suffix=suffix), CaptureQueriesContext(connection) as queries:
                response = self.client.get(path + suffix)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
            statements = [query["sql"] for query in queries.captured_queries]
            self.assertTrue(all(sql.startswith("SELECT ") for sql in statements))
            self.assertFalse(any(EventQnaRateLimit._meta.db_table in sql for sql in statements))
            self.assertEqual(sum(f'FROM "{event_table}"' in sql for sql in statements), 1)
            self.assertEqual(sum(f'FROM "{session_table}"' in sql for sql in statements), 0)
            event_sql = next(sql for sql in statements if f'FROM "{event_table}"' in sql)
            self.assertIn(session_table, event_sql)

    @patch("event_qna.views._PUBLIC_RATE_LIMIT", 1)
    @patch("event_qna.views.time", return_value=3_000_001)
    def test_board_and_api_share_the_public_ip_budget(self, _time) -> None:
        path = f"/events/{self.first.public_id}/{self.first.slug}/qna/"
        self.assertEqual(self.client.get(path, REMOTE_ADDR="192.0.2.42").status_code, 200)
        with self.assertNumQueries(0):
            refused = self.client.get(path + "api/questions/", REMOTE_ADDR="192.0.2.42")
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused["Retry-After"], "299")
        self.assertEqual(self.client.get(path, REMOTE_ADDR="192.0.2.43").status_code, 200)

    def test_qr_reuses_image_work_and_checks_room_state_on_every_request(self) -> None:
        path = f"/events/{self.first.public_id}/{self.first.slug}/qna/qr.png"
        qr.png.cache_clear()
        with patch("event_qna.qr.zlib.compress", wraps=qr.zlib.compress) as compress:
            first = self.client.get(path)
            second = self.client.get(path)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(second.content, first.content)
            compress.assert_called_once()

        EventQnaSession.objects.filter(event=self.first).update(
            state=EventQnaSession.State.ARCHIVED
        )
        self.assertEqual(self.client.get(path).status_code, 410)
