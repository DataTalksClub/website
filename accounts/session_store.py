"""Database sessions with fewer round trips to the primary (intakes 9faef1b6, 921b7eb3).

Same table, same encoding, same keys as ``django.contrib.sessions.backends.db``
-- a session written by either store is read by the other -- but a sign-in
spends one statement on the session instead of nine.  The primary database
is a network hop away from the web containers (several ms per round trip), so
every statement is visible in the sign-in latency.

- A new key is not pre-checked with ``SELECT ... EXISTS``.  ``create()``
  already retries when the ``INSERT`` hits the primary-key constraint, which is
  the check that actually guarantees uniqueness; the pre-check only raced it.
- Outside a transaction a save is one autocommitted statement.  Django wraps
  it in ``atomic()`` so a failed ``INSERT`` cannot poison an enclosing
  transaction; with no enclosing transaction that wrapper only adds ``BEGIN``
  and ``COMMIT`` round trips.  Inside one, the stock behaviour is kept.
- ``delete()`` is a single ``DELETE ... WHERE session_key = %s`` instead of a
  ``SELECT`` of the row followed by its ``DELETE`` in a transaction.  It skips
  the ``post_delete`` signal for sessions; the only receivers are the global
  page-cache and TTL-cache invalidators, and both ignore the sessions table.
- ``cycle_key()`` (``login()`` calls it) picks the new key in memory and
  writes nothing.  The next ``save()`` -- the session middleware's, at the
  response -- inserts the new row with its final data, deletes the old row
  and records the ``accounts.UserSession`` mapping that ``login()``'s
  receiver deferred to it (``defer_user_mapping``), and the ``last_login``
  stamp of the login's other receiver (``defer_last_login``).  On PostgreSQL that is
  one statement (a data-modifying ``WITH``); elsewhere it is the insert, the
  delete and the mapping in turn.  Stock Django spent an ``INSERT`` of the
  new row with the old data, a ``DELETE`` of the old row, the mapping
  ``INSERT``, the ``last_login`` ``UPDATE`` and a response ``UPDATE``
  (intake 921b7eb3).

Session fixation protection is unchanged.  The authenticated data is only
ever written under the new key, and the old row is deleted in the same write
that creates the new one, so the pre-login key never carries a signed-in
session and is gone once the response is sent.  A response that is not
saved (a 5xx) writes neither: the old session stays anonymous, as it was.
"""

from __future__ import annotations

from typing import Any

from django.contrib.sessions.backends.base import VALID_KEY_CHARS, CreateError, UpdateError
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.db import DatabaseError, IntegrityError, connections, router, transaction
from django.db.models.signals import post_save
from django.utils import timezone
from django.utils.crypto import get_random_string

#: Attempts at a fresh key when the deferred insert collides (``create()``
#: retries without bound; a 32-character key collides in practice never).
_CYCLED_KEY_ATTEMPTS = 10


def combined_cycle_write(using: str) -> bool:
    """Whether the deferred sign-in write is one statement on ``using``.

    PostgreSQL runs data-modifying ``WITH`` clauses; SQLite (tests, local
    runs) writes the same three rows in three statements.
    """

    connection = connections[using]
    return connection.vendor == "postgresql"


class SessionStore(DatabaseSessionStore):
    def __init__(self, session_key: str | None = None) -> None:
        super().__init__(session_key)
        # ``cycle_key()`` ran and nothing is written yet: the stored key the
        # new one replaces (``None`` for a session that was never stored)
        # and the user id to map the new key to.
        self._cycled = False
        self._replaced_key: str | None = None
        self._retired_user_mapping = False
        self._mapped_user_id: int | None = None
        self._stamped_user: Any = None

    def _get_new_session_key(self) -> str:
        # 32 characters from a 36-letter alphabet; a collision is caught by
        # the INSERT's unique constraint and retried in ``create()``.
        return get_random_string(32, VALID_KEY_CHARS)

    def cycle_key(self) -> None:
        data = self._session  # type: ignore[attr-defined]
        if not self._cycled:
            # A second cycle before the write still replaces the stored row.
            self._replaced_key = self.session_key
        self._session_key = self._get_new_session_key()
        self._session_cache = data
        self._cycled = True
        self.modified = True

    def defer_retire_user_mapping(self) -> bool:
        """Defer removing the pre-login ``UserSession`` row to the cycled write."""

        if self._replaced_key or self.session_key:
            self._retired_user_mapping = True
            return True
        return False

    def prepare_relogin(self) -> None:
        """Clear an authenticated session in memory; retire its DB rows on cycle write."""

        if not self._cycled:
            self._replaced_key = self.session_key
        if self._replaced_key:
            self._retired_user_mapping = True
        self._session_cache = {}
        self._session_key = self._get_new_session_key()
        self._cycled = True
        self.modified = True

    def defer_user_mapping(self, user_id: int) -> bool:
        """Record ``session key -> user_id`` with the deferred write, if one is pending."""

        if not self._cycled:
            return False
        self._mapped_user_id = user_id
        return True

    def defer_last_login(self, user: Any) -> bool:
        """Write ``user.last_login`` (already set in memory) with the deferred write."""

        if not self._cycled or getattr(user, "pk", None) is None:
            return False
        self._stamped_user = user
        return True

    def save(self, must_create: bool = False) -> None:
        if self._cycled:
            return self._save_cycled()
        if self.session_key is None:
            return self.create()
        using = router.db_for_write(self.model)
        if transaction.get_connection(using).in_atomic_block:
            return super().save(must_create=must_create)
        # Same call as the stock ``save()``; django-stubs omit the private helper.
        data = self._get_session(no_load=must_create)  # type: ignore[attr-defined]
        obj = self.create_model_instance(data)
        try:
            obj.save(force_insert=must_create, force_update=not must_create, using=using)
        except IntegrityError as error:
            if must_create:
                raise CreateError from error
            raise
        except DatabaseError as error:
            if not must_create:
                raise UpdateError from error
            raise

    def _save_cycled(self) -> None:
        using = router.db_for_write(self.model)
        for _attempt in range(_CYCLED_KEY_ATTEMPTS):
            try:
                self._write_cycled(using)
            except CreateError:
                self._session_key = self._get_new_session_key()
                continue
            break
        else:
            raise CreateError("no free session key")
        stamped = self._stamped_user
        self._forget_cycle()
        if stamped is not None and combined_cycle_write(using):
            # What ``user.save(update_fields=["last_login"])`` would have sent.
            post_save.send(
                sender=type(stamped),
                instance=stamped,
                created=False,
                update_fields=frozenset({"last_login"}),
                raw=False,
                using=using,
            )

    def _forget_cycle(self) -> None:
        self._cycled = False
        self._replaced_key = None
        self._retired_user_mapping = False
        self._mapped_user_id = None
        self._stamped_user = None

    def _write_cycled(self, using: str) -> None:
        connection = transaction.get_connection(using)
        if combined_cycle_write(using):
            if connection.in_atomic_block:
                # A failed statement must not poison the caller's transaction.
                with transaction.atomic(using=using):
                    self._write_cycled_statement(using)
            else:
                self._write_cycled_statement(using)
            return
        # Sequential fallback (SQLite): insert the new row, then retire the old one.
        if connection.in_atomic_block:
            with transaction.atomic(using=using):
                self._insert_cycled_row(using)
        else:
            self._insert_cycled_row(using)
        if self._replaced_key:
            self.delete(self._replaced_key)
            if self._retired_user_mapping and self._replaced_key != self.session_key:
                from accounts.models import UserSession

                UserSession.objects.filter(session_key=self._replaced_key)._raw_delete(using)
        if self._mapped_user_id is not None:
            from accounts.signals import _map_session_to_user

            _map_session_to_user(str(self.session_key), self._mapped_user_id)
        if self._stamped_user is not None:
            self._stamped_user.save(update_fields=["last_login"])

    def _insert_cycled_row(self, using: str) -> None:
        obj = self.create_model_instance(self._get_session(no_load=True))  # type: ignore[attr-defined]
        try:
            obj.save(force_insert=True, using=using)
        except IntegrityError as error:
            raise CreateError from error

    def _write_cycled_statement(self, using: str) -> None:
        from accounts.models import UserSession

        connection = connections[using]
        ops = connection.ops
        obj = self.create_model_instance(self._get_session(no_load=True))  # type: ignore[attr-defined]
        sessions = ops.quote_name(self.model._meta.db_table)
        mappings = ops.quote_name(UserSession._meta.db_table)
        clauses: list[str] = []
        params: list[Any] = []
        if self._replaced_key:
            clauses.append(f"retired AS (DELETE FROM {sessions} WHERE session_key = %s)")
            params.append(self._replaced_key)
            if self._retired_user_mapping and self._replaced_key != obj.session_key:
                clauses.append(
                    f"retired_mapping AS (DELETE FROM {mappings} WHERE session_key = %s)"
                )
                params.append(self._replaced_key)
        if self._mapped_user_id is not None:
            clauses.append(
                f"mapped AS (INSERT INTO {mappings} (user_id, session_key, created_at) "
                "VALUES (%s, %s, %s) ON CONFLICT (session_key) "
                "DO UPDATE SET user_id = excluded.user_id)"
            )
            params.extend(
                [
                    self._mapped_user_id,
                    obj.session_key,
                    ops.adapt_datetimefield_value(timezone.now()),
                ]
            )
        stamped = self._stamped_user
        if stamped is not None:
            users = ops.quote_name(type(stamped)._meta.db_table)
            clauses.append(f"stamped AS (UPDATE {users} SET last_login = %s WHERE id = %s)")
            params.extend([ops.adapt_datetimefield_value(stamped.last_login), stamped.pk])
        prefix = f"WITH {', '.join(clauses)} " if clauses else ""
        sql = (
            f"{prefix}INSERT INTO {sessions} (session_key, session_data, expire_date) "
            "VALUES (%s, %s, %s)"
        )
        params.extend(
            [obj.session_key, obj.session_data, ops.adapt_datetimefield_value(obj.expire_date)]
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
        except IntegrityError as error:
            raise CreateError from error

    def delete(self, session_key: str | None = None) -> None:
        if session_key is None:
            if self._cycled:
                # The new key was never written; retire the stored one.
                replaced = self._replaced_key
                retire_mapping = self._retired_user_mapping
                self._forget_cycle()
                if replaced:
                    self.delete(replaced)
                    if retire_mapping:
                        from accounts.models import UserSession

                        using = router.db_for_write(UserSession)
                        UserSession.objects.filter(session_key=replaced)._raw_delete(using)
                return
            if self.session_key is None:
                return
            session_key = self.session_key
        using = router.db_for_write(self.model)
        self.model.objects.filter(session_key=session_key)._raw_delete(using)
