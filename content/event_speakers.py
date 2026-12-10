"""The public view of speakers on an event detail page.

The event owns the ordered speaker credit -- the source key, display name and
profile path, as ``EventSpeaker`` rows.  The biography is owned by the linked
person's own catalogue record.  This small adapter joins the two at request
time rather than copying a person's bio onto every event they ever spoke at,
so editing a profile updates every event page that credits them.

Biography blocks remain untrusted text at this boundary.  The event template
renders them through ``public/_prose_body.html``, which escapes text and only
turns the already-supported Markdown link forms into anchors.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ImproperlyConfigured

_BIO_BLOCK_KINDS = frozenset({"heading", "paragraph", "list_item"})


def _bio_blocks(person: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    """Copy the canonical person's renderable prose blocks into a view record.

    A malformed or absent person body degrades to an empty biography.  Every
    value retained here is consumed by the escaping ``public_text`` filter or an
    autoescaped template interpolation; this function never marks source HTML
    safe and never executes Markdown.
    """

    if not isinstance(person, Mapping):
        return ()
    raw_blocks = person.get("blocks", ())
    if not isinstance(raw_blocks, (list, tuple)):
        return ()

    blocks: list[dict[str, Any]] = []
    for raw_block in raw_blocks:
        if not isinstance(raw_block, Mapping):
            continue
        kind = raw_block.get("kind")
        text = raw_block.get("text")
        if (
            not isinstance(kind, str)
            or kind not in _BIO_BLOCK_KINDS
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue

        block: dict[str, Any] = {"kind": kind, "text": text}
        if kind == "heading":
            level = raw_block.get("level")
            if isinstance(level, int) and not isinstance(level, bool):
                block["level"] = level
            block_id = raw_block.get("id")
            if isinstance(block_id, str) and block_id.strip():
                block["id"] = block_id
        else:
            markdown = raw_block.get("markdown")
            if isinstance(markdown, str) and markdown.strip():
                block["markdown"] = markdown
        blocks.append(block)
    return tuple(blocks)


def _role_and_links(person: Mapping[str, Any] | None) -> tuple[str, tuple[Any, ...]]:
    """The role line and own links a speaker's "About" block shows, as a guest's.

    Read from the person's profile exactly as a podcast guest's are, so a
    person looks the same on an event page and an episode page.  A malformed
    profile degrades to no role and no links rather than dropping the credit.
    """

    if not isinstance(person, Mapping):
        return "", ()
    from .podcast_content import _person_links, _person_summary
    from .podcast_hub import GuestProfileLink, _link_icon, guest_role

    try:
        role = guest_role(_person_summary(dict(person)))
        links = tuple(
            GuestProfileLink(label=link.label, url=link.url, icon=_link_icon(link.url))
            for link in _person_links(dict(person))
        )
    except (ImproperlyConfigured, TypeError, AttributeError, ValueError):
        return "", ()
    return role, links


def event_speaker_records(
    credits: Any,
    *,
    people_by_slug: Mapping[str, dict[str, Any]],
    people_by_path: Mapping[str, dict[str, Any]],
    speaker_titles: Mapping[int, str] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Join event speaker credits to their canonical profile biographies.

    The checked event projection guarantees a list of mapping credits, but the
    adapter keeps the contract explicit and fails closed if that shape changes.
    A missing profile or empty/malformed profile body is a valid empty-bio state
    rather than a reason to drop the speaker credit.
    """

    if credits is None:
        return ()
    if not isinstance(credits, (list, tuple)):
        raise ImproperlyConfigured("Public event speakers must be a list.")

    records: list[dict[str, Any]] = []
    for credit in credits:
        if not isinstance(credit, Mapping):
            raise ImproperlyConfigured("Public event speaker must be a mapping.")
        copied = dict(credit)
        key = credit.get("key")
        public_path = credit.get("public_path")
        person = people_by_slug.get(key) if isinstance(key, str) and key else None
        if person is None and isinstance(public_path, str) and public_path:
            person = people_by_path.get(public_path)
        copied["bio_blocks"] = _bio_blocks(person)
        profile_role, copied["profile_links"] = _role_and_links(person)
        host_id = credit.get("host_id")
        title = speaker_titles.get(host_id) if speaker_titles and isinstance(host_id, int) else ""
        copied["role"] = title or profile_role
        records.append(copied)
    return tuple(records)
