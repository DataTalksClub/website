"""Primary-DB, standby-routing, and Redis command budgets for management API auth."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import Any, cast
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.cache.backends.redis import RedisCache
from django.db import connection, connections
from django.db import router as django_router
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.development_owner import bootstrap_development_owner
from accounts.studio_roles import MANAGE_API_CREDENTIALS
from accounts_ext.models import IdentityState
from core import db_router
from core.bootstrap import RuntimeEnvironment
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
from core.models import AuditEvent
from management_api import authentication
from management_auth import rate_counters
from management_auth.constants import (
    ADAPTIVE_RATE_LIMIT,
    LAST_USED_WRITE_INTERVAL,
    WRITE_RATE_LIMIT,
)
from management_auth.models import APICredential, APIPrincipal, APIRateAdmission
from management_auth.rate_counters import (
    _AUTH_CHECK_SCRIPT,
    _AUTH_FINISH_SCRIPT,
    _DECR_COUNTER_SCRIPT,
    _RESERVE_COUNTER_SCRIPT,
    VERIFIED_TTL_SECONDS,
)
from management_auth.rate_limits import adaptive_counter_name
from management_auth.services import (
    issue_credential_once,
    note_credential_used,
    replace_principal_permissions,
    revoke_credential,
    rotate_credential_once,
    set_principal_active,
)
from management_auth.tokens import verify_secret

OWNER_EMAIL = "speed-budget-owner@example.test"
OWNER_PASSWORD = "speed-budget-owner-password-187"
HEALTH = "/api/v1/admin/health"


class FakeManagementRedisClient:
    """In-memory Redis Lua script & command emulator recording every round trip."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.commands: list[str] = []
        self.verified_expirations: dict[str, int] = {}

    def reset_commands(self) -> None:
        self.commands.clear()

    def get(self, key: str) -> bytes | None:
        self.commands.append("GET")
        value = self.data.get(str(key))
        return value.encode() if value is not None else None

    def set(
        self,
        key: str,
        value: Any,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        del ex
        self.commands.append("SET_NX" if nx else "SET")
        k = str(key)
        if nx and k in self.data:
            return False
        raw = value.decode() if isinstance(value, bytes) else str(value)
        self.data[k] = raw
        return True

    def exists(self, *keys: str) -> int:
        self.commands.append("EXISTS")
        return sum(1 for k in keys if str(k) in self.data)

    def incr(self, key: str, amount: int = 1) -> int:
        self.commands.append("INCRBY")
        k = str(key)
        total = int(self.data.get(k, "0")) + int(amount)
        self.data[k] = str(total)
        return total

    def flushdb(self) -> None:
        self.data.clear()
        self.verified_expirations.clear()

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        self.commands.append("EVAL")
        keys = [str(k) for k in keys_and_args[:numkeys]]
        argv = [int(a) for a in keys_and_args[numkeys:]]

        if script == _AUTH_CHECK_SCRIPT:
            assert numkeys == 3 and len(argv) == 6
            _ttl, adapt_limit, do_admit, admit_cost, admit_limit, verified_ttl = argv
            if self.data.get(keys[0]) == "1":
                self.verified_expirations[keys[0]] = verified_ttl
                if do_admit == 1:
                    raw = self.data.get(keys[2])
                    cur = int(raw) if raw is not None else 0
                    if cur + admit_cost > admit_limit:
                        return [3, cur + admit_cost, 0]
                    total = cur + admit_cost
                    self.data[keys[2]] = str(total)
                    return [2, total, 1]
                return [2, 0, 0]
            adapt_raw = self.data.get(keys[1])
            adapt_cur = int(adapt_raw) if adapt_raw is not None else 0
            if adapt_cur + 1 > adapt_limit:
                return [5, adapt_cur + 1, 0]
            failures = adapt_cur + 1
            self.data[keys[1]] = str(failures)
            return [4, failures, 0]

        if script == _AUTH_FINISH_SCRIPT:
            assert numkeys == 3 and len(argv) == 5
            verified_ttl, do_admit, admit_cost, _admit_ttl, admit_limit = argv
            if keys[0] in self.data:
                cur = int(self.data[keys[0]])
                if cur > 0:
                    self.data[keys[0]] = str(cur - 1)
            self.data[keys[1]] = "1"
            self.verified_expirations[keys[1]] = verified_ttl
            if do_admit == 1:
                raw = self.data.get(keys[2])
                cur = int(raw) if raw is not None else 0
                if cur + admit_cost > admit_limit:
                    return [0, cur + admit_cost]
                total = cur + admit_cost
                self.data[keys[2]] = str(total)
                return [1, total]
            return [1, 0]

        if script == _RESERVE_COUNTER_SCRIPT:
            assert numkeys == 1 and len(argv) == 3
            amount, _ttl, limit = argv
            raw = self.data.get(keys[0])
            cur = int(raw) if raw is not None else 0
            if limit > 0 and cur + amount > limit:
                return [cur + amount, 0]
            total = cur + amount
            self.data[keys[0]] = str(total)
            return [total, 1]

        if script == _DECR_COUNTER_SCRIPT:
            assert numkeys == 1 and len(argv) == 1
            if keys[0] in self.data:
                self.data[keys[0]] = str(int(self.data[keys[0]]) - argv[0])
                return int(self.data[keys[0]])
            return 0

        raise AssertionError(f"Unexpected Lua script: {script!r}")


@contextmanager
def stub_management_redis() -> Iterator[FakeManagementRedisClient]:
    cache = RedisCache("redis://127.0.0.1:6379/0", {"KEY_PREFIX": "dtc:test:management_rate"})
    fake = FakeManagementRedisClient()
    cast(Any, cache)._cache.get_client = lambda key=None, *, write=False: fake
    rate_counters.reset_outage_backoff()
    with mock.patch.object(rate_counters, "_backend", return_value=cache):
        yield fake


class _TestCaseReplicaRouter(db_router.PrimaryReplicaRouter):
    """Discount only ``TestCase``'s outer wrapper transactions when routing reads."""

    def __init__(self, outer_atomic_depth: int) -> None:
        self._outer_atomic_depth = outer_atomic_depth

    def db_for_read(self, model: type[Any], **hints: Any) -> str:
        if (
            "replica" in db_router.settings.DATABASES
            and db_router._use_replica.get()
            and not db_router._wrote_in_request.get()
            and len(connections["default"].atomic_blocks) <= self._outer_atomic_depth
        ):
            return "replica"
        return "default"


@contextmanager
def simulated_replica_routing() -> Iterator[dict[str, list[str]]]:
    """Activate ``PrimaryReplicaRouter`` and record SQL statements by chosen alias."""

    recorded: dict[str, list[str]] = {"default": [], "replica": []}
    outer_depth = len(connections["default"].atomic_blocks)
    chosen_read_alias = {"alias": "default"}

    class RecordingRouter(_TestCaseReplicaRouter):
        def db_for_read(self, model: type[Any], **hints: Any) -> str:
            chosen = super().db_for_read(model, **hints)
            chosen_read_alias["alias"] = chosen
            if model is APICredential:
                return chosen
            return "default"

    orig_load = authentication._load_credential

    def recording_load(
        prefix: str,
        *,
        using: str,
        required_permission: str | None = None,
    ) -> APICredential | None:
        chosen_read_alias["alias"] = using
        return orig_load(
            prefix,
            using="default",
            required_permission=required_permission,
        )

    def wrapper(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if db_router._is_write_sql(sql) or "pg_current_wal_lsn" in sql:
            recorded["default"].append(sql)
        else:
            bucket = "replica" if chosen_read_alias["alias"] == "replica" else "default"
            recorded[bucket].append(sql)
        return execute(sql, params, many, context)

    databases = {**settings.DATABASES, "replica": settings.DATABASES["default"]}
    with (
        mock.patch.object(db_router.settings, "DATABASES", databases),
        mock.patch.dict(django_router.__dict__, {"routers": [RecordingRouter(outer_depth)]}),
        mock.patch.object(authentication, "_load_credential", side_effect=recording_load),
        connection.execute_wrapper(wrapper),
    ):
        yield recorded


@override_settings(RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST)
class ManagementAuthSpeedBudgetTests(TestCase):
    def setUp(self) -> None:
        rate_counters.clear_all()
        window_start = float(int(time.time()) // 60 * 60)
        frozen = mock.Mock(time=lambda: window_start, monotonic=time.monotonic)
        clock = mock.patch.object(rate_counters, "time", frozen)
        clock.start()
        self.addCleanup(clock.stop)

        bootstrap_development_owner(
            email=OWNER_EMAIL,
            password=OWNER_PASSWORD,
            reset_password=False,
            allow_test=True,
        )
        self.human = APIPrincipal.objects.get(kind=APIPrincipal.Kind.HUMAN)
        self.service = APIPrincipal.objects.get(kind=APIPrincipal.Kind.SERVICE)
        # Match production shape: grant human permission via group, not direct user_permissions.
        studio_perm = Permission.objects.get(
            content_type__app_label="core",
            codename="access_studio",
        )
        assert self.human.user is not None
        self.human.user.user_permissions.remove(studio_perm)
        group, _ = Group.objects.get_or_create(name="speed-studio-admins")
        group.permissions.add(studio_perm)
        self.human.user.groups.add(group)

        issued = issue_credential_once(
            actor_principal=self.human,
            target_principal_id=self.human.id,
            name="Speed budget actor",
            scopes=(
                "studio.home.read",
                "management.credentials.create",
            ),
            idempotency_key="speed-budget-actor",
            actor_permission=MANAGE_API_CREDENTIALS,
            created_by=self.human.user,
        )
        self.token = str(issued.response["token"])
        self.credential = APICredential.objects.get(id=issued.response["credential_id"])

    def tearDown(self) -> None:
        rate_counters.clear_all()

    def get(self, path: str = HEALTH, *, token: str | None = None):
        return self.client.get(path, HTTP_AUTHORIZATION=f"Bearer {token or self.token}")

    def test_locmem_verified_marker_slides_and_expires_after_idle_hour(self) -> None:
        credential_id = self.credential.pk
        digest = self.credential.secret_digest
        secret = "test-secret"
        rate_counters.clear_all()
        with mock.patch("time.time") as clock:
            clock.return_value = 10_000
            rate_counters.remember_verified(
                credential_id=credential_id, secret_digest=digest, secret=secret
            )
            for elapsed in (900, 1800, 2700, 3600, 4500):
                clock.return_value = 10_000 + elapsed
                result = rate_counters.check_auth_and_admit(
                    credential_id=credential_id,
                    secret_digest=digest,
                    secret=secret,
                    adaptive_name="poller",
                    adaptive_limit=10,
                    now=elapsed,
                )
                self.assertEqual(result.status, rate_counters.AuthCheckStatus.VERIFIED)
            clock.return_value += 3600
            self.assertFalse(
                rate_counters.recently_verified(
                    credential_id=credential_id, secret_digest=digest, secret=secret
                )
            )
        self.assertEqual(VERIFIED_TTL_SECONDS, 3600)

    def test_last_used_is_fresh_at_the_fifteen_minute_poll(self) -> None:
        now = timezone.now()
        last_used = now - timedelta(minutes=15)
        APICredential.objects.filter(pk=self.credential.pk).update(last_used_at=last_used)

        with stub_management_redis() as redis_client:
            self.assertEqual(self.get().status_code, 200)
            redis_client.reset_commands()
            with simulated_replica_routing() as sql:
                response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sql["default"]), 1, sql["default"])
        self.assertEqual(redis_client.commands, ["EVAL"])
        self.credential.refresh_from_db()
        self.assertEqual(self.credential.last_used_at, last_used)
        self.assertEqual(LAST_USED_WRITE_INTERVAL, timedelta(hours=1))

    def test_warm_admin_get_runs_one_primary_sql_zero_standby_auth_sql_and_one_redis_eval(
        self,
    ) -> None:
        with stub_management_redis() as redis_client:
            # First call verifies secret via PBKDF2 and stamps last_used_at.
            self.assertEqual(self.get().status_code, 200)
            self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, self.client.cookies)

            redis_client.reset_commands()
            (verified_key,) = redis_client.verified_expirations
            self.assertEqual(redis_client.verified_expirations[verified_key], 3600)
            redis_client.verified_expirations[verified_key] = 2700
            with simulated_replica_routing() as sql:
                response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(redis_client.verified_expirations[verified_key], 3600)
        self.assertEqual(len(sql["default"]), 1, sql["default"])
        # The direct and group checks reuse the same permission ID.
        self.assertEqual(sql["default"][0].count('JOIN "django_content_type"'), 1)
        self.assertEqual(sql["replica"], [])
        self.assertEqual(redis_client.commands, ["EVAL"])

    def test_cold_verified_with_fresh_last_used_runs_two_redis_evals(self) -> None:
        APICredential.objects.filter(pk=self.credential.pk).update(last_used_at=timezone.now())
        with stub_management_redis() as redis_client:
            response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(redis_client.commands, ["EVAL", "EVAL"])

    def test_periodic_last_used_write_avoids_wal_lsn_query_and_coalesces_bursts(self) -> None:
        stale = timezone.now() - LAST_USED_WRITE_INTERVAL - timedelta(minutes=1)
        APICredential.objects.filter(pk=self.credential.pk).update(last_used_at=timezone.now())

        with (
            stub_management_redis() as redis_client,
            mock.patch.object(db_router, "primary_wal_lsn") as wal_lsn,
        ):
            # Warm verified marker first, then backdate last_used_at.
            self.assertEqual(self.get().status_code, 200)
            APICredential.objects.filter(pk=self.credential.pk).update(last_used_at=stale)
            redis_client.reset_commands()

            with simulated_replica_routing() as first_sql:
                first = self.get()

            # Simulate a second concurrent GET arriving before standby replayed last_used_at:
            stale_row = APICredential.objects.select_related(
                "principal",
                "principal__user",
                "principal__user__identity",
            ).get(pk=self.credential.pk)
            stale_row.last_used_at = stale
            stale_row._checked_permission = "core.access_studio"  # type: ignore[attr-defined]
            stale_row._has_required_permission = True  # type: ignore[attr-defined]
            redis_client.reset_commands()
            with (
                mock.patch.object(authentication, "_load_credential", return_value=stale_row),
                simulated_replica_routing() as burst_sql,
            ):
                second = self.get()

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        wal_lsn.assert_not_called()
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, first.cookies)
        self.assertEqual(len(first_sql["default"]), 2, first_sql["default"])
        self.assertTrue(first_sql["default"][0].lstrip().upper().startswith("SELECT"))
        self.assertTrue(first_sql["default"][1].lstrip().upper().startswith("UPDATE"))
        self.assertEqual(burst_sql["default"], [])
        self.assertEqual(redis_client.commands, ["EVAL", "SET_NX"])

    def test_cold_verification_refunds_only_the_original_adaptive_bucket(self) -> None:
        name = adaptive_counter_name(self.credential.prefix)
        for cache in (nullcontext(), stub_management_redis()):
            with self.subTest(cache=type(cache).__name__), cache:
                rate_counters.clear_all()

                def cross_window(secret: str, digest: str) -> bool:
                    with mock.patch.object(rate_counters.time, "time", return_value=120.0):
                        for _ in range(ADAPTIVE_RATE_LIMIT):
                            _, allowed = rate_counters.reserve(
                                name, 1, limit=ADAPTIVE_RATE_LIMIT, window_seconds=60
                            )
                            self.assertTrue(allowed)
                        # This request finishes in the next window.
                        clock.return_value = 120.0
                        return verify_secret(secret, digest)

                with (
                    mock.patch.object(rate_counters.time, "time", return_value=119.0) as clock,
                    mock.patch.object(authentication, "verify_secret", side_effect=cross_window),
                ):
                    self.assertEqual(self.get().status_code, 200)
                with mock.patch.object(rate_counters.time, "time", return_value=120.0):
                    _, allowed = rate_counters.reserve(
                        name, 1, limit=ADAPTIVE_RATE_LIMIT, window_seconds=60
                    )
                    self.assertFalse(allowed)
                with mock.patch.object(rate_counters.time, "time", return_value=119.0):
                    total, allowed = rate_counters.reserve(
                        name, 1, limit=ADAPTIVE_RATE_LIMIT, window_seconds=60
                    )
                    self.assertEqual((total, allowed), (1, True))

    def test_cache_failure_after_verification_falls_back_only_for_admission(self) -> None:
        original_backend = rate_counters._backend
        backend_calls = 0

        def fail_after_check():
            nonlocal backend_calls
            backend_calls += 1
            if backend_calls > 1:
                raise rate_counters.CounterUnavailable("cache became unavailable")
            return original_backend()

        with (
            mock.patch.object(rate_counters, "_backend", side_effect=fail_after_check),
            mock.patch.object(authentication, "verify_secret", wraps=verify_secret) as digest,
            mock.patch.object(authentication, "verify_with_adaptive_limit") as durable_adaptive,
        ):
            self.assertEqual(self.get().status_code, 200)
        digest.assert_called_once()
        durable_adaptive.assert_not_called()
        self.assertTrue(
            APIRateAdmission.objects.filter(principal=self.human, cost_class="read").exists()
        )

    def test_usage_stamp_preserves_wal_position_of_business_writes(self) -> None:
        wrote_token = db_router._wrote_in_request.set(True)
        lsn_token = db_router._committed_lsn.set("1/A")
        try:
            with connection.execute_wrapper(db_router._mark_writes):
                self.assertTrue(note_credential_used(self.credential))
            self.assertTrue(db_router.request_has_written())
            self.assertEqual(db_router._committed_lsn.get(), "1/A")
        finally:
            db_router._committed_lsn.reset(lsn_token)
            db_router._wrote_in_request.reset(wrote_token)

    def test_denied_403_and_405_do_not_burn_rate_budget_and_command_429_still_audits(self) -> None:
        with stub_management_redis() as redis_client:
            # Warm verified marker
            self.assertEqual(self.get().status_code, 200)
            # Exhaust write budget (WRITE_RATE_LIMIT = 30; credential create costs 5 -> 6 calls)
            for idx in range(WRITE_RATE_LIMIT // 5):
                denied = self.client.post(
                    "/api/v1/admin/credentials",
                    data=json.dumps(
                        {
                            "target_principal_id": str(self.service.id),
                            "name": f"Budget test {idx}",
                            "scopes": ["studio.home.read"],
                            "confirmed": False,
                        }
                    ),
                    content_type="application/json; charset=utf-8",
                    HTTP_AUTHORIZATION=f"Bearer {self.token}",
                    HTTP_IDEMPOTENCY_KEY=f"budget-cmd-{idx}",
                )
                self.assertEqual(denied.status_code, 403)

            denied_before = AuditEvent.objects.filter(
                action="management.credential.created",
                outcome=AuditEvent.Outcome.DENIED,
            ).count()
            redis_client.reset_commands()
            limited = self.client.post(
                "/api/v1/admin/credentials",
                data=json.dumps(
                    {
                        "target_principal_id": str(self.service.id),
                        "name": "Over write limit",
                        "scopes": ["studio.home.read"],
                        "confirmed": False,
                    }
                ),
                content_type="application/json; charset=utf-8",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
                HTTP_IDEMPOTENCY_KEY="budget-cmd-over",
            )
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(redis_client.commands, ["EVAL"])
            self.assertEqual(
                AuditEvent.objects.filter(
                    action="management.credential.created",
                    outcome=AuditEvent.Outcome.DENIED,
                ).count(),
                denied_before + 1,
            )

            # Wrong method (405) on HEALTH does not touch read budget even at limit - 1.
            wrong_method = self.client.post(
                HEALTH,
                data="{}",
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )
            self.assertEqual(wrong_method.status_code, 405)

    def test_unknown_prefix_uses_one_redis_eval_and_enforces_adaptive_limit(self) -> None:
        unknown = f"dtca_v1_{'Z' * 16}_{'s' * 43}"
        with stub_management_redis() as redis_client:
            for _ in range(ADAPTIVE_RATE_LIMIT):
                redis_client.reset_commands()
                self.assertEqual(self.get(token=unknown).status_code, 401)
                self.assertEqual(redis_client.commands, ["EVAL"])
            redis_client.reset_commands()
            self.assertEqual(self.get(token=unknown).status_code, 429)
            self.assertEqual(redis_client.commands, ["EVAL"])

    def test_lagging_standby_linearizable_for_all_revocation_and_authority_paths(self) -> None:
        """Auth & permission reads stay on primary so unfenced mutations refuse immediately."""

        orig_load = authentication._load_credential
        used_aliases: list[str] = []

        def lagging_loader(
            prefix: str,
            *,
            using: str,
            required_permission: str | None = None,
        ) -> APICredential | None:
            used_aliases.append(using)
            if using == "replica":
                raise AssertionError(
                    "auth lookup must never read from a potentially lagging replica"
                )
            return orig_load(prefix, using="default", required_permission=required_permission)

        databases = {**settings.DATABASES, "replica": settings.DATABASES["default"]}
        outer_depth = len(connections["default"].atomic_blocks)
        user_model = get_user_model()
        assert self.human.user is not None
        user_id = self.human.user.pk

        with (
            stub_management_redis(),
            mock.patch.object(db_router.settings, "DATABASES", databases),
            mock.patch.dict(
                django_router.__dict__,
                {"routers": [_TestCaseReplicaRouter(outer_depth)]},
            ),
            mock.patch.object(
                authentication,
                "_load_credential",
                side_effect=lagging_loader,
            ),
        ):
            # Warm verified marker first.
            self.assertEqual(self.get().status_code, 200)

            # 1. Newly minted credential is immediately accepted on primary.
            minted = issue_credential_once(
                actor_principal=self.human,
                target_principal_id=self.human.id,
                name="Freshly minted",
                scopes=("studio.home.read",),
                idempotency_key="fresh-lagging-standby",
                actor_permission=MANAGE_API_CREDENTIALS,
                created_by=self.human.user,
            )
            minted_token = str(minted.response["token"])
            self.assertEqual(self.get(token=minted_token).status_code, 200)

            # 2. Direct bulk .update(revoked_at=now) (e.g. password-reset revoke-all or
            #    dataops --revoke-previous commands) refuses the very next call with 401.
            APICredential.objects.filter(id=minted.response["credential_id"]).update(
                revoked_at=timezone.now()
            )
            self.assertEqual(self.get(token=minted_token).status_code, 401)

            # 3. Direct group permission removal (without replace_principal_permissions)
            #    refuses the very next call with 403.
            studio_perm = Permission.objects.get(
                content_type__app_label="core",
                codename="access_studio",
            )
            groups_with_perm = list(self.human.user.groups.filter(permissions=studio_perm))
            self.assertTrue(groups_with_perm)
            for grp in groups_with_perm:
                grp.permissions.remove(studio_perm)
            self.assertEqual(self.get().status_code, 403)
            for grp in groups_with_perm:
                grp.permissions.add(studio_perm)
            self.assertEqual(self.get().status_code, 200)

            # 4. Direct linked-user bulk deactivation (.update(is_active=False), e.g.
            #    deactivate_unverified_accounts) refuses the very next call with 401.
            user_model.objects.filter(pk=user_id).update(is_active=False)
            self.assertEqual(self.get().status_code, 401)
            user_model.objects.filter(pk=user_id).update(is_active=True)
            self.assertEqual(self.get().status_code, 200)

            # 5. Direct identity quarantine (.update(identity_state=QUARANTINED)) refuses
            #    the very next call with 401.
            identity, _ = IdentityState.objects.get_or_create(user_id=user_id)
            prior_state = identity.identity_state
            IdentityState.objects.filter(pk=identity.pk).update(
                identity_state=IdentityState.States.QUARANTINED
            )
            self.assertEqual(self.get().status_code, 401)
            IdentityState.objects.filter(pk=identity.pk).update(identity_state=prior_state)
            self.assertEqual(self.get().status_code, 200)

            # 6. Service-layer principal permission removal & deactivation refuse immediately.
            manage_perm = Permission.objects.get(
                content_type__app_label="management_auth",
                codename="manage_api_credentials",
            )
            self.human.refresh_from_db()
            replace_principal_permissions(
                principal_id=self.human.id,
                permissions=(manage_perm,),
                expected_revision=self.human.revision,
            )
            self.assertEqual(self.get().status_code, 403)
            self.human.refresh_from_db()
            replace_principal_permissions(
                principal_id=self.human.id,
                permissions=(studio_perm, manage_perm),
                expected_revision=self.human.revision,
            )
            self.assertEqual(self.get().status_code, 200)

            self.human.refresh_from_db()
            set_principal_active(
                principal_id=self.human.id,
                is_active=False,
                expected_revision=self.human.revision,
            )
            self.assertEqual(self.get().status_code, 401)
            self.human.refresh_from_db()
            set_principal_active(
                principal_id=self.human.id,
                is_active=True,
                expected_revision=self.human.revision,
            )

            # 7. Zero-overlap rotation and revocation refuse immediately on primary.
            self.credential.refresh_from_db()
            rotated = rotate_credential_once(
                actor_principal=self.human,
                credential_id=self.credential.id,
                expected_revision=self.credential.revision,
                idempotency_key="rotate-lagging-standby",
                actor_permission=MANAGE_API_CREDENTIALS,
                overlap=timedelta(0),
                created_by=self.human.user,
            )
            self.assertEqual(self.get().status_code, 401)
            successor_token = str(rotated.response["token"])
            self.assertEqual(self.get(token=successor_token).status_code, 200)

            successor = APICredential.objects.get(id=rotated.response["credential_id"])
            revoke_credential(
                actor_principal=self.human,
                credential_id=successor.id,
                expected_revision=successor.revision,
                actor_permission=MANAGE_API_CREDENTIALS,
            )
            self.assertEqual(self.get(token=successor_token).status_code, 401)

        self.assertTrue(used_aliases)
        self.assertTrue(all(alias == "default" for alias in used_aliases), used_aliases)

    def test_redis_outage_fallback_still_enforces_direct_revocation_on_primary(self) -> None:
        """During a Redis outage, direct .update(revoked_at=now) still refuses immediately."""

        with mock.patch.object(
            rate_counters,
            "_backend",
            side_effect=rate_counters.CounterUnavailable("redis down"),
        ):
            self.assertEqual(self.get().status_code, 200)
            APICredential.objects.filter(pk=self.credential.pk).update(revoked_at=timezone.now())
            self.assertEqual(self.get().status_code, 401)

    def test_credential_expiring_during_cold_verification_is_rejected_without_admit(self) -> None:
        """Expiry is evaluated after secret verification, never reusing the pre-check clock."""

        base = timezone.now()
        APICredential.objects.filter(pk=self.credential.pk).update(
            expires_at=base + timedelta(milliseconds=50),
        )
        clock = [base]

        def advancing_verify(secret: str, digest: str) -> bool:
            clock[0] = base + timedelta(milliseconds=100)
            return True

        with (
            stub_management_redis() as redis_client,
            mock.patch.object(authentication.timezone, "now", side_effect=lambda: clock[0]),
            mock.patch.object(authentication, "verify_secret", side_effect=advancing_verify),
        ):
            response = self.get()

        self.assertEqual(response.status_code, 401)
        principal_admit_keys = [key for key in redis_client.data if f":{self.human.id}:" in key]
        self.assertEqual(principal_admit_keys, [])

    def test_rotated_overlap_expiring_during_cold_verification_is_rejected(self) -> None:
        """A rotated credential whose overlap expires during PBKDF2 verification returns 401."""

        base = timezone.now()
        APICredential.objects.filter(pk=self.credential.pk).update(
            rotated_at=base - timedelta(seconds=5),
            overlap_expires_at=base + timedelta(milliseconds=50),
        )
        clock = [base]

        def advancing_verify(secret: str, digest: str) -> bool:
            clock[0] = base + timedelta(milliseconds=100)
            return True

        with (
            mock.patch.object(authentication.timezone, "now", side_effect=lambda: clock[0]),
            mock.patch.object(authentication, "verify_secret", side_effect=advancing_verify),
        ):
            response = self.get()

        self.assertEqual(response.status_code, 401)

    def test_credential_expiring_during_warm_check_is_rejected(self) -> None:
        """Warm verification also re-samples timezone.now() before accepting the credential."""

        self.assertEqual(self.get().status_code, 200)
        base = timezone.now()
        APICredential.objects.filter(pk=self.credential.pk).update(
            expires_at=base + timedelta(milliseconds=50),
        )
        samples = iter(
            [base, base + timedelta(milliseconds=100), base + timedelta(milliseconds=100)]
        )

        with mock.patch.object(
            authentication.timezone,
            "now",
            side_effect=lambda: next(samples, base + timedelta(milliseconds=100)),
        ):
            response = self.get()

        self.assertEqual(response.status_code, 401)

    def test_redis_outage_fallback_rejects_credential_expiring_during_verification(self) -> None:
        """During a Redis outage, a credential expiring during verification still returns 401."""

        base = timezone.now()
        APICredential.objects.filter(pk=self.credential.pk).update(
            expires_at=base + timedelta(milliseconds=50),
        )
        clock = [base]

        def advancing_verify(secret: str, digest: str) -> bool:
            clock[0] = base + timedelta(milliseconds=100)
            return True

        with (
            mock.patch.object(
                rate_counters,
                "_backend",
                side_effect=rate_counters.CounterUnavailable("redis down"),
            ),
            mock.patch.object(authentication.timezone, "now", side_effect=lambda: clock[0]),
            mock.patch.object(authentication, "verify_secret", side_effect=advancing_verify),
        ):
            response = self.get()

        self.assertEqual(response.status_code, 401)

    def test_management_rate_redis_pool_disables_health_check_and_client_setinfo(self) -> None:
        """Plain management_rate RedisCache drops idle PING and CLIENT SETINFO round trips."""
        from django.core.cache import caches

        redis_cache = RedisCache(
            "redis://127.0.0.1:6379/0",
            {
                "KEY_PREFIX": "dtc:test:management_rate_lean",
                "OPTIONS": {
                    "socket_connect_timeout": 0.5,
                    "socket_timeout": 0.5,
                    "retry_on_timeout": False,
                    "health_check_interval": 30,
                },
            },
        )
        # Pre-create a pool to verify existing pools are updated too.
        pool = cast(Any, redis_cache)._cache._get_connection_pool(True)
        self.assertEqual(pool.connection_kwargs.get("health_check_interval"), 30)

        authentication._LEAN_RATE_CLIENTS.discard(id(cast(Any, redis_cache)._cache))
        with mock.patch.object(type(caches), "__getitem__", return_value=redis_cache):
            authentication._ensure_lean_management_rate_pool()

        pool_opts = cast(Any, redis_cache)._cache._pool_options
        self.assertEqual(pool_opts["health_check_interval"], 0)
        self.assertIsNone(pool_opts["lib_name"])
        self.assertIsNone(pool_opts["lib_version"])
        self.assertIn("retry", pool_opts)
        self.assertEqual(pool.connection_kwargs["health_check_interval"], 0)
        self.assertIsNone(pool.connection_kwargs["lib_name"])
        self.assertIsNone(pool.connection_kwargs["lib_version"])
