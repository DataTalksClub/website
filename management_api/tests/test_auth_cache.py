"""Management API authentication cost (intake cc786590, AC1 and AC2).

A call whose secret matched within the cache period skips PBKDF2 and the
failed-secret limiter; the credential row is still read per call, so a
revocation or rotation refuses the next call.  Authentication plus admission
run at most two statements on the primary alias; rate counters live in the
``management_rate`` cache and fall back to the database limiter when that
cache is unavailable.
"""

from __future__ import annotations

import time
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import caches
from django.core.management import call_command
from django.db import connection, connections
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.development_owner import bootstrap_development_owner
from accounts.studio_roles import MANAGE_API_CREDENTIALS
from core.bootstrap import RuntimeEnvironment
from core.cache_backends import MANAGEMENT_RATE_CACHE_ALIAS, cache_configuration
from management_api import authentication
from management_api.authentication import authenticate
from management_auth import rate_counters
from management_auth.constants import ADAPTIVE_RATE_LIMIT, READ_RATE_LIMIT
from management_auth.models import APICredential, APIPrincipal, APIRateAdmission, APIRateSubject
from management_auth.rate_limits import RateLimitExceeded, admit_management
from management_auth.services import issue_credential_once, rotate_credential_once
from management_auth.tokens import generate_token, verify_secret

OWNER_EMAIL = "auth-cache-owner@example.test"
OWNER_PASSWORD = "auth-cache-owner-password-187"
HEALTH = "/api/v1/admin/health"


def _unavailable() -> None:
    raise rate_counters.CounterUnavailable("redis down (test)")


class ExemptRateAdmissionTests(SimpleTestCase):
    def test_exempt_credentials_admit_a_backlog_without_any_rate_counter(self) -> None:
        principal = APIPrincipal(kind=APIPrincipal.Kind.SERVICE)
        credential = APICredential(principal=principal, rate_limit_exempt=True)
        identity = authentication.APIIdentity(principal, credential)

        with (
            mock.patch.object(authentication, "admit_management") as limiter,
            self.assertLogs(authentication.__name__, level="INFO") as admissions,
        ):
            for cost_class in ("read", "write"):
                for _ in range(2 * 1770):
                    authentication.complete_capability_admission(
                        identity,
                        authentication.CapabilityAdmission.DEFERRED,
                        cost_class=cost_class,
                        cost=5,
                    )

        limiter.assert_not_called()
        self.assertEqual(len(admissions.records), 2 * 2 * 1770)
        self.assertEqual(admissions.records[0].getMessage(), "management_rate_exempt_admitted")


@override_settings(RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST)
class ManagementAuthCacheTests(TestCase):
    def setUp(self) -> None:
        rate_counters.clear_all()
        # The counters use fixed wall-clock windows.  A test that spends a
        # window's budget (eleven PBKDF2 calls on a loaded runner) can straddle
        # a window edge and restart the count, so their clock is held at the
        # start of one window; calls that pass ``now=`` still choose their own.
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
        # Exercise underscores inside the encoded token components on every run.
        generated = generate_token(lambda size: b"\xff" * size)
        issued = issue_credential_once(
            actor_principal=self.human,
            target_principal_id=self.human.id,
            name="Auth cache actor",
            scopes=("studio.home.read",),
            idempotency_key="auth-cache-actor",
            actor_permission=MANAGE_API_CREDENTIALS,
            created_by=self.human.user,
            token_factory=lambda: generated,
        )
        self.token = str(issued.response["token"])
        self.credential = APICredential.objects.get(id=issued.response["credential_id"])
        self.secret = generated.secret

    def tearDown(self) -> None:
        rate_counters.clear_all()

    def get(self, token: str | None = None):
        return self.client.get(HEALTH, HTTP_AUTHORIZATION=f"Bearer {token or self.token}")

    def wrong_token(self) -> str:
        wrong_secret = ("A" if self.secret[0] != "A" else "B") + self.secret[1:]
        return self.token.removesuffix(self.secret) + wrong_secret

    def count_hashes(self):
        return mock.patch.object(authentication, "verify_secret", wraps=verify_secret)

    # --- AC1 -------------------------------------------------------------------

    def test_cached_success_skips_pbkdf2_and_takes_no_rate_row_lock(self) -> None:
        with self.count_hashes() as hashed:
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(hashed.call_count, 1)
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.get().status_code, 200)
                self.assertEqual(self.get().status_code, 200)
            self.assertEqual(hashed.call_count, 1)
        sql = " ".join(q["sql"].lower() for q in queries.captured_queries)
        self.assertNotIn("management_auth_apiratesubject", sql)
        self.assertNotIn("for update", sql)
        self.assertFalse(APIRateSubject.objects.exists())

    def test_flag_change_applies_to_the_next_request_with_a_cached_secret(self) -> None:
        for _ in range(READ_RATE_LIMIT // 10):
            admit_management(cost_class="read", cost=10, principal=self.human)
        self.assertEqual(self.get().status_code, 429)

        call_command("set_management_rate_exemption", str(self.credential.pk), stdout=StringIO())
        self.assertEqual(self.get().status_code, 200)

        call_command(
            "set_management_rate_exemption", str(self.credential.pk), "--disable", stdout=StringIO()
        )
        self.assertEqual(self.get().status_code, 429)

    def test_no_transaction_is_open_while_the_digest_runs(self) -> None:
        depth_outside = len(connection.atomic_blocks)
        depths: list[int] = []

        def observed(secret: str, encoded: str) -> bool:
            depths.append(len(connection.atomic_blocks))
            return verify_secret(secret, encoded)

        with mock.patch.object(authentication, "verify_secret", side_effect=observed):
            self.assertEqual(self.get().status_code, 200)
            rate_counters.clear_all()
            # Durable fallback path (shared cache down): the fence commits
            # before the digest runs.
            with mock.patch.object(rate_counters, "_backend", side_effect=_unavailable):
                self.assertEqual(self.get().status_code, 200)
        self.assertEqual(depths, [depth_outside, depth_outside])

    def test_revoked_credential_is_refused_on_the_next_call(self) -> None:
        self.assertEqual(self.get().status_code, 200)
        APICredential.objects.filter(pk=self.credential.pk).update(revoked_at=timezone.now())
        self.assertEqual(self.get().status_code, 401)

    def test_expired_credential_is_refused_on_the_next_call(self) -> None:
        self.assertEqual(self.get().status_code, 200)
        now = timezone.now()
        APICredential.objects.filter(pk=self.credential.pk).update(
            created_at=now - timedelta(hours=2), expires_at=now - timedelta(seconds=1)
        )
        self.assertEqual(self.get().status_code, 401)

    def test_rotated_credential_is_refused_on_the_next_call(self) -> None:
        self.assertEqual(self.get().status_code, 200)
        rotated = rotate_credential_once(
            actor_principal=self.human,
            credential_id=self.credential.id,
            expected_revision=self.credential.revision,
            idempotency_key="auth-cache-rotate",
            actor_permission=MANAGE_API_CREDENTIALS,
            overlap=timedelta(0),
            created_by=self.human.user,
        )
        self.assertEqual(self.get().status_code, 401)
        self.assertEqual(self.get(str(rotated.response["token"])).status_code, 200)

    def test_changed_stored_digest_invalidates_the_cached_success(self) -> None:
        with self.count_hashes() as hashed:
            self.assertEqual(self.get().status_code, 200)
            APICredential.objects.filter(pk=self.credential.pk).update(
                secret_digest=self.credential.secret_digest + "x"
            )
            self.assertEqual(self.get().status_code, 401)
            self.assertEqual(hashed.call_count, 2)

    def test_wrong_secret_is_never_cached_as_success(self) -> None:
        wrong = self.wrong_token()
        with self.count_hashes() as hashed:
            self.assertEqual(self.get(wrong).status_code, 401)
            self.assertEqual(self.get(wrong).status_code, 401)
            self.assertEqual(hashed.call_count, 2)
            # The right secret after wrong ones still verifies (and is then cached).
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(hashed.call_count, 3)

    def test_cached_success_does_not_admit_another_secret_for_the_same_credential(self) -> None:
        # The cached success is keyed on the presented secret, so a wrong
        # secret for an already-verified credential is still hashed and refused.
        with self.count_hashes() as hashed:
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(hashed.call_count, 1)
            self.assertEqual(self.get(self.wrong_token()).status_code, 401)
            self.assertEqual(hashed.call_count, 2)
            self.assertEqual(self.get().status_code, 200)
            self.assertEqual(hashed.call_count, 2)

    def test_rate_limit_still_stops_repeated_wrong_secrets(self) -> None:
        wrong = self.wrong_token()
        with self.count_hashes() as hashed:
            for _ in range(ADAPTIVE_RATE_LIMIT):
                self.assertEqual(self.get(wrong).status_code, 401)
            refused = self.get(wrong)
            self.assertEqual(refused.status_code, 429)
            self.assertIn("Retry-After", refused.headers)
            self.assertEqual(hashed.call_count, ADAPTIVE_RATE_LIMIT)

    def test_cache_never_holds_the_secret(self) -> None:
        self.assertIn("_", self.secret)
        self.assertEqual(self.get().status_code, 200)
        store = caches[MANAGEMENT_RATE_CACHE_ALIAS]
        dump = repr(dict(store._cache)) + repr(list(store._cache))  # type: ignore[attr-defined]
        self.assertNotIn(self.secret, dump)
        self.assertNotIn(self.token, dump)
        self.assertNotIn(self.credential.secret_digest, dump)

    # --- AC2 -------------------------------------------------------------------

    def test_authentication_and_admission_run_at_most_two_primary_statements(self) -> None:
        request = RequestFactory().get(HEALTH, HTTP_AUTHORIZATION=f"Bearer {self.token}")
        for attempt in ("first", "cached"):
            with self.subTest(attempt), CaptureQueriesContext(connections["default"]) as queries:
                identity = authenticate(request)
                admit_management(cost_class="read", cost=1, principal=identity.principal)
            self.assertLessEqual(len(queries), 1, [q["sql"] for q in queries.captured_queries])
        self.assertFalse(APIRateAdmission.objects.exists())

    def test_admission_limit_holds_in_the_shared_counter(self) -> None:
        for _ in range(READ_RATE_LIMIT // 10):
            admit_management(cost_class="read", cost=10, principal=self.human)
        with self.assertRaises(RateLimitExceeded) as caught:
            admit_management(cost_class="read", cost=1, principal=self.human)
        self.assertGreaterEqual(caught.exception.retry_after, 1)
        self.assertLessEqual(caught.exception.retry_after, 60)
        # A refused call took no budget; the next window admits again.
        later = timezone.now() + timedelta(seconds=61)
        admit_management(cost_class="read", cost=10, principal=self.human, now=later)

    def test_http_calls_over_the_read_budget_get_429(self) -> None:
        for _ in range(READ_RATE_LIMIT // 10):
            admit_management(cost_class="read", cost=10, principal=self.human)
        refused = self.get()
        self.assertEqual(refused.status_code, 429)
        self.assertIn("Retry-After", refused.headers)

    def test_redis_outage_falls_back_to_the_durable_limiter(self) -> None:
        with mock.patch.object(rate_counters, "_backend", side_effect=_unavailable):
            self.assertEqual(self.get().status_code, 200)
            self.assertTrue(
                APIRateAdmission.objects.filter(principal=self.human, cost_class="read").exists()
            )
            for _ in range(READ_RATE_LIMIT // 10):
                APIRateAdmission.objects.create(
                    principal=self.human,
                    subject_hash=APIRateAdmission.objects.filter(principal=self.human)
                    .first()
                    .subject_hash,  # type: ignore[union-attr]
                    cost_class="read",
                    cost=10,
                    created_at=timezone.now(),
                )
            self.assertEqual(self.get().status_code, 429)

    def test_redis_outage_keeps_stopping_wrong_secrets(self) -> None:
        wrong = self.wrong_token()
        with mock.patch.object(rate_counters, "_backend", side_effect=_unavailable):
            for _ in range(ADAPTIVE_RATE_LIMIT):
                self.assertEqual(self.get(wrong).status_code, 401)
            self.assertEqual(self.get(wrong).status_code, 429)
            # Nothing was remembered as verified while the cache was down.
            self.assertEqual(self.get().status_code, 429)

    def test_unreachable_redis_server_fails_safe(self) -> None:
        unreachable = cache_configuration(
            default_redis_url="redis://127.0.0.1:1/0", environment="test"
        )
        try:
            with override_settings(CACHES=unreachable):
                self.assertEqual(self.get().status_code, 200)
                self.assertTrue(APIRateAdmission.objects.filter(principal=self.human).exists())
                # In back-off: no further socket attempts, still admitted.
                self.assertEqual(self.get().status_code, 200)
        finally:
            caches[MANAGEMENT_RATE_CACHE_ALIAS].close()
            rate_counters.reset_outage_backoff()

    def test_unknown_prefix_is_rate_limited_without_a_credential_row(self) -> None:
        unknown = f"dtca_v1_{'Q' * 16}_{'s' * 43}"
        for _ in range(ADAPTIVE_RATE_LIMIT):
            self.assertEqual(self.get(unknown).status_code, 401)
        self.assertEqual(self.get(unknown).status_code, 429)
