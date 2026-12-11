"""Refuse a content checkout the content sync's parsers would refuse (intake 03da217e).

    manage.py check_content_checkout <checkout> [--source dtc-content]

The CI content sync runs in production with the importers of the release
production serves, so a parser change reaches it only with a release; a push to
the content repository is read within ten minutes.  A push that needs a newer
importer than production runs fails every sync as ``partial`` until that
release lands (11 Dec 2026: ``newsletter.yaml`` moved to ``example_title`` and
``example_url`` 63 minutes before the importer did).

This command makes the sync's discovery over a checkout on disk and stops
there: no row, no media, no ``SyncLog``.  A parser that refuses a file fails
the command with the sync's own message, so a content repository can check a
push before the sync reads it.  ``DataTalksClub/content`` runs it in its
``Validate content`` workflow against the website commit production serves
(``_docs/runbooks/data-ingest.md`` section 10.3).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from community_base.content_sync.checkout import CheckoutError, ImmutableCheckout
from community_base.content_sync.orchestration import _safe_error
from community_base.content_sync.parsers import SourceItem, parsers
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def declared_source(slug: str) -> SimpleNamespace:
    """The source as the sync's declaration describes it, without its database row.

    Discovery reads a source by its slug and its file limit; both come from the
    ``COMMUNITY_BASE["CONTENT_SOURCES"]`` entry ``seed_content_sources`` writes.
    """

    for declaration in settings.COMMUNITY_BASE["CONTENT_SOURCES"]:
        if declaration["slug"] == slug:
            return SimpleNamespace(
                slug=slug,
                repo_name=declaration["repo_name"],
                max_files=int(declaration.get("max_files", 1000)),
                webhook_secret=declaration.get("webhook_secret", ""),
            )
    raise CommandError(f"{slug} is not a declared content source")


def discovery_refusals(checkout, source) -> tuple[list[str], int]:
    """The sync's discovery loop and nothing after it.

    Returns one line per content kind the sync would fail, and how many items
    the parsers found.  A parser that reads another source offers nothing, as
    in the sync.
    """

    refusals: list[str] = []
    found = 0
    for content_type, parser in parsers():
        try:
            items: list[SourceItem] = list(parser.discover(checkout, source))
            seen: set[str] = set()
            for item in items:
                if item.key in seen:
                    raise ValueError(f"Duplicate source key: {item.key}")
                seen.add(item.key)
        # The sync fails the content kind on any error its discovery raises.
        except Exception as error:
            refusals.append(f"{content_type}: {_safe_error(source, error)}")
        else:
            found += len(items)
    return refusals, found


class Command(BaseCommand):
    help = "Refuse a content checkout the content sync's parsers would refuse; writes nothing."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "checkout",
            type=Path,
            help="Root of a clean checkout of the content repository",
        )
        parser.add_argument(
            "--source",
            default="dtc-content",
            help="Content source slug, as declared in COMMUNITY_BASE (default: dtc-content)",
        )

    def handle(self, *args, **options):
        source = declared_source(options["source"])
        checkout_root: Path = options["checkout"]
        try:
            with ImmutableCheckout(checkout_root, max_files=source.max_files) as checkout:
                refusals, found = discovery_refusals(checkout, source)
        except CheckoutError as error:
            raise CommandError(str(error)) from error
        for line in refusals:
            self.stdout.write(line)
        self.stdout.write(f"{source.slug}: {found} items discovered at {checkout_root}")
        if refusals:
            raise CommandError(
                f"{len(refusals)} content kind(s) refused; the sync would end partial"
            )
        if not found:
            raise CommandError(
                f"no parser found anything at {checkout_root}: "
                f"not a checkout of {source.repo_name}?"
            )
