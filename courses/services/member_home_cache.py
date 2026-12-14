"""Per-member cache of the signed-in home's built context (intake 7e1c92f6).

``build_member_home_context`` ran 13-15 statements and ~70-450 ms of CPU on
every signed-in ``GET /``, although a member's courses, coursework and
registrations change only when that member (or an editor) writes something.
The built context is kept here for ``MEMBER_HOME_CONTEXT_TTL`` seconds, per
member, in the default cache, and is dropped:

* when that member's own rows change -- an enrolment, a homework or project
  submission, a course registration, a lesson read, the learner profile, a
  Slack join application or membership, or the account row (checklist
  dismissals) -- now and again after the write
  commits.  The registration confirm paths flip rows with a queryset
  ``UPDATE`` (no ``post_save``) and call ``forget_member_home`` themselves;
* when a course-structure write commits -- an edition, homework, project,
  unit, module, campaign or curriculum row (``_STRUCTURE_MODELS``): a shared
  structure token re-stamps, so the next render rebuilds (while the shared
  cache is enabled; with it off, entries retire at most at the next hour or
  TTL, as before).  The re-stamp is content-diffed (intake d9d79ee0): a
  ``save()`` that changes none of the watched columns the context reads
  (a sync re-stating identical values) keeps every entry warm, while a
  create, a delete, or a save that changes a watched value still retires
  them at once.  Another member's rows (a submission, an enrolment, a
  registration) never touch it: they drop only that member's own entry
  (``forget_member_home``), so one learner's homework save no longer retires
  everyone's entry.  Writes the context never reads (articles, events,
  settings, counts, other members' activity) keep it too.  Before the
  structure token the stamp carried the page cache's course families
  (``core.page_cache.family_generation``), which any course write turned over,
  and keyed on the whole page-cache generation only ~19% of renders hit on
  9 Dec 2026 (intake 3d5da444);
* on a release that changes the context's shape -- ``MEMBER_HOME_CACHE_VERSION``,
  a migration or the source of the module that builds it
  (``courses.services.member_home``) -- because both are part of the key
  check.  Any other release keeps the entry: with ~6 releases an hour and the
  release in the stamp, the cache almost never hit (intake 949f18e6: 0
  hits / 15 misses in one hour);
* after ``MEMBER_HOME_CONTEXT_TTL`` seconds (rolling per-entry ``built_at``
  age, avoiding simultaneous top-of-hour cache-miss cliffs across all signed-in
  members): "due soon", open-homework and cohort-state items are computed from
  the clock, so a deadline that passes stops showing within an hour;
* when the account's checklist inputs (dismissals, address) differ from those
  the entry was built for.

Isolation: the key is the member's primary key, and the entry also stores
that key and is refused if it names anyone else.  The upcoming-events strip is
public and stays outside the entry.  Every cache failure falls back to
building the context.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.core.cache import caches
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Bump when the shape of the cached context changes.
MEMBER_HOME_CACHE_VERSION = 1
#: Seconds a built context is served.  The member's own writes drop it at once
#: (signals below) and the hour in the stamp retires it at the next hour, so
#: the TTL only bounds staleness from writes that bypass both; 45 s, then
#: 15 min, meant a repeat visit mostly missed (intakes 949f18e6, 3d5da444).
MEMBER_HOME_CONTEXT_TTL = 60 * 60
_KEY_PREFIX = "member-home"
#: The shared entry holding the course-structure generation the cached member
#: context is stamped with (see ``_stamp``).
_STRUCTURE_GENERATION_KEY = f"{_KEY_PREFIX}:structure-generation"
_STRUCTURE_GENERATION_TTL_SECONDS = 7 * 24 * 3600
#: ``label_lower`` of the models whose rows the member context embeds beyond
#: the member's own rows: families, editions, coursework, curriculum units and
#: the campaigns that promote them.  A write to one of these re-stamps every
#: member's entry (the next render rebuilds); a write to anything else either
#: drops the affected member's entry at once (``_MEMBER_ROWS`` + the account
#: row) or cannot change the entry's bytes (counts, events, settings, other
#: members' rows).  ``SharedLessonReadState`` is a member row, not structure:
#: it rides ``_MEMBER_ROWS`` so a read lesson retires the reader's entry.
_STRUCTURE_MODELS = frozenset(
    {
        "courses.course",
        "courses.cohort",
        "courses.homework",
        "courses.project",
        "courses.unit",
        "courses.module",
        "courses.registrationcampaign",
        "courses.sharedcurriculum",
        "courses.sharedmodule",
        "courses.sharedlesson",
        "courses.cohortsharedmodule",
    }
)
#: Concrete fields (and FK names/attnames) on ``_STRUCTURE_MODELS`` that
#: ``courses.services.member_home._build_public_catalogue`` actually reads.  An
#: ``update_fields`` save touching only unwatched columns (such as homework
#: markdown, lesson HTML/summary, or administrative notes) skips bumping
#: ``_STRUCTURE_GENERATION_KEY`` so member-home entries stay warm.
_STRUCTURE_WATCHED_FIELDS: dict[str, frozenset[str]] = {
    "courses.course": frozenset({"slug", "title", "visible"}),
    "courses.cohort": frozenset(
        {
            "course",
            "course_id",
            "slug",
            "identifier",
            "year",
            "title",
            "start_date",
            "end_date",
            "registration_url",
            "delivery_mode",
            "curriculum_format",
            "visible",
            "finished",
            "first_homework_scored",
            "requires_registration_approval",
        }
    ),
    "courses.registrationcampaign": frozenset(
        {
            "slug",
            "title",
            "current_course",
            "current_course_id",
            "is_active",
            "edition_label",
            "requires_approval",
        }
    ),
    "courses.sharedcurriculum": frozenset({"course", "course_id"}),
    "courses.sharedmodule": frozenset(
        {"curriculum", "curriculum_id", "position", "published", "retired_at"}
    ),
    "courses.sharedlesson": frozenset({"module", "module_id", "published", "retired_at"}),
    "courses.homework": frozenset({"course", "course_id", "slug", "title", "state", "due_date"}),
    "courses.project": frozenset(
        {
            "course",
            "course_id",
            "slug",
            "title",
            "state",
            "submission_due_date",
            "peer_review_due_date",
        }
    ),
    "courses.unit": frozenset({"module", "module_id", "slug", "position"}),
    "courses.module": frozenset({"cohort", "cohort_id", "slug", "position"}),
}
#: Request-memo key holding the ids of accounts created by this request.  An
#: account created milliseconds ago can hold no cached member-home entry (the
#: entry is keyed by member id and only ever built for an existing account),
#: so every write the confirm flow makes for it skips the delete-now and the
#: delete-after-commit.
_CREATED_USER_IDS_KEY = "member_home.created_user_ids"


def note_user_created_in_request(user_id: Any) -> None:
    """Remember that this request created ``user_id``; its writes skip invalidation."""

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None and user_id is not None:
        memo.setdefault(_CREATED_USER_IDS_KEY, set()).add(user_id)


def is_request_created_user(user_id: Any) -> bool:
    """Whether this request created ``user_id`` (see ``note_user_created_in_request``)."""

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None:
        return False
    return user_id in memo.get(_CREATED_USER_IDS_KEY, ())


def _ttl() -> int:
    return int(getattr(settings, "MEMBER_HOME_CONTEXT_TTL", MEMBER_HOME_CONTEXT_TTL))


def _backend() -> Any:
    return caches["default"]


def _enabled() -> bool:
    """Whether the shared-cache invalidation machinery runs (mirrors the page cache).

    The member entry itself is kept whenever it can be (even with the flag
    off, so tests exercise the real path); only the cross-request structure
    broadcast is gated, exactly like ``core.page_cache._handle_model_write``.
    With the flag off a structure write retires entries at most at the next
    hour or TTL, as before.
    """

    return bool(getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False))


def member_home_key(user_id: Any) -> str:
    return f"{_KEY_PREFIX}:v{MEMBER_HOME_CACHE_VERSION}:{user_id}"


def _fingerprint(user: Any) -> str:
    """The account inputs the context reads straight off the user row."""

    raw = json.dumps(
        [user.email or "", user.home_dismissals or {}], sort_keys=True, default=str
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _families() -> tuple[str, ...]:
    """The page-cache families the rows the context reads (fallback stamp only)."""

    from core.page_cache import COURSE_CATALOGUE_FAMILY, COURSES_FAMILY

    return (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY)


def _structure_generation() -> str | None:
    """The course-structure generation: ``None`` when never bumped or unreadable.

    Every write the cached member context embeds beyond the member's own rows
    (a cohort, homework, project, unit, campaign, ...) replaces this token, so
    a stamp carrying it retires exactly when the embedded rows may have
    changed.  The member's own writes never touch it -- they drop that one
    member's entry at once (``forget_member_home``) -- so another learner's
    submission no longer retires everyone's entry.  Stored in the default
    cache beside the entries themselves; a backend outage fails open to the
    coarser page-cache families (``_stamp``).
    """

    try:
        return _backend().get(_STRUCTURE_GENERATION_KEY)
    except Exception:
        logger.warning("member home structure generation read failed", exc_info=True)
        return None


def _bump_structure_generation() -> None:
    """Replace the structure token after a structure write committed."""

    import uuid

    if not _enabled():
        return
    try:
        _backend().set(
            _STRUCTURE_GENERATION_KEY, uuid.uuid4().hex, _STRUCTURE_GENERATION_TTL_SECONDS
        )
    except Exception:
        logger.warning("member home structure generation write failed", exc_info=True)


def note_member_home_structure_write(model: Any = None) -> None:
    """Retire cached member contexts after a structure write that sent no signal.

    The queryset-``update()`` counterpart of the ``_STRUCTURE_MODELS`` signals
    below (mirrors ``core.page_cache.note_model_write``): imports and editors
    save rows, but a bulk retire that flips rows in place (the curriculum
    import's stale lesson/module retire) must call this, or members keep the
    previous structure until the entry's TTL or the next hour.  A model outside
    ``_STRUCTURE_MODELS`` is a no-op.
    """

    label = getattr(getattr(model, "_meta", None), "label_lower", "")
    if label and label not in _STRUCTURE_MODELS:
        return
    _bump_structure_generation()
    from courses.services.member_home import _PUBLIC_CATALOGUE_CACHE, _PUBLIC_CATALOGUE_CACHE_LABELS

    if not label or label in _PUBLIC_CATALOGUE_CACHE_LABELS:
        _PUBLIC_CATALOGUE_CACHE.invalidate_for_write()


def _stamp() -> tuple[str, str] | None:
    """The context's shape and the course-structure generation."""

    generation = _structure_generation()
    if generation is None:
        # Never bumped in this backend's lifetime (a fresh boot) or a cache
        # outage: the coarser page-cache families are still correct, they only
        # retire entries more often.
        from core.page_cache import family_generation

        generation = family_generation(_families())
    if generation is None:
        return None
    return (_shape_scope(), generation)


def _shape_scope() -> str:
    """Migration state plus the source of the modules that build and keep the context."""

    from core.shared_public_cache import migration_fingerprint, source_digest
    from courses.services import member_home

    return "-".join(
        (migration_fingerprint(), source_digest(member_home.__file__), source_digest(__file__))
    )


def _note(outcome: str, reason: str = "") -> None:
    """One line per cached home render, joined to the access log by request id.

    The access log's ``db_n`` alone cannot tell a warm request from a cold one;
    this line can, without naming the member.  ``reason`` splits ``miss`` by
    cause (``absent``, ``expired``, ``fingerprint``, ``shape``,
    ``generation``) so VictoriaLogs can tell Sync-bump misses from TTL churn.
    """

    extra: dict[str, Any] = {"member_home_cache": outcome}
    if reason:
        extra["member_home_reason"] = reason
    logger.info("member_home_context", extra=extra)


def _miss_reason(
    entry: dict[str, Any],
    stamp: tuple[str, str] | None,
    fingerprint: str,
    now_ts: float,
    ttl: int,
    user_pk: Any,
) -> str:
    """The cause of a member-home miss, for VictoriaLogs per-cause tallies."""

    if entry.get("user") != user_pk:
        return "absent"
    entry_stamp = entry.get("stamp")
    if not isinstance(entry_stamp, (list, tuple)) or tuple(entry_stamp) != stamp:
        if (
            isinstance(entry_stamp, (list, tuple))
            and stamp is not None
            and len(entry_stamp) == 2
            and entry_stamp[0] == stamp[0]
        ):
            return "generation"
        return "shape"
    if entry.get("fingerprint") != fingerprint:
        return "fingerprint"
    built_at = entry.get("built_at")
    if not isinstance(built_at, (int, float)) or not 0 <= (now_ts - float(built_at)) < ttl:
        return "expired"
    return "absent"


def _resolve_generation(
    raw_generation: Any,
    *,
    backend: Any,
) -> str | None:
    """Resolve the structure generation from a prefetched value, seeding once when enabled."""

    if isinstance(raw_generation, str) and raw_generation:
        return raw_generation
    from core.page_cache import family_generation

    generation = family_generation(_families())
    if generation is not None and _enabled():
        try:
            backend.add(
                _STRUCTURE_GENERATION_KEY,
                generation,
                _STRUCTURE_GENERATION_TTL_SECONDS,
            )
        except Exception:
            logger.warning("member home structure generation seed failed", exc_info=True)
    return generation


def _collect_request_shared_reads(
    memo: dict[Any, Any],
    now: Any,
) -> tuple[list[str], list[tuple[str, str]], list[tuple[Any, Any, str]], set[str], bool, bool]:
    """SharedTTLCache keys to piggyback onto ``GET /``'s ``default.get_many`` call.

    On a quiet worker whose 5 s process-local ``MonotonicTTLCache`` /
    ``TieredTTLCache`` copies have lapsed, ``upcoming_events()`` and
    ``site_context`` would otherwise pay two extra Redis ``get_many`` round
    trips after the member entry lookup.  Fetching their pairs in the same
    ``default.get_many`` collapses all warm ``GET /`` Redis reads into one
    round trip, while ``TieredTTLCache`` instances that already hold a
    generation-stamped copy in memory only verify their generation token
    instead of transferring and unpickling a 30 KB frozen-dataclass payload.
    """

    from core.ttl_cache import _PREFETCH_MEMO_KEY

    prefetched = memo.get(_PREFETCH_MEMO_KEY)
    already_held = prefetched if isinstance(prefetched, dict) else {}

    extra_keys: list[str] = []
    pairs: list[tuple[str, str]] = []
    gen_refreshes: list[tuple[Any, Any, str]] = []
    deferred_keys: set[str] = set()
    asked_announcement = False
    asked_navigation = False

    def _enqueue(cache_obj: Any, cache_key: Any) -> bool:
        gen_key = cache_obj._generation_key()
        entry_key = cache_obj._entry_key(cache_key)
        pair = (gen_key, entry_key)
        if pair in already_held:
            return False
        extra_keys.extend(pair)
        pairs.append(pair)
        return True

    def _enqueue_generation_only(tiered_cache: Any, cache_key: Any) -> None:
        gen_key = tiered_cache._shared._generation_key()
        extra_keys.append(gen_key)
        gen_refreshes.append((tiered_cache, cache_key, gen_key))

    try:
        from events.queries import _UPCOMING_LINKS_CACHE, upcoming_links_bucket

        current = timezone.make_aware(now) if timezone.is_naive(now) else now
        bucket = upcoming_links_bucket(current).isoformat()
        if not _UPCOMING_LINKS_CACHE.holds(bucket):
            if _UPCOMING_LINKS_CACHE.has_generation_entry(bucket):
                _enqueue_generation_only(_UPCOMING_LINKS_CACHE, bucket)
            else:
                _enqueue(_UPCOMING_LINKS_CACHE._shared, bucket)
    except Exception:
        pass

    try:
        from courses.services.member_home import _PUBLIC_CATALOGUE_CACHE

        if not _PUBLIC_CATALOGUE_CACHE.holds("default"):
            if _PUBLIC_CATALOGUE_CACHE.has_generation_entry("default"):
                _enqueue_generation_only(_PUBLIC_CATALOGUE_CACHE, "default")
            elif _enqueue(_PUBLIC_CATALOGUE_CACHE._shared, "default"):
                # Only a member context miss consumes the catalogue.
                deferred_keys.add(pairs[-1][1])
    except Exception:
        pass

    try:
        from core.navigation import navigation_shared_read
        from core.site_settings import announcement_shared_read

        ann = announcement_shared_read()
        if ann is not None and _enqueue(ann[0], ann[1]):
            asked_announcement = True
        nav = navigation_shared_read()
        if nav is not None and _enqueue(nav[0], nav[1]):
            asked_navigation = True
    except Exception:
        pass

    return extra_keys, pairs, gen_refreshes, deferred_keys, asked_announcement, asked_navigation


def _deposit_request_shared_reads(
    memo: dict[Any, Any],
    found: dict[str, Any],
    pairs: list[tuple[str, str]],
    gen_refreshes: list[tuple[Any, Any, str]],
    *,
    asked_announcement: bool,
    asked_navigation: bool,
) -> None:
    """Populate ``core.ttl_cache``'s prefetch memo and warm hit chrome caches."""

    for tiered_cache, cache_key, gen_key in gen_refreshes:
        try:
            tiered_cache.refresh_if_generation_matches(cache_key, found.get(gen_key))
        except Exception:
            pass

    if not pairs:
        return
    from core.ttl_cache import _PREFETCH_MEMO_KEY

    held = memo.setdefault(_PREFETCH_MEMO_KEY, {})
    for gen_key, entry_key in pairs:
        held[(gen_key, entry_key)] = {
            name: found[name] for name in (gen_key, entry_key) if name in found
        }

    def _pair_hit(cache_obj: Any, cache_key: Any) -> bool:
        gen_key = cache_obj._generation_key()
        entry_key = cache_obj._entry_key(cache_key)
        raw_entry = found.get(entry_key)
        return (
            isinstance(raw_entry, tuple)
            and len(raw_entry) == 3
            and raw_entry[0] == (found.get(gen_key) or "")
        )

    # Warm the 5 s local chrome caches when their shared entries hit so
    # ``site_context`` sees ``holds("default") == True`` and skips its own
    # ``prefetch_shared_entries`` round trip without ever triggering cold DB
    # queries here on a shared miss.
    if asked_announcement:
        try:
            from core.site_settings import _ANNOUNCEMENT_SHARED_CACHE, public_announcement

            if _pair_hit(_ANNOUNCEMENT_SHARED_CACHE, "default"):
                public_announcement()
        except Exception:
            pass
    if asked_navigation:
        try:
            from core.navigation import _NAVIGATION_SHARED_CACHE, public_primary_navigation

            if _pair_hit(_NAVIGATION_SHARED_CACHE, "default"):
                public_primary_navigation()
        except Exception:
            pass


_LEARNER_STATE_CHECKED_MEMO_KEY = "courses.member_home.learner_state_checked"


@dataclass(frozen=True, slots=True)
class MemberHomeLookupPlan:
    """Keys and shared-read metadata for one batched ``default.get_many`` on ``GET /``."""

    lookup_keys: list[str]
    deferred_keys: frozenset[str]
    pairs: list[tuple[str, str]]
    gen_refreshes: list[tuple[Any, Any, str]]
    asked_ann: bool
    asked_nav: bool
    ls_keys: tuple[str, str, str] | None


def _collect_learner_state_keys_for_user_id(
    memo: dict[Any, Any],
    user_id: Any,
    *,
    email_normalized: str = "",
    user: Any = None,
) -> tuple[str, str, str] | None:
    """Return ``(user_key, email_key, entry_key)`` to piggyback onto ``default.get_many``."""

    if user_id is None:
        return None
    if user is not None and not getattr(user, "is_authenticated", False):
        return None
    try:
        from core.db_router import request_has_written
        from courses.services import learner_state as ls

        if not ls.learner_value_active() or request_has_written():
            return None
        if (user is not None and ls.built_learner_state(user) is not None) or memo.get(
            _LEARNER_STATE_CHECKED_MEMO_KEY
        ):
            return None
        email = (
            ls._normalized_email(user)
            if user is not None
            else str(email_normalized or "").strip().lower()
        )
        return (
            ls._user_stamp_key(user_id),
            ls._email_stamp_key(email),
            ls._entry_key(user_id),
        )
    except Exception:
        return None


def _collect_learner_state_keys(
    memo: dict[Any, Any],
    user: Any,
) -> tuple[str, str, str] | None:
    return _collect_learner_state_keys_for_user_id(
        memo,
        getattr(user, "pk", None),
        user=user,
    )


def collect_member_home_lookup_for_user_id(
    memo: dict[Any, Any] | None,
    now: Any,
    user_id: Any,
    *,
    email_normalized: str = "",
    user: Any = None,
) -> MemberHomeLookupPlan:
    """Assemble the batched ``default.get_many`` lookup plan for ``user_id`` on ``GET /``."""

    from core.request_cache import READ_PATH_MEMO_KEY

    key = member_home_key(user_id)
    in_read_request = isinstance(memo, dict) and memo.get(READ_PATH_MEMO_KEY) is not None
    extra_keys: list[str] = []
    pairs: list[tuple[str, str]] = []
    gen_refreshes: list[tuple[Any, Any, str]] = []
    deferred: set[str] = set()
    asked_ann = False
    asked_nav = False
    ls_keys: tuple[str, str, str] | None = None

    if in_read_request and memo is not None:
        extra_keys, pairs, gen_refreshes, deferred, asked_ann, asked_nav = (
            _collect_request_shared_reads(memo, now)
        )
        ls_keys = _collect_learner_state_keys_for_user_id(
            memo,
            user_id,
            email_normalized=email_normalized,
            user=user,
        )
        if ls_keys is not None:
            extra_keys.extend(ls_keys)
            deferred.add(ls_keys[2])

    return MemberHomeLookupPlan(
        lookup_keys=[_STRUCTURE_GENERATION_KEY, key, *extra_keys],
        deferred_keys=frozenset(deferred),
        pairs=pairs,
        gen_refreshes=gen_refreshes,
        asked_ann=asked_ann,
        asked_nav=asked_nav,
        ls_keys=ls_keys,
    )


def fetch_batched_home_keys(
    backend: Any,
    lookup_keys: list[str],
    *,
    deferred_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Execute one fail-open ``get_many`` (with optional deferred deserialization)."""

    try:
        if deferred_keys and getattr(backend, "supports_deferred_get_many", False):
            return backend.get_many(lookup_keys, deferred_keys=deferred_keys)
        return backend.get_many(lookup_keys)
    except Exception:
        logger.warning("member home cache read failed", exc_info=True)
        return {}


def _deposit_learner_state(
    memo: dict[Any, Any],
    found: dict[str, Any],
    user: Any,
    ls_keys: tuple[str, str, str] | None,
) -> None:
    """Populate ``learner_state``'s request memo from the batched ``default.get_many``."""

    if ls_keys is None:
        return
    memo[_LEARNER_STATE_CHECKED_MEMO_KEY] = True
    user_key, email_key, entry_key = ls_keys
    raw_entry = found.get(entry_key)
    if raw_entry is None:
        return
    try:
        from core.cache_backends import DeferredCacheValue
        from courses.services import learner_state as ls

        entry = raw_entry.load() if isinstance(raw_entry, DeferredCacheValue) else raw_entry
        if not isinstance(entry, dict):
            return
        if (
            entry.get("user_id") == user.pk
            and entry.get("user_stamp") == found.get(user_key)
            and entry.get("email_stamp") == found.get(email_key)
            and isinstance(entry.get("state"), ls.LearnerState)
        ):
            memo[ls._MEMO_KEY] = entry["state"]
    except Exception:
        pass


def cached_member_home_context(user: Any, build: Callable[[], dict]) -> dict:
    """``build()`` for ``user``, served from the member's entry while it is current."""

    ttl = _ttl()
    if ttl <= 0 or getattr(user, "pk", None) is None:
        return build()
    from core.home_auth_cache import (
        _INCOMING_SESSION_MEMO_KEY,
        PREFETCHED_HOME_LOOKUP_MEMO_KEY,
        RESOLVED_USER_AUTH_GEN_MEMO_KEY,
        user_auth_gen_key,
    )
    from core.request_cache import READ_PATH_MEMO_KEY, current_memo

    now = timezone.now()
    now_ts = now.timestamp()
    key = member_home_key(user.pk)
    fingerprint = _fingerprint(user)
    backend = _backend()
    memo = current_memo()
    in_read_request = isinstance(memo, dict) and memo.get(READ_PATH_MEMO_KEY) is not None

    prefetched = (
        memo.pop(PREFETCHED_HOME_LOOKUP_MEMO_KEY, None)
        if in_read_request and memo is not None
        else None
    )
    if (
        isinstance(prefetched, tuple)
        and len(prefetched) == 4
        and prefetched[0] == user.pk
        and isinstance(prefetched[2], dict)
        and isinstance(prefetched[3], MemberHomeLookupPlan)
    ):
        found: dict[str, Any] = prefetched[2]
        plan = prefetched[3]
    else:
        plan = collect_member_home_lookup_for_user_id(memo, now, user.pk, user=user)
        lookup_keys = list(plan.lookup_keys)
        auth_gen_key: str | None = None
        if (
            in_read_request
            and memo is not None
            and _enabled()
            and _INCOMING_SESSION_MEMO_KEY in memo
        ):
            auth_gen_key = user_auth_gen_key(user.pk)
            lookup_keys.append(auth_gen_key)
        found = fetch_batched_home_keys(
            backend,
            lookup_keys,
            deferred_keys=plan.deferred_keys,
        )
        if auth_gen_key is not None and memo is not None:
            memo[RESOLVED_USER_AUTH_GEN_MEMO_KEY] = found.get(auth_gen_key) or ""

    if in_read_request and memo is not None and (plan.pairs or plan.gen_refreshes):
        _deposit_request_shared_reads(
            memo,
            found,
            plan.pairs,
            plan.gen_refreshes,
            asked_announcement=plan.asked_ann,
            asked_navigation=plan.asked_nav,
        )

    generation = _resolve_generation(found.get(_STRUCTURE_GENERATION_KEY), backend=backend)
    if generation is None:
        if in_read_request and memo is not None:
            _deposit_learner_state(memo, found, user, plan.ls_keys)
        return build()
    stamp = (_shape_scope(), generation)
    entry = found.get(key)
    built_at = entry.get("built_at") if isinstance(entry, dict) else None
    if (
        isinstance(entry, dict)
        and entry.get("user") == user.pk
        and entry.get("stamp") == stamp
        and entry.get("fingerprint") == fingerprint
        and isinstance(built_at, (int, float))
        and 0 <= (now_ts - float(built_at)) < ttl
    ):
        _note("hit")
        return dict(entry["context"])
    if isinstance(entry, dict):
        reason = _miss_reason(entry, stamp, fingerprint, now_ts, ttl, user.pk)
    else:
        reason = "absent"
    if in_read_request and memo is not None:
        _deposit_learner_state(memo, found, user, plan.ls_keys)
    _note("miss", reason)
    context = build()
    try:
        backend.set(
            key,
            {
                "user": user.pk,
                "stamp": stamp,
                "fingerprint": fingerprint,
                "built_at": now_ts,
                "context": context,
            },
            ttl,
        )
    except Exception:
        logger.warning("member home cache write failed", exc_info=True)
    return context


def forget_member_home(user_id: Any) -> None:
    """Drop ``user_id``'s entry now and again once the current transaction commits.

    The second drop removes an entry a concurrent request may have rebuilt
    from the rows as they were before this transaction committed.

    Skipped for an account this request just created: no entry can exist for
    it yet (see ``note_user_created_in_request``), so every drop would be a
    wasted round trip.
    """

    if user_id is None or is_request_created_user(user_id):
        return

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        dropped = memo.setdefault("_member_home_dropped", set())
        if user_id not in dropped:
            dropped.add(user_id)
            try:
                _backend().delete(member_home_key(user_id))
            except Exception:
                logger.warning("member home cache delete failed", exc_info=True)
        if transaction.get_connection().in_atomic_block:
            pending = memo.get("_member_home_on_commit")
            if not isinstance(pending, dict):
                pending = {"user_ids": set(), "scheduled": False}
                memo["_member_home_on_commit"] = pending
            pending["user_ids"].add(user_id)
            if not pending["scheduled"]:
                pending["scheduled"] = True

                def _flush_on_commit() -> None:
                    pending["scheduled"] = False
                    commit_ids = list(pending["user_ids"])
                    pending["user_ids"].clear()
                    if not commit_ids:
                        return
                    try:
                        if len(commit_ids) == 1:
                            _backend().delete(member_home_key(commit_ids[0]))
                        else:
                            _backend().delete_many([member_home_key(uid) for uid in commit_ids])
                    except Exception:
                        logger.warning("member home cache delete failed", exc_info=True)

                transaction.on_commit(_flush_on_commit)
        return

    def drop() -> None:
        try:
            _backend().delete(member_home_key(user_id))
        except Exception:
            logger.warning("member home cache delete failed", exc_info=True)

    drop()
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(drop)


def _owner(instance: Any, field: str) -> Any:
    return getattr(instance, field, None)


#: (app label, model name, field holding the member's id) for every row the
#: member home reads per member.  Course registrations written without
#: ``save()`` (the confirm link and the email-verification cascade) clear the
#: entry by hand; see courses.tests.test_registration_confirm_latency.
_MEMBER_ROWS = (
    ("courses", "Enrollment", "student_id"),
    ("courses", "Submission", "student_id"),
    ("courses", "ProjectSubmission", "student_id"),
    ("courses", "CourseRegistration", "user_id"),
    ("courses", "UnitReadState", "user_id"),
    # A self-paced card counts the reader's read lessons; a read lesson is
    # the reader's own row, so it retires the reader's entry like a unit read.
    ("courses", "SharedLessonReadState", "user_id"),
    ("courses", "LearnerProfile", "user_id"),
    # The checklist's Slack item reads the join flow's rows.
    ("slack_access", "Application", "user_id"),
    ("slack_access", "Membership", "user_id"),
)


def _on_member_row_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    field = _FIELD_BY_MODEL.get(sender)
    if field is not None:
        forget_member_home(_owner(instance, field))


def _on_user_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    # Logging in changes none of the inputs to a member's home. Keep a warm
    # context for the redirect, including the deferred session-store signal.
    if kwargs.get("update_fields") == {"last_login"}:
        return
    forget_member_home(getattr(instance, "pk", None))


_FIELD_BY_MODEL: dict[Any, str] = {}


def connect_member_home_invalidation() -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from django.db.models.signals import post_delete, post_save, pre_save

    for app_label, model_name, field in _MEMBER_ROWS:
        model = apps.get_model(app_label, model_name)
        _FIELD_BY_MODEL[model] = field
        for signal in (post_save, post_delete):
            signal.connect(
                _on_member_row_write,
                sender=model,
                dispatch_uid=f"member-home:{signal is post_save}:{model_name}",
            )
    user_model = get_user_model()
    for signal in (post_save, post_delete):
        signal.connect(
            _on_user_write,
            sender=user_model,
            dispatch_uid=f"member-home:{signal is post_save}:user",
        )
    for label in sorted(_STRUCTURE_MODELS):
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        pre_save.connect(
            _stash_structure_before,
            sender=model,
            dispatch_uid=f"member-home-structure:pre:{label}",
        )
        for signal in (post_save, post_delete):
            signal.connect(
                _on_structure_write,
                sender=model,
                dispatch_uid=f"member-home-structure:{signal is post_save}:{label}",
            )


def _on_structure_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    """Retire every cached member context after a course-structure write.

    The bump is content-diffed (intake d9d79ee0): a ``save()`` that leaves
    every watched column the context reads untouched -- a sync re-stating
    identical values -- keeps every entry warm, while a create, a delete, or
    a save that changes a watched value still re-stamps at once.  The
    pre-save snapshot comes from ``_stash_structure_before``; without one
    (fetch failure, fixtures) the write bumps, as before.
    """

    if kwargs.get("created") is False and not kwargs.get("raw"):
        update_fields = kwargs.get("update_fields")
        if update_fields:
            attnames = _watched_attnames(sender)
            if not attnames:
                _bump_structure_generation()
                return
            if _update_fields_disjoint(attnames, sender, update_fields):
                return
            if _watched_values_unchanged(sender, instance, update_fields=update_fields):
                return
        elif _watched_values_unchanged(sender, instance):
            return
    _bump_structure_generation()


#: Instance attribute holding the pre-save watched-column snapshot
#: (see ``_stash_structure_before``).
_STASH_ATTR = "_member_home_old_watched"
#: Sentinel for "no snapshot stashed".
_MISSING = object()


def _watched_attnames(sender: Any) -> frozenset[str]:
    """Concrete column names of the watched fields on ``sender``."""

    meta = getattr(sender, "_meta", None)
    if meta is None:
        return frozenset()
    watched = _STRUCTURE_WATCHED_FIELDS.get(getattr(meta, "label_lower", ""), frozenset())
    try:
        concrete = {field.attname for field in meta.concrete_fields}
    except Exception:
        concrete = set()
    attnames: set[str] = set()
    for name in watched:
        try:
            attnames.add(meta.get_field(name).attname)
        except Exception:
            if name in concrete:
                attnames.add(name)
    return frozenset(attnames)


def _update_fields_disjoint(attnames: frozenset[str], sender: Any, update_fields: Any) -> bool:
    """Whether ``update_fields`` touches none of the watched columns."""

    try:
        names = set(update_fields)
    except TypeError:
        return False
    meta = getattr(sender, "_meta", None)
    touched: set[str] = set()
    for name in names:
        if name in attnames:
            touched.add(name)
            continue
        try:
            resolved = meta.get_field(name).attname if meta is not None else name
        except Exception:
            resolved = name
        touched.add(resolved)
    return attnames.isdisjoint(touched)


def _current_watched_values(sender: Any, instance: Any) -> dict[str, Any] | None:
    attnames = _watched_attnames(sender)
    if not attnames:
        return None
    try:
        return {attname: getattr(instance, attname) for attname in attnames}
    except Exception:
        return None


def _watched_values_unchanged(sender: Any, instance: Any, update_fields: Any = None) -> bool:
    """Whether the save left every watched column it wrote untouched."""

    old = getattr(instance, _STASH_ATTR, _MISSING)
    if not isinstance(old, dict):
        return False
    new = _current_watched_values(sender, instance)
    if new is None:
        return False
    if update_fields:
        try:
            names = set(update_fields)
        except TypeError:
            return False
        meta = getattr(sender, "_meta", None)
        wanted: set[str] = set()
        for name in names:
            if name in new:
                wanted.add(name)
                continue
            try:
                resolved = meta.get_field(name).attname if meta is not None else name
            except Exception:
                continue
            if resolved in new:
                wanted.add(resolved)
        if not wanted:
            return True
        return all(old.get(attname) == new.get(attname) for attname in wanted)
    return all(old.get(attname) == value for attname, value in new.items())


def _stash_structure_before(sender: Any, instance: Any, **kwargs: Any) -> None:
    """Snapshot watched columns before a structure save for the post-save diff."""

    if not _enabled():
        return
    state = getattr(instance, "_state", None)
    if state is not None and state.adding:
        return
    if kwargs.get("raw"):
        return
    if getattr(instance, "pk", None) is None:
        return
    current = _current_watched_values(sender, instance)
    if not current:
        return
    try:
        old = sender.objects.filter(pk=instance.pk).values(*sorted(current)).first()
    except Exception:
        logger.warning("member home structure snapshot read failed", exc_info=True)
        return
    try:
        setattr(instance, _STASH_ATTR, dict(old) if old else None)
    except Exception:
        pass
