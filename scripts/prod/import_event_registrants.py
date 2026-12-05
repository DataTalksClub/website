#!/usr/bin/env python3
"""Import attendee-level event registrants, consolidated against real accounts.

Reads prepared provider exports and writes the attendee-level database rows
that public Event queries count. Provider formats and source translation stay
inside this import boundary.

Every registrant row is consolidated against ``accounts_user`` by
``normalized_email`` first, so a person who both took a course and registered
for an event resolves to one account, never two.  An unmatched row becomes a
new, login-incapable registrant-only identity in the same email-keyed space --
never a second ``User`` row.  See ``scripts.prod.registrant_import`` for the
full matching contract and ``events.models.EventRegistrantIdentity`` /
``EventRegistration`` for the two tables this writes.

This requires event identities to already exist (``scripts/prod/import_events.py``,
section 5.2 of the ingest inventory) -- it never mints one itself.  A Luma
event whose own identity does not resolve falls back to its normalized title
and its start -- the exact instant, else the same Europe/Berlin date
(``scripts.prod.registrant_import.resolve_pending_events``) -- unambiguous
matches only, each reported under ``fallback_matched_events`` and each refusal
under ``fallback_refused_events``.  An event still unresolved is reported under
``awaiting_identity_events`` and skipped, not created.

**Two providers, as of 2026-09-11.**  Luma (``--luma-source``, always run) and
now Eventbrite (``--eventbrite-source`` + ``--eventbrite-identities``, opt-in
-- omit both to run Luma alone, exactly as before).  The report nests each
provider's own numbers under its own key (``"luma"``, ``"eventbrite"``) rather
than merging them, the same convention ``scripts/prod/import_events.py`` uses
throughout.  See ``scripts/prod/registration_sources/eventbrite_registrants.py``
for why Eventbrite's identity resolution is not the same lookup Luma's is.

**Luma identity resolution, as of 2026-09-12.**  ``--luma-identities`` is the
Luma counterpart of ``--eventbrite-identities``: pass
``~/prod/dtc-data/luma-event-identities.json`` (built by
``scripts/build_luma_event_identities.py``) to attach a resolved Luma export
id's registrant rows to the existing canonical Event it really is, instead of
minting/looking up a separate provider-only Event for it. Omit it to keep
every Luma event on its provider-minted identity, exactly as before this
option existed. Either way this changes only which ``Event`` attendee rows
attach to; the public count reads those rows directly.

Resumable at event granularity: one event's registrant rows are read and
written inside a single transaction, and only marked complete once that
transaction commits.  A re-run skips a completed event without reopening its
file -- see ``events.models.EventRegistrantImportProgress``.

That skip is what makes a resume safe, and it is also why a plain re-run picks
up nothing from a *newer* export.  Luma is not frozen: people keep registering
for events we already hold, and a refreshed export drops the ones who cancelled.
Eventbrite, unlike Luma, really is frozen history -- there is no newer
Eventbrite export coming -- but ``--refresh`` still applies to it uniformly,
since nothing about the mechanics differs.  ``--refresh`` re-reads every event
and replaces each one's registration facts wholesale.  See
``_docs/runbooks/event-registration-pull.md`` for when to run which.

    uv run --frozen python scripts/prod/import_event_registrants.py \\
        --database .tmp/production-prep-current.sqlite3 \\
        --luma-source /data/tmp/luma-eventbrite-export/luma-aggregate-v1

    uv run --frozen python scripts/prod/import_event_registrants.py \\
        --database .tmp/production-prep-current.sqlite3 \\
        --luma-source /data/tmp/luma-eventbrite-export/luma-aggregate-v1 --dry-run

    uv run --frozen python scripts/prod/import_event_registrants.py \\
        --database .tmp/production-prep-current.sqlite3 \\
        --luma-source <a newer prepared export> --refresh

    uv run --frozen python scripts/prod/import_event_registrants.py \\
        --database .tmp/local.sqlite3 \\
        --luma-source .local/migration-data/events/luma-aggregate-v1 \\
        --eventbrite-source .local/migration-data/events/eventbrite/aggregate-v1.zip \\
        --eventbrite-identities ~/prod/dtc-data/eventbrite-event-identities.json \\
        --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from scripts.prod.registrant_import import PendingEventRegistrants

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
# Requires events.Event rows (from import_events.py) and, for the interesting
# "matched to an existing account" path, accounts_user rows (from
# import_cmp_learners.py) to already be present. It reconciles; it does not
# bootstrap.
BOOTSTRAPS_EMPTY_DATABASE = False

LUMA_RELATIVE_SOURCE = Path(".local/migration-data/events/luma-aggregate-v1")


class EventRegistrantImportCliError(RuntimeError):
    """A safe refusal that carries a condition code, never a source value."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--luma-source",
        type=Path,
        default=PROJECT_ROOT / LUMA_RELATIVE_SOURCE,
        help=(
            "A prepared Luma export directory (paired CSV + JSON checkpoint per "
            "event) -- the same shape scripts/prod/import_events.py reads for "
            "registration counts. The durable copy lives at "
            "/data/tmp/luma-eventbrite-export/luma-aggregate-v1."
        ),
    )
    parser.add_argument(
        "--luma-identities",
        type=Path,
        default=None,
        help=(
            "luma-event-identities.json (scripts/build_luma_event_identities.py) "
            "-- an id with a resolved entry there attaches registrant rows to "
            "that canonical Event instead of a freshly provider-minted one. "
            "Omit to keep every Luma event on its provider-minted identity, "
            "exactly as before."
        ),
    )
    parser.add_argument(
        "--eventbrite-source",
        type=Path,
        default=None,
        help=(
            "A prepared Eventbrite export archive -- the same flattened "
            "aggregate-v1.zip scripts/prod/import_events.py reads for "
            "registration counts (.local/migration-data/events/eventbrite/"
            "aggregate-v1.zip by default there). Omit to skip the Eventbrite "
            "leg entirely; when given, --eventbrite-identities is required."
        ),
    )
    parser.add_argument(
        "--eventbrite-identities",
        type=Path,
        default=None,
        help=(
            "eventbrite-event-identities.json -- the reviewed mapping from "
            "numeric Eventbrite event id to canonical Event source identity "
            "(events.eventbrite_content uses the same file for descriptions). "
            "Required when --eventbrite-source is given."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Validate every selected event through the real row readers and"
            " resolution gates, and report the counts (for --refresh, the"
            " predicted registration diff) that apply would carry out."
            " Writes nothing; malformed input exits nonzero."
        ),
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Re-read every event in the export, including ones already recorded "
            "complete, and replace each one's registration facts with what this "
            "export carries. Use this for a newer export of events we already "
            "have; without it a completed event is skipped, which is what makes "
            "an interrupted run safe to resume."
        ),
    )
    parser.add_argument(
        "--additive",
        action="store_true",
        help=(
            "Add only the registrants each event does not already hold, under any "
            "attribution, and never delete or rewrite an existing row -- for a newer "
            "export whose refresh would drop a person who must be kept. Combines with "
            "--dry-run; refused with --refresh."
        ),
    )
    parser.add_argument(
        "--allow-large-removal",
        action="store_true",
        help=(
            "Let --refresh proceed even when the new export would lose more than "
            "the guard allows (per event: more than 5 people or 10%%; overall: more "
            "than 2%%). Without it such a refresh is refused before any write and "
            "the events that tripped the guard are reported."
        ),
    )
    return parser


def _run_provider(
    *,
    provider: str,
    pending: Iterable[PendingEventRegistrants],
    dry_run: bool,
    refresh: bool,
    allow_large_removal: bool = False,
    additive: bool = False,
) -> dict[str, object]:
    from scripts.prod.registrant_import import (
        append_missing_registrants,
        import_registrants,
        plan_registrants,
    )

    if additive:
        return append_missing_registrants(
            provider=provider, pending=pending, apply=not dry_run
        ).as_dict()

    if dry_run:
        # The real plan pass: every selected event's rows go through the
        # same reader and the same resolution gates apply uses, so a bad
        # header, a mismatched event id, an oversized file, or an
        # unresolved target is refused here with the identical refusal --
        # and a valid refresh plan predicts the row diff -- all
        # without a single write (audit REL-11).
        return {
            **plan_registrants(provider=provider, pending=pending, refresh=refresh).as_dict(),
            "refresh": refresh,
            "applied": False,
        }
    result = import_registrants(
        provider=provider,
        pending=pending,
        refresh=refresh,
        allow_large_removal=allow_large_removal,
    )
    return {**result.as_dict(), "refresh": refresh, "applied": True}


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if bool(args.eventbrite_source) != bool(args.eventbrite_identities):
        parser.error("--eventbrite-source and --eventbrite-identities must be given together")
    if args.additive and (args.refresh or args.allow_large_removal):
        parser.error("--additive never removes rows; it cannot be combined with --refresh")
    configure_target(parser, args)

    from scripts.prod.registrant_import import RefreshRemovalRefused, RegistrantImportError

    # The events app owns no provider file format, so the reader that knows what
    # a Luma/Eventbrite export looks like is supplied here, by the ingestion layer.
    from scripts.prod.registration_sources.luma_registrants import (
        PROVIDER as LUMA_PROVIDER,
        luma_registrant_sources,
    )

    report: dict[str, object] = {}
    try:
        luma_pending = luma_registrant_sources(
            args.luma_source.resolve(),
            identities_path=(
                args.luma_identities.expanduser().resolve() if args.luma_identities else None
            ),
        )
        report["luma"] = _run_provider(
            provider=LUMA_PROVIDER,
            pending=luma_pending,
            dry_run=args.dry_run,
            refresh=args.refresh,
            allow_large_removal=args.allow_large_removal,
            additive=args.additive,
        )
        if args.eventbrite_source is not None:
            from scripts.prod.registration_sources.eventbrite_registrants import (
                PROVIDER as EVENTBRITE_PROVIDER,
                eventbrite_registrant_sources,
            )

            eventbrite_pending = eventbrite_registrant_sources(
                archive_path=args.eventbrite_source.resolve(),
                identities_path=args.eventbrite_identities.expanduser().resolve(),
            )
            report["eventbrite"] = _run_provider(
                provider=EVENTBRITE_PROVIDER,
                pending=eventbrite_pending,
                dry_run=args.dry_run,
                refresh=args.refresh,
                allow_large_removal=args.allow_large_removal,
                additive=args.additive,
            )
    except RefreshRemovalRefused as error:
        # Counts and provider event ids only; nothing was written.
        print(
            json.dumps(
                {
                    "error": str(error),
                    "refresh_removal_guard": error.plan.as_dict()["refresh_removal_guard"],
                    "plan": error.plan.as_dict(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    except RegistrantImportError as error:
        # The error carries a condition code, never a source value.
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
