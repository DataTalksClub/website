"""Links to the retired external Q&A service in stored event descriptions.

Event Q&A is the website's own (``event_qna``, ``events.cohorts``).  Older
descriptions carry a line such as "Ask your questions here:
https://qna.dtcdev.click/r/<room>" pointing at the separate DataQnA host.  The
event page rewrites those links for readers after resolving the native room.
The separate cleanup command, ``scripts/prod/import_event_cohorts.py
--clean-qna-links``, can remove retired link-only blocks from the stored
description after review. It reports mixed paragraphs that need a human edit.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from typing import Any

from community_base.events.models import Event
from django.db import transaction
from django.db.models import Q

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent

#: Hosts of the retired external Q&A service.
EXTERNAL_QNA_HOSTS: tuple[str, ...] = ("qna.dtcdev.click",)

_HOST_PATTERN = "|".join(re.escape(host) for host in EXTERNAL_QNA_HOSTS)
EXTERNAL_QNA_URL = re.compile(rf"https?://(?:{_HOST_PATTERN})(?:/[^\s<>\"')\]]*)?", re.I)
_RETIRED_URL = re.compile(
    rf"(?:https?:)?//(?:{_HOST_PATTERN})(?=[:/?#\s<>\"')\]]|$)[^\s<>\"')\]]*", re.I
)
_HREF = re.compile(r"""(?P<prefix>\s+href\s*=\s*)(?P<quote>["'])(?P<url>.*?)(?P=quote)""", re.I)
_HTML_TOKENS = re.compile(r"""(<!--.*?-->|<[!/A-Za-z](?:[^>"']|"[^"]*"|'[^']*')*>)""", re.S)
_ROOM = re.compile(rf"https?://(?:{_HOST_PATTERN})/r/([A-Za-z0-9_-]+)", re.I)
#: A block of HTML that is one paragraph or list item.
_HTML_BLOCK = re.compile(r"<(p|li)\b[^>]*>.*?</\1>\s*", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
#: What may sit on a line beside the link without being lost when it goes:
#: a short lead-in ("Ask your questions for Harish here:"), no second sentence.
_LEAD_IN_MAX = 120
_SENTENCE_BREAK = re.compile(r"[.!?]\s+\S")

AUDIT_ACTION = "events.qna_links_cleaned"
AUDIT_TARGET_TYPE = "events.event"


def has_external_qna_link(text: str) -> bool:
    return bool(text) and EXTERNAL_QNA_URL.search(text) is not None


def is_retired_qna_url(url: object) -> bool:
    return isinstance(url, str) and _RETIRED_URL.fullmatch(html.unescape(url).strip()) is not None


def render_native_qna_links(description_html: str, *, native_path: str = "") -> str:
    """Replace retired Q&A links in the rendered copy, preserving its other content."""
    if not _RETIRED_URL.search(description_html):
        return description_html

    def replace_href(match: re.Match[str]) -> str:
        if not is_retired_qna_url(match["url"]):
            return match[0]
        if not native_path:
            return ""
        return f'{match["prefix"]}"{html.escape(native_path, quote=True)}"'

    segments = _HTML_TOKENS.split(description_html)
    for index, segment in enumerate(segments):
        if index % 2:
            if re.match(r"<a\b", segment, re.I):
                segments[index] = _HREF.sub(replace_href, segment)
        else:
            segments[index] = _RETIRED_URL.sub("on-site Q&amp;A", segment)
    return "".join(segments)


def external_qna_rooms(text: str) -> list[str]:
    """The external room slugs named in ``text``, in order, without repeats."""

    rooms: list[str] = []
    for room in _ROOM.findall(text or ""):
        if room not in rooms:
            rooms.append(room)
    return rooms


def _removable(fragment: str) -> bool:
    """Whether a line/paragraph is only a lead-in plus the external link."""

    plain = EXTERNAL_QNA_URL.sub("", _TAG.sub("", fragment)).strip()
    return len(plain) <= _LEAD_IN_MAX and _SENTENCE_BREAK.search(plain) is None


def strip_from_text(text: str) -> tuple[str, int, int]:
    """Drop every line of plain/Markdown ``text`` that carries an external Q&A link.

    Returns ``(cleaned, removed, remaining)``: ``remaining`` counts the linked
    lines left in place because they hold more than a lead-in.
    """

    if not has_external_qna_link(text):
        return text, 0, 0
    removed = kept = 0
    lines: list[str] = []
    for line in text.splitlines(keepends=True):
        if has_external_qna_link(line):
            if _removable(line):
                removed += 1
                continue
            kept += 1
        lines.append(line)
    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(lines))
    return cleaned, removed, kept


def strip_from_html(html: str) -> tuple[str, int, int]:
    """Drop every ``<p>``/``<li>`` of ``html`` that carries an external Q&A link."""

    if not has_external_qna_link(html):
        return html, 0, 0
    removed = 0

    def block(match: re.Match[str]) -> str:
        nonlocal removed
        fragment = match.group(0)
        if has_external_qna_link(fragment) and _removable(fragment):
            removed += 1
            return ""
        return fragment

    cleaned = _HTML_BLOCK.sub(block, html)
    # Whatever is left -- a link in a longer paragraph, or outside any
    # paragraph block -- is for a human edit.
    return cleaned, removed, len(EXTERNAL_QNA_URL.findall(cleaned))


@dataclass
class QnaLinkCleanup:
    """What cleaning one event did, or would do.  No description text is held."""

    row_id: int
    public_id: int | None
    rooms: list[str] = field(default_factory=list)
    lines_removed: int = 0
    html_blocks_removed: int = 0
    needs_manual_edit: bool = False
    changed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "public_id": self.public_id,
            "rooms": self.rooms,
            "lines_removed": self.lines_removed,
            "html_blocks_removed": self.html_blocks_removed,
            "needs_manual_edit": self.needs_manual_edit,
            "changed": self.changed,
        }


def events_with_external_qna_links() -> list[Event]:
    query: Q | None = None
    for host in EXTERNAL_QNA_HOSTS:
        clause = Q(description__icontains=host) | Q(description_html__icontains=host)
        query = clause if query is None else query | clause
    assert query is not None
    return list(Event.objects.filter(query).order_by("pk"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@transaction.atomic
def clean_event_qna_links(
    event: Event, *, apply: bool, actor_ref: str = "system:import-event-cohorts"
) -> QnaLinkCleanup:
    """Remove the external Q&A lines from one event's stored description.

    All-or-nothing per event: when any linked line or paragraph holds more
    than a lead-in, nothing is written and the event is reported for a manual
    edit.  Only ``description``/``description_html`` change; the event row is
    saved with ``update_fields`` so nothing else moves.
    """

    text, lines_removed, text_kept = strip_from_text(event.description or "")
    html, blocks_removed, html_kept = strip_from_html(event.description_html or "")
    result = QnaLinkCleanup(
        row_id=event.pk,
        public_id=event.public_id,
        rooms=external_qna_rooms(f"{event.description}\n{event.description_html}"),
        lines_removed=lines_removed,
        html_blocks_removed=blocks_removed,
    )
    if text_kept or html_kept or not text.strip():
        result.needs_manual_edit = True
        return result
    result.changed = text != event.description or html != event.description_html
    if not apply or not result.changed:
        return result
    before = {"description": _digest(event.description), "html": _digest(event.description_html)}
    event.description = text
    event.description_html = html
    event.save(update_fields=("description", "description_html", "updated_at"))
    record_audit_event(
        action=AUDIT_ACTION,
        target_type=AUDIT_TARGET_TYPE,
        target_id=event.content_id,
        target_label=event.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext(actor_ref=actor_ref),
        changes={
            "description_sha256_12": {"before": before["description"], "after": _digest(text)},
            "description_html_sha256_12": {"before": before["html"], "after": _digest(html)},
        },
        metadata={
            "public_id": event.public_id,
            "rooms": result.rooms,
            "lines_removed": lines_removed,
            "html_blocks_removed": blocks_removed,
        },
    )
    return result
