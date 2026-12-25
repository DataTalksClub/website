"""Query budgets for POST /studio/slack/applications/review/ (intake d123a1c8).

VictoriaLogs 2026-12-07 to 2026-12-14 UTC, auth=user: POST n=6, p50=4005 ms,
p95=8110 ms, all 3xx. Every successful review redirects, so the profiled cost
is the authorized mutation itself: the graph lock, the locked reread, the
standing checks, the approval writes, the durable mail and the audit all ride
the primary, one round trip each. These tests pin the steady-state statement
counts per outcome (approve, reject, denied) and the POST-only method
contract, so the duplicate lock and the sponsor reload this route used to pay
stay gone. Each budget test warms per-process caches with one unmeasured
review first, like the list speed tests warm theirs.
"""

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.studio_test_support import authenticated_studio_client
from slack_access.models import Application, Membership, MonitorState


def _person(suffix, *, staff=False):
    user = get_user_model().objects.create_user(
        username=f"review-action-{suffix}",
        email=f"dev+review-action-{suffix}@dtcdev.click",
        is_staff=staff,
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


class ReviewActionSpeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MonitorState.objects.get_or_create(key="graph")

    def setUp(self):
        self.staff = _person("staff", staff=True)
        self.enterContext(override_settings(SLACK_STAFF_APPROVER_EMAIL=self.staff.email))
        self.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access",
                codename="review_applications",
            )
        )
        self.client = authenticated_studio_client(self.staff)
        self.sponsor = Membership.objects.create(
            user=_person("sponsor"), slack_user_id="UREVIEWSPEED1"
        )
        self._warm = 0

    def _application(self, suffix, *, sponsor=True):
        from slack_access import request_details

        app = Application.objects.create(
            user=_person(suffix),
            sponsor=self.sponsor if sponsor else None,
        )
        request_details.save_profile(app.user, {"about_me": "review speed canary"})
        return app

    def _post(self, application_id, action, key, *, reason=""):
        payload = {
            "application_id": str(application_id),
            "action": action,
            "expected_state": "pending",
            "idempotency_key": key,
        }
        if reason:
            payload["reason"] = reason
        return self.client.post(reverse("studio:slack-review-action"), payload)

    def _review_once(self, action, tag, *, reason="", sponsor=True):
        app = self._application(f"{action}-{tag}", sponsor=sponsor)
        response = self._post(app.public_id, action, f"review-speed-{tag}", reason=reason)
        return response, app

    def _warmed_review(self, action, *, reason="", sponsor=True):
        """Settle per-process caches, then return a fresh review to measure."""
        self._warm += 1
        tag = f"warm-{self._warm}"
        self._review_once(action, f"{tag}-first", reason=reason, sponsor=sponsor)
        return f"{tag}-second"

    def test_approve_redirects_within_budget(self):
        tag = self._warmed_review("approve")
        app = self._application(f"approve-{tag}", sponsor=True)
        with self.assertNumQueries(37):
            response = self._post(app.public_id, "approve", f"review-speed-{tag}")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("studio:slack-review"))
        app.refresh_from_db()
        self.assertEqual(app.state, Application.State.APPROVED)

    def test_reject_redirects_within_budget(self):
        tag = self._warmed_review("reject", reason="not a fit")
        app = self._application(f"reject-{tag}", sponsor=True)
        with self.assertNumQueries(30):
            response = self._post(
                app.public_id, "reject", f"review-speed-{tag}", reason="not a fit"
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("studio:slack-review"))
        app.refresh_from_db()
        self.assertEqual(app.state, Application.State.REJECTED)

    def test_denied_approve_is_forbidden_without_extra_reads(self):
        tag = self._warmed_review("approve", sponsor=False)
        app = self._application(f"approve-{tag}", sponsor=False)
        with self.assertNumQueries(29):
            response = self._post(app.public_id, "approve", f"review-speed-{tag}")
        self.assertEqual(response.status_code, 403)
        app.refresh_from_db()
        self.assertEqual(app.state, Application.State.PENDING)

    def test_review_action_is_post_only(self):
        response = self.client.get(reverse("studio:slack-review-action"))
        self.assertEqual(response.status_code, 405)
