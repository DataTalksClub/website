"""Intake 25a12406: the participant room's rendered contract.

The old DataQnA density on the site's shell: the heading is the room's own
series/course/event title — never a generic "Series Q&A" label, a duplicate
event link or a stale event date — the trail names only the parent listing,
an open room renders no status label at all while closed stays an obvious
pill, the sort is the visible Popular / Recent link switch, the hosts'
compact corner links render only for authorized hosts, and the composer
keeps its accessible contract.
"""

from __future__ import annotations

from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from accounts.studio_sessions import create_staff_session
from accounts.studio_test_support import make_studio_user
from event_qna import services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE


class EventQnaPublicRoomUiTests(TestCase):
    def setUp(self) -> None:
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Public room ui test event",
            source_repository="DataTalksClub/events",
            source_revision="u" * 40,
            source_key="public-room-ui-test",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.page_url = reverse(
            "public-event-qna",
            kwargs={"event_id": self.event.public_id, "slug": self.event.slug},
        )

    def _page(self, client: Client | None = None) -> str:
        page = (client or Client()).get(self.page_url)
        self.assertEqual(page.status_code, 200)
        return page.content.decode()

    def test_heading_is_the_room_title_without_the_old_clutter(self) -> None:
        html = self._page()
        self.assertIn(f'<h1 class="qna-title">{self.event.title}</h1>', html)
        self.assertNotIn("Series Q&amp;A", html)
        self.assertNotIn("Course Q&amp;A</h1>", html)
        self.assertNotIn("qna-event-date", html)
        self.assertNotIn('class="qna-event"', html)
        # The trail names only the parent listing; the heading already
        # carries the title, so no crumb repeats it (owner, 2026-12-16).
        self.assertIn('href="/events"', html)
        self.assertNotIn(f'href="/events/{self.event.public_id}/{self.event.slug}"', html)
        self.assertNotIn("qna-desc", html)

    def test_open_room_stays_quiet(self) -> None:
        html = self._page()
        # No "Live Q&A" label at all, and the lifecycle pill hidden: an open
        # room needs no announcement.
        self.assertNotIn("Live Q&amp;A", html)
        self.assertNotIn("qna-live-chip", html)
        banner = html.split('id="qna-banner"', 1)[1].split("</p>", 1)[0]
        self.assertIn("hidden", banner)

    def test_closed_room_keeps_an_obvious_pill(self) -> None:
        services.transition_session(self.event.content_id, EventQnaSession.State.CLOSED)
        html = self._page()
        self.assertNotIn("qna-live-chip", html)
        banner = html.split('id="qna-banner"', 1)[1].split("</p>", 1)[0]
        self.assertNotIn("hidden", banner)
        self.assertIn('data-state="closed"', banner)

    def test_sort_is_the_visible_link_switch(self) -> None:
        html = self._page()
        # The old room's visible switch replaces the select: two real links
        # whose hrefs carry the URL sort, the configured default marked
        # current.
        self.assertNotIn("<select", html)
        self.assertIn('href="?sort=popular"', html)
        self.assertIn('href="?sort=recent"', html)
        self.assertIn('data-sort="popular"', html)
        self.assertIn('data-sort="recent"', html)
        popular = html.split('data-sort="popular"', 1)[1].split(">", 1)[0]
        self.assertIn("aria-current", popular)
        recent = html.split('data-sort="recent"', 1)[1].split(">", 1)[0]
        self.assertNotIn("aria-current", recent)

    def test_composer_keeps_its_accessible_contract(self) -> None:
        html = self._page()
        self.assertIn('for="qna-text"', html)
        self.assertIn(">Your question</label>", html)
        self.assertIn(">Your name (optional)</label>", html)
        self.assertIn('name="author_name"', html)
        self.assertIn('placeholder="Your name (optional)"', html)
        self.assertIn(">Send</button>", html)
        self.assertNotIn("Submit question", html)

    def test_no_question_name_field_when_names_disallowed(self) -> None:
        session = EventQnaSession.objects.get(event=self.event)
        session.allow_names = False
        session.save(update_fields=["allow_names"])
        html = self._page()
        self.assertNotIn('name="author_name"', html)
        self.assertNotIn(">Your name", html)

    def test_host_corner_links_render_for_staff_only(self) -> None:
        self.assertNotIn("qna-host-corner", self._page())

        user = make_studio_user(username="room-operator", roles=("site_admin",))
        client = Client()
        client.force_login(user)
        store = client.session
        request = RequestFactory().get("/")
        request.session = store
        create_staff_session(user=user, request=request)
        store.save()

        html = self._page(client)
        self.assertIn('aria-label="Q&amp;A management"', html)
        self.assertIn(">Studio</span>", html)
        self.assertIn(">Present</span>", html)
        self.assertNotIn('class="qna-host-actions"', html)
