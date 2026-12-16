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


def _should_return_autocommit_lsn(connection: Any) -> bool:
    from core import db_router

    return (
        connection.alias == "default"
        and not connection.in_atomic_block
        and connection.vendor == "postgresql"
        and "replica" in db_router.settings.DATABASES
    )


def _note_primary_autocommit_lsn(connection: Any, raw_lsn: Any) -> None:
    """Cache the WAL insert LSN from an autocommitted primary write for ``_dtc_rw``."""

    from core import db_router

    if not _should_return_autocommit_lsn(connection):
        return
    value = str(raw_lsn or "").upper()
    if db_router._LSN_RE.fullmatch(value):
        db_router._committed_lsn.set(value)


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
        # First-link OAuth revokes every other session for the user in the
        # same write that creates the new one (no standby SELECT first).
        self._flushed_other_user_id: int | None = None
        # ``accounts.identity.link_succeeded`` audit rides in the same write
        # as the session so a first link costs no extra primary statement.
        # Redacted in the view (same validation as ``record_audit_event``),
        # written here.
        self._deferred_audit: dict[str, Any] | None = None

    def load(self) -> dict[str, Any]:
        """Read only the signed payload, without compiling a queryset or building a model."""
        if not self.session_key:
            return {}
        connection = connections[router.db_for_read(self.model)]
        table = connection.ops.quote_name(self.model._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT session_data FROM {table} WHERE session_key = %s AND expire_date > %s",
                [self.session_key, connection.ops.adapt_datetimefield_value(timezone.now())],
            )
            row = cursor.fetchone()
        if row is None:
            self._session_key = None
            return {}
        return self.decode(row[0])

    def load_session_member(self, *, lean: bool) -> Any:
        """Load a fresh session and candidate account in one read.

        UserSession is an index, not proof of identity. The session data must
        exist and be unexpired, and Django still checks the decoded backend,
        user id and password hash. A missing mapping uses the usual loader.
        """
        from django.db.models import Subquery

        from accounts.models import User

        if not self.session_key or hasattr(self, "_session_cache"):
            return None
        using = router.db_for_read(self.model)
        if using != router.db_for_read(User):
            return None
        active = self.model.objects.filter(
            session_key=self.session_key, expire_date__gt=timezone.now()
        )
        users = User._default_manager.using(using).select_related("identity")
        if lean:
            users = users.only(
                "pk", "password", "email", "is_active", "is_staff", "is_superuser", "identity"
            )
        else:
            # Match DurableAccountBackend for pages that read the learner profile.
            users = users.select_related("learner_profile")
        try:
            candidate = users.annotate(
                _live_session_data=Subquery(active.values("session_data"))
            ).get(tracked_sessions__session_key=self.session_key)
        except User.DoesNotExist:
            return None
        encoded = candidate._live_session_data
        del candidate._live_session_data
        if encoded is None:
            return None
        self._session_cache = self.decode(encoded)
        return candidate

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

    def defer_flush_other_sessions(self, user_id: int) -> bool:
        """Revoke every other session for ``user_id`` in the deferred write.

        First-link OAuth used to SELECT the stale keys on the standby and
        DELETE them in the activation transaction (one standby read plus up
        to two primary writes).  Deleting by ``user_id`` directly in the
        session's own write revokes the same rows with no standby read and
        no extra primary statement: the CTE already writes the session, so
        the two DELETEs ride along.  A concurrent sign-in minted between the
        link and this write survives, the same window the guarded identity
        updates already accept.
        """

        if not self._cycled:
            return False
        self._flushed_other_user_id = user_id
        return True

    def defer_audit_event(self, **fields: Any) -> bool:
        """Write one ``core.auditevent`` row in the deferred write.

        ``fields`` are the already-validated, already-redacted columns for
        ``AuditEvent.objects.create`` (see ``core.audit.record_audit_event``)
        except ``id``/``created_at``, which the database fills.  The audit
        lands atomically with the session: a 5xx that never saves the session
        writes neither, so a link that never signed anyone in leaves no
        success trail.
        """

        if not self._cycled:
            return False
        self._deferred_audit = dict(fields)
        return True

    def save(self, must_create: bool = False) -> None:
        if self._cycled:
            return self._save_cycled()
        if self.session_key is None:
            return self.create()
        using = router.db_for_write(self.model)
        if transaction.get_connection(using).in_atomic_block:
            return super().save(must_create=must_create)
        connection = connections[using]
        if _should_return_autocommit_lsn(connection) and self._save_plain_returning_lsn(
            using, must_create=must_create
        ):
            return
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

    def _save_plain_returning_lsn(self, using: str, *, must_create: bool) -> bool:
        """A plain (non-cycled) save that also returns the pin LSN, on PostgreSQL.

        The welcome POST's last write is the response session save; folding
        ``pg_current_wal_insert_lsn()`` into it lets the read-your-writes
        middleware reuse ``_committed_lsn`` instead of a separate
        ``SELECT pg_current_wal_lsn()`` round trip (intake 00087aae).  Returns
        ``False`` when the shape does not apply so the caller keeps the stock
        path (SQLite/tests run here).  Stock error semantics are preserved:
        a colliding ``must_create`` raises ``CreateError``, an ``UPDATE`` of a
        vanished row raises ``UpdateError``.
        """

        if not combined_cycle_write(using):
            return False
        connection = connections[using]
        data = self._get_session(no_load=must_create)  # type: ignore[attr-defined]
        obj = self.create_model_instance(data)
        ops = connection.ops
        table = ops.quote_name(self.model._meta.db_table)
        session_data = obj.session_data
        expire_date = ops.adapt_datetimefield_value(obj.expire_date)
        try:
            with connection.cursor() as cursor:
                if must_create:
                    cursor.execute(
                        f"INSERT INTO {table} (session_key, session_data, expire_date) "
                        "VALUES (%s, %s, %s) "
                        "RETURNING pg_current_wal_insert_lsn()::text",
                        [obj.session_key, session_data, expire_date],
                    )
                    row = cursor.fetchone()
                    if row and row[0]:
                        _note_primary_autocommit_lsn(connection, row[0])
                    return True
                cursor.execute(
                    f"UPDATE {table} SET session_data = %s, expire_date = %s "
                    "WHERE session_key = %s "
                    "RETURNING pg_current_wal_insert_lsn()::text",
                    [session_data, expire_date, obj.session_key],
                )
                row = cursor.fetchone()
        except IntegrityError as error:
            if must_create:
                raise CreateError from error
            raise
        if row is None:
            raise UpdateError
        if row[0]:
            _note_primary_autocommit_lsn(connection, row[0])
        return True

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
        self._flushed_other_user_id = None
        self._deferred_audit = None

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
        if self._flushed_other_user_id is not None:
            self._flush_other_sessions_sequential(using)
        if self._deferred_audit is not None:
            self._insert_deferred_audit_sequential(using)
        if self._stamped_user is not None:
            self._stamped_user.save(update_fields=["last_login"])

    def _flush_other_sessions_sequential(self, using: str) -> None:
        """SQLite fallback for ``defer_flush_other_sessions`` (tests/local)."""

        from accounts.models import UserSession

        user_id = self._flushed_other_user_id
        assert user_id is not None
        stale_keys = list(
            UserSession.objects.using(using)
            .filter(user_id=user_id)
            .exclude(session_key=self.session_key)
            .values_list("session_key", flat=True)
        )
        if not stale_keys:
            return
        self.model.objects.filter(session_key__in=stale_keys)._raw_delete(using)
        UserSession.objects.filter(session_key__in=stale_keys)._raw_delete(using)

    def _insert_deferred_audit_sequential(self, using: str) -> None:
        """SQLite fallback for ``defer_audit_event`` (tests/local)."""

        from core.models import AuditEvent

        fields = self._deferred_audit
        assert fields is not None
        AuditEvent.objects.using(using).create(**fields)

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
        # cycle_key already picked the key. Keep Django's signing and expiry
        # semantics without constructing a Session just to unpack it again.
        key = self._get_or_create_session_key()  # type: ignore[attr-defined]
        payload = self.encode(self._get_session(no_load=True))  # type: ignore[attr-defined]
        expiry = self.get_expiry_date()
        sessions = ops.quote_name(self.model._meta.db_table)
        mappings = ops.quote_name(UserSession._meta.db_table)
        clauses: list[str] = []
        params: list[Any] = []
        if self._replaced_key:
            clauses.append(f"retired AS (DELETE FROM {sessions} WHERE session_key = %s)")
            params.append(self._replaced_key)
            if self._retired_user_mapping and self._replaced_key != key:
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
                    key,
                    ops.adapt_datetimefield_value(timezone.now()),
                ]
            )
        flushed_user_id = self._flushed_other_user_id
        if flushed_user_id is not None:
            # Revoke every other session for the user in the same statement:
            # no standby SELECT first, no extra primary round trip.  The new
            # key is excluded so the row this statement inserts survives.
            clauses.append(
                f"flushed_sessions AS (DELETE FROM {sessions} WHERE session_key IN "
                f"(SELECT session_key FROM {mappings} WHERE user_id = %s "
                "AND session_key != %s))"
            )
            params.extend([flushed_user_id, key])
            clauses.append(
                f"flushed_mappings AS (DELETE FROM {mappings} WHERE user_id = %s "
                "AND session_key != %s)"
            )
            params.extend([flushed_user_id, key])
        stamped = self._stamped_user
        if stamped is not None:
            users = ops.quote_name(type(stamped)._meta.db_table)
            clauses.append(f"stamped AS (UPDATE {users} SET last_login = %s WHERE id = %s)")
            params.extend([ops.adapt_datetimefield_value(stamped.last_login), stamped.pk])
        deferred_audit = self._deferred_audit
        if deferred_audit is not None:
            from core.models import AuditEvent

            audit_table = ops.quote_name(AuditEvent._meta.db_table)
            # Columns match ``core.audit.record_audit_event`` (redacted in the
            # view); ``id`` and ``created_at`` are filled here.
            import uuid as _uuid

            audit_id = _uuid.uuid4()
            now = timezone.now()
            audit_fields = [
                "id",
                "actor_id",
                "actor_ref",
                "api_principal_id",
                "action",
                "target_type",
                "target_id",
                "target_label",
                "outcome",
                "request_id",
                "correlation_id",
                "job_id",
                "idempotency_key_hash",
                "changes",
                "metadata",
                "source_ip_class",
                "created_at",
            ]
            audit_columns = ", ".join(ops.quote_name(f) for f in audit_fields)
            placeholders = ", ".join(["%s"] * len(audit_fields))
            clauses.append(
                f"audit AS (INSERT INTO {audit_table} ({audit_columns}) VALUES ({placeholders}))"
            )
            import json as _json

            def _dump(value: Any) -> str:
                return _json.dumps(value, sort_keys=True, separators=(",", ":"))

            params.extend(
                [
                    str(audit_id),
                    deferred_audit.get("actor_id"),
                    deferred_audit.get("actor_ref", ""),
                    deferred_audit.get("api_principal_id"),
                    deferred_audit.get("action", ""),
                    deferred_audit.get("target_type", ""),
                    deferred_audit.get("target_id"),
                    deferred_audit.get("target_label", ""),
                    deferred_audit.get("outcome", ""),
                    deferred_audit.get("request_id", ""),
                    deferred_audit.get("correlation_id", ""),
                    deferred_audit.get("job_id", ""),
                    deferred_audit.get("idempotency_key_hash", ""),
                    _dump(deferred_audit.get("changes", {})),
                    _dump(deferred_audit.get("metadata", {})),
                    deferred_audit.get("source_ip_class", ""),
                    ops.adapt_datetimefield_value(now),
                ]
            )
        return_lsn = _should_return_autocommit_lsn(connection)
        prefix = f"WITH {', '.join(clauses)} " if clauses else ""
        returning = " RETURNING pg_current_wal_insert_lsn()::text" if return_lsn else ""
        sql = (
            f"{prefix}INSERT INTO {sessions} (session_key, session_data, expire_date) "
            f"VALUES (%s, %s, %s){returning}"
        )
        params.extend([key, payload, ops.adapt_datetimefield_value(expiry)])
        row = None
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                if return_lsn:
                    row = cursor.fetchone()
        except IntegrityError as error:
            raise CreateError from error
        if return_lsn and row and row[0]:
            _note_primary_autocommit_lsn(connection, row[0])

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
