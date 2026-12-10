"""Argon2id at an OWASP configuration, and hash upgrades that log nobody out.

Hasher (intake 9faef1b6).  The OWASP Password Storage Cheat Sheet lists five
Argon2id configurations that "provide an equal level of defense", trading CPU
for memory: m=46 MiB t=1, m=19 MiB t=2, m=12 MiB t=3, m=9 MiB t=4 and
m=7 MiB t=5, all with p=1.  Measured in the production web container on
2026-12-08 (verify median, 2 x 60 interleaved runs): 19 MiB/t=2 43 ms,
12 MiB/t=3 37 ms, 9 MiB/t=4 35 ms, 7 MiB/t=5 31 ms, 46 MiB/t=1 114 ms; Django's
default (100 MiB, t=2, p=8), used before, 278 ms.  The fastest OWASP variant
is used.  The algorithm name stays ``argon2``, so every stored Argon2 hash,
whatever its parameters, still verifies with the parameters embedded in it,
and ``must_update`` rehashes it on the member's next successful login.

Session continuity.  Django signs each logged-in session with an HMAC of the
stored password hash, so the rehash done inside ``check_password`` silently
logged the member out of every other browser.  A rehash is a re-encoding of
the same password, not a password change, so
``restamp_sessions_after_rehash`` re-signs exactly the sessions that were
valid under the old hash.  A real password change does not go through it and
still invalidates other sessions.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.hashers import Argon2PasswordHasher

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

logger = logging.getLogger(__name__)


class OwaspArgon2idPasswordHasher(Argon2PasswordHasher):
    """Argon2id, OWASP configuration m=7168 KiB (7 MiB), t=5, p=1."""

    time_cost = 5
    memory_cost = 7168
    parallelism = 1


def restamp_sessions_after_rehash(user: AbstractBaseUser, previous_session_hash: str) -> int:
    """Re-sign the member's sessions that were valid under the old hash.

    Only sessions that belong to this user (``_auth_user_id``) and carry the
    old session hash are touched; anything else is left for Django to reject
    as before.  Sessions are found through ``accounts.UserSession``, which
    maps every session created by a login; ``accounts.session_store`` reads
    and writes the same table and encoding as Django's database store.
    Returns the number re-signed.  Never raises: a failure here must not
    fail the login that triggered it.
    """

    from accounts.models import UserSession
    from accounts.session_store import SessionStore

    new_session_hash = user.get_session_auth_hash()
    if new_session_hash == previous_session_hash:
        return 0
    restamped = 0
    try:
        keys = list(
            UserSession.objects.filter(user_id=user.pk).values_list("session_key", flat=True)
        )
        for key in keys:
            session = SessionStore(session_key=key)
            if str(session.get(SESSION_KEY)) != str(user.pk):
                continue
            if session.get(HASH_SESSION_KEY) != previous_session_hash:
                continue
            session[HASH_SESSION_KEY] = new_session_hash
            session.save()
            restamped += 1
    except Exception:
        logger.exception("password_rehash_session_restamp_failed")
    return restamped
