"""Database sessions with fewer round trips to the primary (intake 9faef1b6).

Same table, same encoding, same keys as ``django.contrib.sessions.backends.db``
-- a session written by either store is read by the other -- but each sign-in
spends three statements on the session instead of nine.  The primary database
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
"""

from __future__ import annotations

from django.contrib.sessions.backends.base import VALID_KEY_CHARS, CreateError, UpdateError
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore
from django.db import DatabaseError, IntegrityError, router, transaction
from django.utils.crypto import get_random_string


class SessionStore(DatabaseSessionStore):
    def _get_new_session_key(self) -> str:
        # 32 characters from a 36-letter alphabet; a collision is caught by
        # the INSERT's unique constraint and retried in ``create()``.
        return get_random_string(32, VALID_KEY_CHARS)

    def save(self, must_create: bool = False) -> None:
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

    def delete(self, session_key: str | None = None) -> None:
        if session_key is None:
            if self.session_key is None:
                return
            session_key = self.session_key
        using = router.db_for_write(self.model)
        self.model.objects.filter(session_key=session_key)._raw_delete(using)
