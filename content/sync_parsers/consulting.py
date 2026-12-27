"""Publish the consulting landing page from the editorial repository."""

from datetime import date
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser

from content import projection_helpers as builder

from . import base

SOURCE_SLUG = "dtc-content"
CONTENT_KIND = "consulting_page"
STABLE_KEY = "consulting"
PUBLIC_PATH = "/consulting"
SOURCE_FILE = "consulting.yaml"

_TEXT_FIELDS = {
    "title": 200,
    "definition": 300,
    "delivery": 300,
    "availability": 300,
    "problems_heading": 100,
    "process_heading": 100,
    "process": 500,
    "limits_heading": 100,
    "limits": 300,
    "audience_heading": 100,
    "audience": 300,
    "cta_label": 100,
    "last_updated": 10,
}


def _examples(raw: object) -> list[str]:
    if not isinstance(raw, list) or not raw:
        base.fail("consulting service examples rejected", SOURCE_FILE)
    return [
        builder._string(example, field="consulting service example", maximum=300) for example in raw
    ]


def _services(raw: object) -> list[dict[str, str | list[str]]]:
    if not isinstance(raw, list) or not raw:
        base.fail("consulting services rejected", SOURCE_FILE)
    services: list[dict[str, str | list[str]]] = []
    for service in raw:
        if not isinstance(service, dict) or set(service) != {"heading", "examples"}:
            base.fail("consulting service rejected", SOURCE_FILE)
        services.append(
            {
                "heading": builder._string(
                    service["heading"], field="consulting service heading", maximum=100
                ),
                "examples": _examples(service["examples"]),
            }
        )
    return services


class ConsultingPageParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG:
            return []
        paths = {PurePosixPath(str(relative)).as_posix() for relative in checkout.files()}
        if SOURCE_FILE not in paths:
            return []

        raw = builder._load_yaml(base.snapshot_path(checkout, SOURCE_FILE))
        if not isinstance(raw, dict) or set(raw) not in (
            {*_TEXT_FIELDS, "services", "cta_url"},
            {*_TEXT_FIELDS, "problems", "cta_url"},
        ):
            base.fail("consulting page record rejected", SOURCE_FILE)
        page = {
            field: builder._string(raw[field], field=f"consulting page {field}", maximum=cap)
            for field, cap in _TEXT_FIELDS.items()
        }
        try:
            last_updated = date.fromisoformat(page["last_updated"])
        except ValueError:
            base.fail("consulting page last_updated must be an ISO date", SOURCE_FILE)

        # Production deploys the importer before the new source document. The
        # previous source remains valid during that handoff.
        if "services" in raw:
            services = _services(raw["services"])
        else:
            _examples(raw["problems"])
            services = []
        cta_url = builder._safe_url(raw["cta_url"], field="consulting page form", optional=False)
        form = urlsplit(cta_url)
        if (
            form.scheme != "https"
            or form.netloc != "docs.google.com"
            or not form.path.startswith("/forms/")
            or not form.path.endswith("/viewform")
        ):
            base.fail("consulting page form must be a Google Forms responder link", SOURCE_FILE)

        checksum = base.checksum_of(checkout, SOURCE_FILE)
        record = {
            **page,
            "last_updated": last_updated.isoformat(),
            "public_path": PUBLIC_PATH,
            "services": services,
            "cta_url": cta_url,
            "provenance": builder._provenance(
                repository="DataTalksClub/content",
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
            summary=record["definition"],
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


register_parser(CONTENT_KIND, ConsultingPageParser())
