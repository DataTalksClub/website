"""The presenter page renders the restored projector frame.

The original DataQnA presenter's frame is back: a QR-first join rail, one
hairline-ranked list card, a separate focus view, and a compact bottom
toolbar in the original order — progress, undo, spotlight, QR code, theme,
fullscreen. The presenter marks questions answered (server state) and undo
restores the last one; the original one-per-room pin is back as the other
row and spotlight action, and hide and remove are gone from the presenter.
The shared participant stylesheet keeps no presenter rules — the projector look
lives in its own file, loaded only on the presenter page.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from django.test import TestCase

from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from event_qna import services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE


class QnaPresentUiTests(TestCase):
    """The restored old-look presenter page."""

    def setUp(self) -> None:
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Presenter restore test event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"present-ui-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.client = authenticated_studio_client(
            make_studio_user(username="qna-present-ui", roles=("site_admin",))
        )

    def _page(self) -> str:
        response = self.client.get(f"{services.event_qna_path(self.event)}/present/")
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_toolbar_keeps_the_original_order(self) -> None:
        html = self._page()
        ids = [
            "qna-present-progress",
            "qna-present-undo",
            "qna-present-spot",
            "qna-present-qr",
            "qna-present-theme",
            "qna-present-full",
        ]
        positions = [html.index(f'id="{item}"') for item in ids]
        self.assertEqual(positions, sorted(positions))

    def test_rail_carries_qr_join_url_and_session_title(self) -> None:
        html = self._page()
        self.assertIn("Join at", html)
        self.assertIn('id="qna-present-join"', html)
        self.assertIn('id="qna-present-qr"', html)
        self.assertIn(self.event.title, html)
        self.assertIn("qna_present.css", html)

    def test_banner_is_a_hidden_state_carrier(self) -> None:
        """No visible pill: the owner struck the Open chip from the design."""

        html = self._page()
        self.assertIn('id="qna-banner"', html)
        self.assertIn('data-state="open"', html)
        self.assertIn("hidden", html)
        self.assertNotIn("qna-status-pill", html)

    def test_rows_and_stage_offer_pin_and_answered_not_hide_or_remove(self) -> None:
        """Pin and mark-answered are the actions; hide and remove never render."""

        html = self._page()
        self.assertIn('name="pin"', html)
        self.assertIn('name="answered"', html)
        self.assertNotIn('name="spotlight"', html)
        self.assertNotIn('name="hide"', html)
        self.assertNotIn('name="remove"', html)
        self.assertIn('id="qna-present-stage-pin"', html)
        self.assertIn('id="qna-present-stage-answered"', html)
        prev = html.index('id="qna-present-prev"')
        next_ = html.index('id="qna-present-next"')
        pin = html.index('id="qna-present-stage-pin"')
        answered = html.index('id="qna-present-stage-answered"')
        self.assertLess(prev, next_)
        self.assertLess(next_, pin)
        self.assertLess(pin, answered)

    def test_focus_view_starts_hidden(self) -> None:
        html = self._page()
        self.assertIn('<section id="qna-present-stage" class="qna-present-spotlight" hidden', html)
        self.assertIn('data-qna-mode="presentation"', html)

    def test_shared_stylesheet_keeps_no_presenter_rules(self) -> None:
        css = Path("event_qna/static/events/qna/qna.css").read_text()
        self.assertNotIn("data-qna-presenter", css)
        presenter_css = Path("event_qna/static/events/qna/qna_present.css").read_text()
        self.assertIn("data-qna-presenter", presenter_css)

    def test_dead_back_markup_is_gone(self) -> None:
        """The retired back-to-list control left the page, script and icons."""

        html = self._page()
        self.assertNotIn('id="qna-present-back"', html)
        self.assertNotIn("qna-present-quiet", html)
        js = Path("event_qna/static/events/qna/present.js").read_text()
        self.assertNotIn("qna-present-back", js)
        self.assertFalse(
            Path("templates/events/qna/_icon_qna_back.html").exists(),
            "the dead back icon template is still on disk",
        )

    def _buttons(self) -> dict[str, tuple[str | None, str | None]]:
        html = self._page()
        named: dict[str, tuple[str | None, str | None]] = {}
        for opening in re.finditer(r"<button\b[^>]*>", html):
            tag = opening.group(0)
            id_match = re.search(r'id="([^"]+)"', tag)
            name_match = re.search(r'name="([^"]+)"', tag)
            if not id_match and not name_match:
                continue
            key = id_match.group(1) if id_match else f"name={name_match.group(1)}"
            aria = re.search(r'aria-label="([^"]*)"', tag)
            title = re.search(r'title="([^"]*)"', tag)
            named[key] = (aria.group(1) if aria else None, title.group(1) if title else None)
        return named

    def test_action_buttons_carry_accessible_names_and_titles(self) -> None:
        """Icon-only boxes still read as buttons: aria-label == title."""

        named = self._buttons()
        expected = {
            "qna-present-prev": "Previous question",
            "qna-present-next": "Next question",
            "qna-present-stage-pin": "Pin this question",
            "qna-present-stage-answered": "Mark answered",
            "qna-present-undo": "Undo the last answered question",
            "qna-present-qr": "Show the join QR code full screen",
            "qna-present-overlay-close": "Close the join screen",
            "name=pin": "Pin this question",
            "name=answered": "Mark answered",
        }
        for key, label in expected.items():
            self.assertIn(key, named, key)
            aria, title = named[key]
            self.assertEqual(aria, label, key)
            self.assertEqual(title, aria, key)
        # Spotlight, theme and fullscreen flip their labels at runtime; the
        # script must keep their titles in step with the aria-labels.
        js = Path("event_qna/static/events/qna/present.js").read_text()
        self.assertGreaterEqual(js.count('setAttribute("title"'), 3)

    def test_script_paints_real_scores_and_author_only_meta(self) -> None:
        """The count column renders the score; the meta line never repeats it."""

        js = Path("event_qna/static/events/qna/present.js").read_text()
        self.assertIn("count.textContent = String(item.score);", js)
        self.assertIn('meta.textContent = item.author_name || "Anonymous";', js)

    def test_css_keeps_the_action_boxes_icon_only(self) -> None:
        css = Path("event_qna/static/events/qna/qna_present.css").read_text()
        start = css.index(
            ".qna-present-row-actions .cta-text,\n.qna-present-stage-actions .cta-text {"
        )
        rule = css[start : css.index("}", start)]
        self.assertIn("font-size: 0", rule)
        self.assertIn("gap: 0", rule)
        self.assertIn("2.75rem", rule)

    def test_join_url_breaks_at_path_boundaries(self) -> None:
        """The script inserts <wbr> path breaks; mid-word breaks are the clamp."""

        css = Path("event_qna/static/events/qna/qna_present.css").read_text()
        for selector in (".qna-present-join-url {", ".qna-present-overlay-url {"):
            start = css.index(selector)
            rule = css[start : css.index("}", start)]
            self.assertIn("overflow-wrap: break-word", rule)
            self.assertNotIn("anywhere", rule)
        js = Path("event_qna/static/events/qna/present.js").read_text()
        self.assertIn('createElement("wbr")', js)

    def test_queue_snaps_to_whole_rows_without_a_hard_cap(self) -> None:
        """No fixed row ceiling: the card fits whole rows, the rest scrolls,
        and the more-note reserves its line so the budget never shifts."""

        js = Path("event_qna/static/events/qna/present.js").read_text()
        self.assertNotIn("MAX_ROWS", js)
        self.assertIn("function layoutQueue()", js)
        self.assertIn("function updateMoreNote()", js)
        # The empty note reserves its line with a no-break space — no CSS
        # min-height reservation (the card-spacing guardrail bans those).
        self.assertIn('"\\u00A0"', js)
        html = self._page()
        self.assertIn('<p id="qna-present-more" class="qna-present-more"></p>', html)
        css = Path("event_qna/static/events/qna/qna_present.css").read_text()
        start = css.index(".qna-present-more {")
        self.assertNotIn("min-height", css[start : css.index("}", start)])
        self.assertNotIn("qna-present-more-empty", css)
