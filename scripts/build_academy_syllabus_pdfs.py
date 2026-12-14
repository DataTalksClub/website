"""Build the full-syllabus PDFs of the Academy, which go out by email only.

The public program PDF of each program is drawn by the site on request
(``academy.views.overview_pdf``): the overview text plus the same facts,
weeks, project, prerequisites and teacher this script's files carry.  The
week-by-week syllabus has no public address of its own: this script reads a
checkout of ``DataTalksClub/content`` with the
same parser the content sync uses, draws each program's syllabus in English
and in German from the same rows the program page reads, and writes four files
to a directory outside this repository, never under ``static/`` or any path the
site serves.  It is a local preview: the site mails a confirmed reader a signed
link (``academy.api.syllabus``) and draws the same bytes at request time, so
nothing built here is published.

The files are pure output of the content: the same checkout always builds the
same bytes.

    uv run --frozen python scripts/build_academy_syllabus_pdfs.py \\
        --content ~/git/content --out ~/prod/academy-syllabus-pdfs
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
#: The parser reads a source by its slug alone; the sync's ContentSource row
#: is the sync's business, not this build's.
SOURCE = SimpleNamespace(slug="dtc-content")
#: The content repository, and how many files a checkout of it may hold.
CONTENT_REPOSITORY = "DataTalksClub/content"
MAX_FILES = 50_000
#: AI Engineering first, then Agentic Engineering (decision of 28 November 2026).
PROGRAM_ORDER = ("ai-engineering", "agentic-engineering")
LANGUAGES = ("en", "de")


def content_commit(checkout_root: Path) -> str:
    """The commit the checkout stands at, or ``unknown`` outside a repository."""

    try:
        held = subprocess.run(
            ["git", "-C", str(checkout_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return held.stdout.strip() or "unknown"


def program_records(content_root: Path) -> tuple[dict[str, dict], dict]:
    """The program pages and the shared copy of a content checkout, as the sync reads them."""

    from community_base.content_sync.checkout import ImmutableCheckout
    from community_base.content_sync.parsers import get_parser

    with ImmutableCheckout(content_root, max_files=MAX_FILES) as checkout:
        pages = {
            item.data["record"]["data"]["program"]["slug"]: item.data["record"]
            for item in get_parser("academy_page").discover(checkout, SOURCE)
            if item.data["record"]["layout"] == "program"
        }
        shared_items = get_parser("academy_shared").discover(checkout, SOURCE)
    if not shared_items:
        raise SystemExit("the content checkout publishes no Academy shared copy")
    shared = shared_items[0].data["record"]["data"]
    missing = [slug for slug in PROGRAM_ORDER if slug not in pages]
    if missing:
        raise SystemExit(f"the content checkout has no program page for: {', '.join(missing)}")
    return pages, shared


def build(content_root: Path, out: Path) -> list[dict]:
    """Write the four PDFs and describe each one (name, size, sha256)."""

    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "website.settings.local")
    sys.path.insert(0, str(ROOT))
    django.setup()

    from academy import documents
    from academy.presentation import program_pages

    pages, shared = program_records(content_root)
    ordered = program_pages(list(pages.values()))
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for record in ordered:
        slug = record["data"]["program"]["slug"]
        for lang in LANGUAGES:
            body = documents.syllabus(record, shared, lang)
            name = f"{slug}-{lang}.pdf"
            (out / name).write_bytes(body)
            written.append(
                {
                    "name": name,
                    "program": slug,
                    "lang": lang,
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--content", required=True, type=Path, help="a checkout of DataTalksClub/content"
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="where to write the PDFs: outside this repository, never static/",
    )
    args = parser.parse_args(argv)
    content_root = args.content.resolve()
    out = args.out.resolve()
    if not (content_root / "academy").is_dir():
        parser.error(f"{content_root} is not a checkout of {CONTENT_REPOSITORY}")
    if out == ROOT or ROOT in out.parents:
        parser.error(f"{out} is inside the repository; the syllabus PDFs are never staged here")
    written = build(content_root, out)
    print(
        json.dumps(
            {"content_commit": content_commit(content_root), "files": written},
            indent=1,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
