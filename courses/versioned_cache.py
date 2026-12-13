"""Shared values that go stale per homework or per project, not site-wide (intake 8885c3d4).

Two anonymous pages were dropped by writes that had nothing to do with them:

* **Homework statistics.**  One ``SharedTTLCache`` generation, replaced by
  every ``Homework``, ``Question`` or ``HomeworkStatistics`` write (the
  10-minute statistics backfill's own included), and the ``courses`` page
  family (every learner submission) dropped every stats page: production
  served 3 page-cache hits of about 50 views on 10 Dec 2026.
* **An assignment's project list** was never page-cached: its rows move with
  votes, submissions and peer reviews, which are private writes that bump no
  page family, so a stored page would never have refreshed.

Each owner (a homework, a project) now has its own version key.  A write that
changes what the owner's page shows replaces that key only -- at once and
again when the write commits, so a render that read pre-commit rows is not
kept.  A value is stored under ``(cache generation, owner version)``, read in
one ``get_many`` with both, and the page carries both as its page-cache
dependency (``core.page_cache.PAGE_DEPENDENCIES_ATTR``).  The cache's own
generation is bumped by ``clear`` (tests).  An evicted version key reads as
``None`` and only costs a miss.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Hashable
from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete, post_save

from core.ttl_cache import _SHARED_GENERATION_TIMEOUT, SharedTTLCache

_PREFETCH_VERSIONED_MEMO_KEY = "courses.versioned_cache:prefetched"


def _take_prefetched_versioned(
    generation_key: str,
    version_key: str,
    entry_key: str,
) -> dict[str, Any] | None:
    """The prefetched ``get_many`` answer for one versioned entry, handed out once."""

    from core.request_cache import current_memo

    memo = current_memo()
    held = memo.get(_PREFETCH_VERSIONED_MEMO_KEY) if memo is not None else None
    if not isinstance(held, dict) or not held:
        return None
    return held.pop((generation_key, version_key, entry_key), None)


class VersionedSharedCache[V](SharedTTLCache[Hashable, V]):
    """A :class:`SharedTTLCache` whose entries go stale per owner, not site-wide."""

    def _version_key(self, owner_id: int) -> str:
        return f"sttl:{self.name}:owner:{owner_id}"

    def get_or_compute_for(
        self,
        owner_id: int,
        key: Hashable,
        compute: Callable[[], V],
        *,
        ttl_seconds: float | None = None,
    ) -> tuple[V, dict[str, Any]]:
        """``(value, page dependency)``; the dependency is what was read before computing."""

        backend = self._backend()
        generation_key = self._generation_key()
        version_key = self._version_key(owner_id)
        entry_key = self._entry_key(key)
        found = _take_prefetched_versioned(generation_key, version_key, entry_key)
        if found is None:
            found = backend.get_many([generation_key, version_key, entry_key])
        dependency = {
            generation_key: found.get(generation_key),
            version_key: found.get(version_key),
        }
        stamp = (found.get(generation_key) or "", found.get(version_key) or "")
        entry = found.get(entry_key)
        if isinstance(entry, tuple) and len(entry) == 3 and entry[0] == stamp:
            if entry[1] == repr(key):
                return entry[2], dependency
        value = compute()
        backend.set(
            entry_key,
            (stamp, repr(key), value),
            self.ttl_seconds if ttl_seconds is None else ttl_seconds,
        )
        return value, dependency

    def bump(self, owner_id: int) -> None:
        try:
            self._backend().set(
                self._version_key(owner_id), uuid.uuid4().hex, _SHARED_GENERATION_TIMEOUT
            )
        except Exception:  # A cache outage must never fail the writer.
            pass

    def bump_on_write(self, owner_id: int | None) -> None:
        """Bump now and again on commit (a render may have read pre-commit rows)."""

        if owner_id is None:
            return
        self.bump(owner_id)
        transaction.on_commit(lambda: self.bump(owner_id))


#: A scored homework's statistics only change when it is rescored; the TTL
#: bounds writes that send no signal.  Owner: the homework.
HOMEWORK_STATS_PAGE_CACHE: VersionedSharedCache[Any] = VersionedSharedCache(
    "courses.homework_stats_page.v2", ttl_seconds=3600.0
)

#: An assignment's public submission rows with their vote and review counts.
#: Owner: the project.  An hour, a day once the project is completed.
PROJECT_LIST_ROWS_CACHE: VersionedSharedCache[Any] = VersionedSharedCache(
    "courses.project_list_rows", ttl_seconds=3600.0
)


def _homework_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    from courses.models.homework import Homework

    del kwargs
    owner = instance.pk if sender is Homework else getattr(instance, "homework_id", None)
    HOMEWORK_STATS_PAGE_CACHE.bump_on_write(owner)


def _project_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    from courses.models.project import PeerReview, Project, ProjectSubmission, ProjectVote

    del kwargs
    if sender is Project:
        owner = instance.pk
    elif sender is ProjectSubmission:
        owner = instance.project_id
    elif sender is ProjectVote:
        owner = (
            ProjectSubmission.objects.filter(pk=instance.submission_id)
            .values_list("project_id", flat=True)
            .first()
        )
    elif sender is PeerReview:
        owner = (
            ProjectSubmission.objects.filter(pk=instance.submission_under_evaluation_id)
            .values_list("project_id", flat=True)
            .first()
        )
    else:
        return
    PROJECT_LIST_ROWS_CACHE.bump_on_write(owner)


def _connect(handler: Callable[..., None], models: tuple[Any, ...], name: str) -> None:
    for model in models:
        label = model._meta.label_lower
        post_save.connect(handler, sender=model, dispatch_uid=f"{name}:{label}:save")
        post_delete.connect(handler, sender=model, dispatch_uid=f"{name}:{label}:delete")


def connect_versioned_cache_invalidation() -> None:
    """Connect the per-owner bumps (``courses.apps``), in every process that writes."""

    from courses.models.homework import Homework, HomeworkStatistics, Question
    from courses.models.project import PeerReview, Project, ProjectSubmission, ProjectVote

    _connect(_homework_write, (Homework, Question, HomeworkStatistics), "homework-stats")
    _connect(_project_write, (Project, ProjectSubmission, ProjectVote, PeerReview), "project-list")
