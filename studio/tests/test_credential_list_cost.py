"""Route-scoped cost + behavior pin for /studio/access/api-credentials/.

The credentials page rendered its scope checkboxes with one permission
EXISTS query per (registry capability x manageable target) plus one per
compatibility scope -- 100+ sequential statements per render on top of the
shared Studio navigation cost. This pins the authorized GET/HEAD and the
validation-failure POST re-render to a small flat budget, and pins the
checkboxes to the exact ``principal_has_permission`` /
``principal_can_hold_scope`` semantics so the perf fix cannot change who
may hold which scope.
"""

from __future__ import annotations

from typing import cast

from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.development_owner import bootstrap_development_owner
from accounts.models import User
from core.bootstrap import RuntimeEnvironment
from management_auth.models import APIPrincipal
from management_auth.services import (
    COMPATIBILITY_SCOPE_PERMISSIONS,
    manageable_service_principals,
    principal_can_hold_scope,
    principal_has_permission,
)
from management_registry import CAPABILITY_REGISTRY

OWNER_EMAIL = "studio-cred-cost@example.test"
OWNER_PASSWORD = "studio-cred-cost-password-1"


@override_settings(RUNTIME_ENVIRONMENT=RuntimeEnvironment.TEST)
class CredentialListCostTests(TestCase):
    def setUp(self) -> None:
        bootstrap_development_owner(
            email=OWNER_EMAIL,
            password=OWNER_PASSWORD,
            reset_password=False,
            allow_test=True,
        )
        human = APIPrincipal.objects.get(kind=APIPrincipal.Kind.HUMAN)
        self.user = cast(User, human.user)
        self.actor = human
        self.client = Client()
        self.client.force_login(self.user)
        self.path = reverse("studio:credential-list")

    def _expected_available_scopes(self) -> tuple[str, ...]:
        """Original per-call semantics: one check per (capability, target)."""

        targets = tuple(manageable_service_principals(self.actor).order_by("name", "id"))
        registry_scopes = tuple(
            capability.key
            for capability in CAPABILITY_REGISTRY
            if not capability.test_only
            and not capability.admin_api.test_only
            and any(
                principal_has_permission(target, capability.django_permission) for target in targets
            )
        )
        compatibility_scopes = tuple(
            scope
            for scope in COMPATIBILITY_SCOPE_PERMISSIONS
            if any(principal_can_hold_scope(target, scope) for target in targets)
        )
        return (*registry_scopes, *compatibility_scopes)

    def test_authorized_get_is_cheap_and_scopes_match(self) -> None:
        warm = self.client.get(self.path)
        self.assertEqual(warm.status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 16, f"GET {self.path}: {len(ctx)} queries")
        self.assertEqual(
            tuple(response.context["available_scopes"]),
            self._expected_available_scopes(),
        )

    def test_authorized_head_is_cheap(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.head(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 16, f"HEAD {self.path}: {len(ctx)} queries")

    def test_validation_failure_post_rerender_is_cheap(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(self.path, {"confirmed": "true"})
        # Missing scopes -> 400 re-render of the same page (full render cost).
        self.assertEqual(response.status_code, 400)
        self.assertLessEqual(len(ctx), 16, f"POST 400 {self.path}: {len(ctx)} queries")
        self.assertEqual(
            tuple(response.context["available_scopes"]),
            self._expected_available_scopes(),
        )

    def test_denied_get_is_short(self) -> None:
        denied = Client()
        denied.force_login(self.user)
        # An inactive human principal cannot enter the credential surface.
        principal = APIPrincipal.objects.get(kind=APIPrincipal.Kind.HUMAN)
        principal.is_active = False
        principal.save(update_fields=["is_active"])
        with CaptureQueriesContext(connection) as ctx:
            response = denied.get(self.path)
        self.assertEqual(response.status_code, 403)
        self.assertLessEqual(len(ctx), 10, f"denied GET {self.path}: {len(ctx)} queries")
