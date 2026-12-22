"""Agent Evaluation Tool Finder parser: the tool database behind the finder page.

One file in the structured content repository,
``tools/agent-evaluation-tool-finder.yaml``, holds every tool the finder
lists, in the order the page shows them: the tool's name, vendor and links,
one value per filter criterion, the one-line reason and the paragraph a card
expands to, and the vendor documentation page the criterion values were
checked against with the date of that check.

A criterion value is ``stated`` only where the vendor's own documentation
states the capability, and ``not stated`` everywhere else; the parser accepts
no third spelling, so a value cannot drift into "probably" between a
verification pass and the page.  ``verified_on`` is a required calendar date
per tool: the page prints the oldest one, so a reader can judge staleness.

Like ``/slack``, the page is one published row: it exists when the repository
authors the file and 404s when it does not.
"""

from datetime import date
from pathlib import PurePosixPath
from typing import Any

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser

from content import projection_helpers as builder

from . import base

SOURCE_SLUG = "dtc-content"
CONTENT_KIND = "agent_eval_tool_finder"
REPOSITORY = "DataTalksClub/content"
SOURCE_FILE = "tools/agent-evaluation-tool-finder.yaml"
STABLE_KEY = "agent-evaluation-tool-finder"
PUBLIC_PATH = "/tools/agent-evaluation-tool-finder/"

STATED = "stated"
NOT_STATED = "not stated"
FULLY_FREE = "fully free"
FREE_TIER = "free tier"

#: Criteria recorded as one ``stated`` / ``not stated`` value.
FLAG_CRITERIA = (
    "custom_metrics",
    "test_dataset",
    "api_access",
    "tool_calling",
    "ab_testing",
    "builtin_scoring",
)
#: Criteria recorded as a mapping of ``stated`` / ``not stated`` values: a
#: tool can be both open source and hosted, both a library and a platform.
FACET_CRITERIA = {
    "deployment": ("open_source", "hosted"),
    "interface": ("library", "platform"),
}

_PAGE_TEXT = {"title": 200, "lead": 500}
_TOOL_TEXT = {"name": 80, "vendor": 80, "reason": 240, "summary": 1200}
_TOOL_FIELDS = {
    "slug",
    *_TOOL_TEXT,
    "site_url",
    "docs_url",
    "verified_on",
    "pricing",
    "hosted_pricing",
    "pricing_note",
    *FACET_CRITERIA,
    *FLAG_CRITERIA,
}


def _flag(raw: Any, field: str) -> bool:
    if raw not in (STATED, NOT_STATED):
        base.fail(f"tool finder {field} rejected", SOURCE_FILE)
    return raw == STATED


def _https_url(raw: Any, field: str) -> str:
    url = builder._safe_url(raw, field=f"tool finder {field}", optional=False)
    if not url.startswith("https://"):
        base.fail(f"tool finder {field} rejected", SOURCE_FILE)
    return url


def _verified_on(raw: Any) -> str:
    # YAML reads an unquoted calendar date as a date and a quoted one as text.
    value = raw.isoformat() if isinstance(raw, date) else raw
    if not isinstance(value, str):
        base.fail("tool finder verified_on rejected", SOURCE_FILE)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        base.fail("tool finder verified_on rejected", SOURCE_FILE)


def _tool(raw: Any, seen: set[str]) -> dict[str, Any]:
    required = _TOOL_FIELDS - {"pricing_note", "hosted_pricing"}
    if not isinstance(raw, dict) or not required <= set(raw) <= _TOOL_FIELDS:
        base.fail("tool finder tool rejected", SOURCE_FILE)
    slug = builder._safe_key(raw["slug"], field="tool finder slug")
    if slug in seen:
        base.fail("duplicate tool finder slug", SOURCE_FILE)
    seen.add(slug)
    tool: dict[str, Any] = {
        "slug": slug,
        **{
            name: builder._string(raw[name], field=f"tool finder {name}", maximum=maximum)
            for name, maximum in _TOOL_TEXT.items()
        },
        "site_url": _https_url(raw["site_url"], "site_url"),
        "docs_url": _https_url(raw["docs_url"], "docs_url"),
        "verified_on": _verified_on(raw["verified_on"]),
    }
    if raw["pricing"] not in (FULLY_FREE, FREE_TIER):
        base.fail("tool finder pricing rejected", SOURCE_FILE)
    tool["pricing"] = raw["pricing"]
    # What the vendor's hosted form costs, where that differs: an open-source
    # tool can be fully free to self-host and a free tier in the vendor's cloud.
    hosted_pricing = raw.get("hosted_pricing", raw["pricing"])
    if hosted_pricing not in (FULLY_FREE, FREE_TIER):
        base.fail("tool finder hosted_pricing rejected", SOURCE_FILE)
    tool["hosted_pricing"] = hosted_pricing
    tool["pricing_note"] = builder._string(
        raw.get("pricing_note"), field="tool finder pricing_note", maximum=300, optional=True
    )
    for criterion, facets in FACET_CRITERIA.items():
        values = raw[criterion]
        if not isinstance(values, dict) or set(values) != set(facets):
            base.fail(f"tool finder {criterion} rejected", SOURCE_FILE)
        tool[criterion] = {facet: _flag(values[facet], criterion) for facet in facets}
    for criterion in FLAG_CRITERIA:
        tool[criterion] = _flag(raw[criterion], criterion)
    if "hosted_pricing" in raw and not tool["deployment"]["hosted"]:
        base.fail("tool finder hosted_pricing without a hosted form", SOURCE_FILE)
    return tool


class AgentEvalToolFinderParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG:
            return []
        paths = {PurePosixPath(str(relative)).as_posix() for relative in checkout.files()}
        if SOURCE_FILE not in paths:
            # Authored content: a repository without the file publishes no
            # finder row, and the stale row goes with the source.
            return []
        raw = builder._load_yaml(base.snapshot_path(checkout, SOURCE_FILE))
        if not isinstance(raw, dict) or set(raw) != {*_PAGE_TEXT, "tools"}:
            base.fail("tool finder record rejected", SOURCE_FILE)
        page = {
            name: builder._string(raw[name], field=f"tool finder {name}", maximum=maximum)
            for name, maximum in _PAGE_TEXT.items()
        }
        entries = raw["tools"]
        if not isinstance(entries, list) or not entries:
            base.fail("tool finder tools rejected", SOURCE_FILE)
        seen: set[str] = set()
        tools = [_tool(entry, seen) for entry in entries]
        checksum = base.checksum_of(checkout, SOURCE_FILE)
        record = {
            "public_path": PUBLIC_PATH,
            **page,
            "tools": tools,
            "provenance": builder._provenance(
                repository=REPOSITORY,
                revision=checkout.commit_sha,
                source_path=SOURCE_FILE,
                source_key=STABLE_KEY,
                checksum=checksum,
            ),
        }
        return [
            SourceItem(
                key=STABLE_KEY,
                path=SOURCE_FILE,
                data={"record": record, "checksum": checksum},
            )
        ]

    def upsert(self, item, source, media):
        record = item.data["record"]
        document, action = base.upsert_document(
            source,
            content_kind=CONTENT_KIND,
            stable_key=STABLE_KEY,
            slug=STABLE_KEY,
            title=record["title"],
            summary=record["lead"],
            public_path=PUBLIC_PATH,
            source_path=SOURCE_FILE,
            checksum=item.data["checksum"],
            record=record,
        )
        return UpsertResult(document, action)

    def soft_delete_missing(self, seen_keys, source):
        if source.slug != SOURCE_SLUG:
            return 0
        return base.delete_missing(source, CONTENT_KIND, seen_keys)


register_parser(CONTENT_KIND, AgentEvalToolFinderParser())
