"""Download worksheet parser: printable worksheets the site draws as PDFs.

A worksheet is authored in the structured content repository as
``downloads/<slug>.yaml``; its public page is ``/resources/<slug>``, where the
form hands out the PDF.  The
record carries exactly what the document prints -- the heading copy, the
how-to steps, the modules (each with its checklist, its mini task and an
optional ``learn`` link),
the closing line and the links -- and the website draws the PDF from it at
request time (``content.download_documents``).  Nothing stores a PDF.

One published row per file: it exists while the repository authors the file,
and its address 404s when none does.

A worksheet may name the course family it belongs to with an optional
``course_slug`` (the family's ``Course.slug``, e.g. ``de-zoomcamp``).  The
parser checks only its shape; the site resolves it against the visible
families at request time, so a slug no family carries is an orphan: its PDF
still downloads, but no course page lists it and no newsletter signup is
offered for it.  A record synced before the field existed reads as ``""``.

A worksheet may also name the catalogue ``category`` it is listed under on
``/resources`` (a short plain label such as ``Data engineering``).  It is
independent of ``course_slug``: a resource may have a category and no course,
or a course from a different category.  A record without one reads as ``""``
and the catalogue lists it under "Other resources".

A worksheet may list what is ``inside`` it for its resource page: up to four
short plain sentences the page shows under "What's inside" (the PDF does not
print them).  A record without the key reads as ``[]`` and the page draws no
such list.

A worksheet may also carry a ``page_lead``: the resource page's own lede,
website copy only.  The printed ``lead`` stays what the PDF prints; a record
without ``page_lead`` reads as ``""`` and the page falls back to ``lead``.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser

from content import projection_helpers as builder

from . import base

SOURCE_SLUG = "dtc-content"
CONTENT_KIND = "download_worksheet"
REPOSITORY = "DataTalksClub/content"
DIRECTORY = "downloads"
PUBLIC_PATH = "/resources/{slug}"
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

#: The worksheet's plain-text fields and their length caps, in reading order.
_TEXT_FIELDS = {"title": 120, "lead": 400, "closing": 400}
_FIELDS = {*_TEXT_FIELDS, "how_to", "modules", "links"}
#: Fields a worksheet may leave out.  ``eyebrow`` is accepted for the files that
#: still carry one, but the worksheet no longer prints it.
_OPTIONAL_FIELDS = {"course_slug", "category", "inside", "page_lead", "eyebrow"}
MAX_EYEBROW = 120
MAX_COURSE_SLUG = 80
MAX_CATEGORY = 60
_MODULE_FIELDS = {"title": 80, "focus": 200, "task": 400}
#: What fits a printable A4 worksheet: one card per concept.
MAX_MODULES = 16
MAX_CHECKS = 4
MAX_STEPS = 4
MAX_LINKS = 4
MAX_INSIDE = 4
MAX_INSIDE_CHARS = 240
MAX_PAGE_LEAD = 400


def _texts(raw: Any, *, field: str, source_path: str, maximum: int, cap: int) -> list[str]:
    """A non-empty list of at most ``maximum`` strings of at most ``cap`` characters."""

    if not isinstance(raw, list) or not 1 <= len(raw) <= maximum:
        base.fail(f"download worksheet {field} rejected", source_path)
    return [builder._string(item, field=f"download worksheet {field}", maximum=cap) for item in raw]


def _module(raw: Any, source_path: str) -> dict[str, Any]:
    required = {*_MODULE_FIELDS, "checks"}
    if not isinstance(raw, dict) or not required <= set(raw) <= required | {"learn"}:
        base.fail("download worksheet module rejected", source_path)
    module: dict[str, Any] = {
        name: builder._string(raw[name], field=f"download worksheet module {name}", maximum=cap)
        for name, cap in _MODULE_FIELDS.items()
    }
    module["checks"] = _texts(
        raw["checks"], field="checks", source_path=source_path, maximum=MAX_CHECKS, cap=200
    )
    # Optional: where to learn the concept, printed as a link under the block.
    module["learn"] = _link(raw["learn"], source_path) if "learn" in raw else None
    return module


def _link(raw: Any, source_path: str) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw) != {"label", "url"}:
        base.fail("download worksheet link rejected", source_path)
    label = builder._string(raw["label"], field="download worksheet link label", maximum=80)
    url = builder._string(raw["url"], field="download worksheet link url", maximum=300)
    if not url.startswith("https://") or any(character.isspace() for character in url):
        base.fail("download worksheet link url rejected", source_path)
    return {"label": label, "url": url}


def worksheet_record(raw: Any, *, slug: str, source_path: str) -> dict[str, Any]:
    """The checked record of one worksheet file (without its provenance)."""

    if not isinstance(raw, dict) or not _FIELDS <= set(raw) <= _FIELDS | _OPTIONAL_FIELDS:
        base.fail("download worksheet record rejected", source_path)
    modules = raw["modules"]
    if not isinstance(modules, list) or not 1 <= len(modules) <= MAX_MODULES:
        base.fail("download worksheet modules rejected", source_path)
    links = raw["links"]
    if not isinstance(links, list) or not 1 <= len(links) <= MAX_LINKS:
        base.fail("download worksheet links rejected", source_path)
    return {
        "slug": slug,
        "public_path": PUBLIC_PATH.format(slug=slug),
        **{
            name: builder._string(raw[name], field=f"download worksheet {name}", maximum=cap)
            for name, cap in _TEXT_FIELDS.items()
        },
        "how_to": _texts(
            raw["how_to"], field="how_to", source_path=source_path, maximum=MAX_STEPS, cap=200
        ),
        "modules": [_module(module, source_path) for module in modules],
        "links": [_link(link, source_path) for link in links],
        "course_slug": _course_slug(raw, source_path),
        "category": _category(raw),
        "inside": _inside(raw, source_path),
        "page_lead": _page_lead(raw),
        "eyebrow": _eyebrow(raw),
    }


def _eyebrow(record: dict[str, Any]) -> str:
    """The optional, unprinted eyebrow: ``""`` when the key is absent."""

    if "eyebrow" not in record:
        return ""
    return builder._string(
        record["eyebrow"], field="download worksheet eyebrow", maximum=MAX_EYEBROW
    )


def _course_slug(record: dict[str, Any], source_path: str) -> str:
    """The optional course family slug: ``""`` when the key is absent, else a slug."""

    if "course_slug" not in record:
        return ""
    raw = record["course_slug"]
    if not isinstance(raw, str) or len(raw) > MAX_COURSE_SLUG or not SLUG.match(raw):
        base.fail("download worksheet course_slug rejected", source_path)
    return raw


def _category(record: dict[str, Any]) -> str:
    """The optional catalogue category label: ``""`` when the key is absent."""

    if "category" not in record:
        return ""
    return builder._string(
        record["category"], field="download worksheet category", maximum=MAX_CATEGORY
    )


def _page_lead(record: dict[str, Any]) -> str:
    """The optional website-only lede: ``""`` when the key is absent."""

    if "page_lead" not in record:
        return ""
    return builder._string(
        record["page_lead"], field="download worksheet page_lead", maximum=MAX_PAGE_LEAD
    )


def _inside(record: dict[str, Any], source_path: str) -> list[str]:
    """The optional "What's inside" sentences: ``[]`` when the key is absent."""

    if "inside" not in record:
        return []
    return _texts(
        record["inside"],
        field="inside",
        source_path=source_path,
        maximum=MAX_INSIDE,
        cap=MAX_INSIDE_CHARS,
    )


class DownloadWorksheetParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG:
            return []
        items = []
        for relative in sorted(
            PurePosixPath(str(relative)).as_posix() for relative in checkout.files()
        ):
            path = PurePosixPath(relative)
            if path.parts[:1] != (DIRECTORY,):
                continue
            if len(path.parts) != 2 or path.suffix != ".yaml" or not SLUG.match(path.stem):
                base.fail("download worksheet path rejected", relative)
            raw = builder._load_yaml(base.snapshot_path(checkout, relative))
            record = worksheet_record(raw, slug=path.stem, source_path=relative)
            checksum = base.checksum_of(checkout, relative)
            record["provenance"] = builder._provenance(
                repository=REPOSITORY,
                revision=checkout.commit_sha,
                source_path=relative,
                source_key=path.stem,
                checksum=checksum,
            )
            items.append(
                SourceItem(
                    key=path.stem,
                    path=relative,
                    data={"record": record, "checksum": checksum},
                )
            )
        return items

    def upsert(self, item, source, media):
        record = item.data["record"]
        document, action = base.upsert_document(
            source,
            content_kind=CONTENT_KIND,
            stable_key=item.key,
            slug=record["slug"],
            title=record["title"],
            summary=record["lead"],
            public_path=record["public_path"],
            source_path=item.path,
            checksum=item.data["checksum"],
            record=record,
        )
        return UpsertResult(document, action)

    def soft_delete_missing(self, seen_keys, source):
        if source.slug != SOURCE_SLUG:
            return 0
        return base.delete_missing(source, CONTENT_KIND, seen_keys)


register_parser(CONTENT_KIND, DownloadWorksheetParser())
