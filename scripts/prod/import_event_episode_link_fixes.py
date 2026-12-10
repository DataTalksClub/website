#!/usr/bin/env python3
"""Batch ee1c137d-event-episode-links: correct three wrong event rows.

* event 394 (Oleg Novikov)  dtc-episode:4 -> 5   (S3E5, not Lior Barak's S3E4)
* event 369 (Rahul Jain)    dtc-episode:8 -> 7   (S7E7, not Ellen Koenig's S7E8)
* event 416 Watch recording 2ZOnA19sDpM -> UukjwSIAnpw (S1E1 "Roles in a data team")

Usage (run inside the prod web container, after a verified pg_dump + S3 copy):
    python scripts/prod/import_event_episode_link_fixes.py            # dry run
    python scripts/prod/import_event_episode_link_fixes.py --apply --state /tmp/ee1c.json
    python scripts/prod/import_event_episode_link_fixes.py --rollback --state /tmp/ee1c.json

``--apply`` stores the previous ``tags``/``materials`` per event in the state
file; ``--rollback`` restores exactly those values.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

# One-time batch fix, not a recurring sync: it reconciles three existing event
# rows against reviewed values and writes nothing where it finds no match.
SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False

BATCH_ID = "ee1c137d-event-episode-links"
TAG_FIXES = {394: ("dtc-episode:4", "dtc-episode:5"), 369: ("dtc-episode:8", "dtc-episode:7")}
RECORDING_FIXES = {
    416: (
        "https://www.youtube.com/watch?v=2ZOnA19sDpM",
        "https://www.youtube.com/watch?v=UukjwSIAnpw",
    )
}


def _setup():
    import django

    django.setup()
    from community_base.events.models import Event

    return Event


def planned(Event):
    out = {}
    for pid in sorted(set(TAG_FIXES) | set(RECORDING_FIXES)):
        e = Event.objects.get(public_id=pid)
        tags, materials = list(e.tags or []), [dict(m) for m in (e.materials or [])]
        new_tags, new_materials = list(tags), [dict(m) for m in materials]
        if pid in TAG_FIXES:
            old, new = TAG_FIXES[pid]
            new_tags = [new if t == old else t for t in new_tags]
        if pid in RECORDING_FIXES:
            old, new = RECORDING_FIXES[pid]
            for m in new_materials:
                if m.get("url") == old:
                    m["url"] = new
        out[pid] = {
            "pk": e.pk,
            "old": {"tags": tags, "materials": materials},
            "new": {"tags": new_tags, "materials": new_materials},
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    add_target_arguments(ap)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--state", default=f"/tmp/{BATCH_ID}.json")
    args = ap.parse_args()
    configure_target(ap, args)
    Event = _setup()
    if args.rollback:
        state = json.loads(Path(args.state).read_text())
        for pid, row in state["events"].items():
            Event.objects.filter(public_id=int(pid)).update(**row["old"])
            print(f"rolled back event {pid}")
        return 0
    plan = planned(Event)
    for pid, row in plan.items():
        print(pid, row["old"] == row["new"] and "no-op" or "change", row["new"]["tags"])
    if args.apply:
        Path(args.state).write_text(json.dumps({"batch": BATCH_ID, "events": plan}, indent=1))
        from django.db import IntegrityError, transaction

        applied = {}
        for pid, row in plan.items():
            try:
                with transaction.atomic():
                    Event.objects.filter(public_id=pid).update(**row["new"])
                applied[pid] = row
            except IntegrityError as exc:  # e.g. completeness trigger (event has no picture)
                print(f"SKIPPED event {pid}: {str(exc).splitlines()[0]}")
        Path(args.state).write_text(json.dumps({"batch": BATCH_ID, "events": applied}, indent=1))
        print(f"applied batch {BATCH_ID} to {sorted(applied)}; state in {args.state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
