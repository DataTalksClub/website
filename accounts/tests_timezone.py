import json
import shutil
import subprocess
from pathlib import Path
from unittest import skipIf

from django.conf import settings
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse

from accounts.services.timezones import (
    LEGACY_TIMEZONE_ALIASES,
    browser_timezone_name,
    canonical_timezone_name,
    is_valid_timezone,
)
from accounts.tests_base import (
    DATAMAILER_DISABLED_SETTINGS,
    AccountCourseTestCase,
)
from accounts.views.timezone import update_timezone_preference


@override_settings(**DATAMAILER_DISABLED_SETTINGS)
class AccountTimezonePreferenceTestCase(AccountCourseTestCase):
    def post_timezone_preference(self, payload):
        url = reverse("update_timezone_preference")
        request_body = json.dumps(payload)
        response = self.client.post(
            url,
            data=request_body,
            content_type="application/json",
        )
        return response

    def test_update_timezone_preference_passive_detects_browser_timezone(self):
        self.client.force_login(self.user)
        payload = {"timezone": "Europe/Berlin", "passive": True}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_timezone, "Europe/Berlin")

    def test_update_timezone_preference_passive_does_not_override_saved(self):
        self.user.preferred_timezone = "America/New_York"
        self.user.save(update_fields=["preferred_timezone"])
        self.client.force_login(self.user)
        payload = {"timezone": "Europe/Berlin", "passive": True}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_timezone, "America/New_York")

    def test_update_timezone_preference_rejects_invalid_timezone(self):
        self.client.force_login(self.user)
        payload = {"timezone": "Mars/Olympus"}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 400)

    def test_update_timezone_preference_requires_timezone_field(self):
        self.client.force_login(self.user)
        payload = {}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertEqual(error, "timezone field is required")

    def test_update_timezone_preference_rejects_non_string_timezone(self):
        self.client.force_login(self.user)
        payload = {"timezone": 10}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertEqual(error, "timezone must be a string")

    def test_passive_invalid_timezone_is_ignored_without_a_400(self):
        self.client.force_login(self.user)
        payload = {"timezone": "Mars/Olympus", "passive": True}

        response = self.post_timezone_preference(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ignored"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_timezone, "")

    def test_passive_invalid_timezone_runs_no_query_in_the_view(self):
        # Session and user are resolved by middleware (from the standby on
        # this route); the view itself must not reach the database.
        request = RequestFactory().post(
            reverse("update_timezone_preference"),
            data=json.dumps({"timezone": "Mars/Olympus", "passive": True}),
            content_type="application/json",
        )
        request.user = self.user

        with self.assertNumQueries(0):
            response = update_timezone_preference(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"status": "ignored"})

    def test_passive_legacy_alias_is_stored_as_current_name(self):
        self.client.force_login(self.user)
        for reported, stored in (
            ("Asia/Calcutta", "Asia/Kolkata"),
            ("Europe/Kiev", "Europe/Kyiv"),
            ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
        ):
            with self.subTest(reported=reported):
                self.user.preferred_timezone = ""
                self.user.save(update_fields=["preferred_timezone"])

                response = self.post_timezone_preference({"timezone": reported, "passive": True})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "ok")
                self.assertEqual(response.json()["timezone"], stored)
                self.user.refresh_from_db()
                self.assertEqual(self.user.preferred_timezone, stored)

    def test_non_object_json_is_rejected(self):
        self.client.force_login(self.user)

        response = self.post_timezone_preference(["Europe/Berlin"])

        self.assertEqual(response.status_code, 400)

    def test_timezone_route_reads_the_standby_until_it_writes(self):
        self.assertIn("update_timezone_preference", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)


class LegacyTimezoneAliasTests(SimpleTestCase):
    def test_every_alias_target_loads(self):
        for alias, target in LEGACY_TIMEZONE_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertTrue(is_valid_timezone(target))
                self.assertEqual(canonical_timezone_name(alias), target)

    def test_canonical_name_keeps_current_names_and_rejects_unknown(self):
        self.assertEqual(canonical_timezone_name("Europe/Berlin"), "Europe/Berlin")
        self.assertEqual(canonical_timezone_name("Mars/Olympus"), "")
        self.assertEqual(canonical_timezone_name(None), "")

    def test_browser_cookie_alias_renders_in_current_zone(self):
        request = RequestFactory().get("/")
        request.COOKIES["browser_timezone"] = "Asia%2FCalcutta"

        self.assertEqual(browser_timezone_name(request), "Asia/Kolkata")


SCRIPT_PATH = Path(settings.BASE_DIR) / "courses" / "static" / "timezone_preference.js"
NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [scriptPath, scenarioJson] = process.argv.slice(1);
const scenario = JSON.parse(scenarioJson);
const source = fs.readFileSync(scriptPath, 'utf8');
const store = Object.assign({}, scenario.session);
const posts = [];
const body = {dataset: {authenticated: 'true', timezoneUpdateUrl: '/tz/', preferredTimezone: ''}};
const context = {
  document: {
    body, readyState: 'complete', cookie: '',
    getElementById() { return null; }, addEventListener() {},
  },
  window: {sessionStorage: {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
  }},
  Intl: {DateTimeFormat() { return {resolvedOptions() { return {timeZone: scenario.zone}; }}; }},
  fetch(url, init) {
    posts.push(JSON.parse(init.body));
    const r = scenario.response;
    return Promise.resolve({ok: r.ok, json() { return Promise.resolve(r.body); }});
  },
  JSON, Boolean, Promise,
};
context.window.document = context.document;
vm.createContext(context);
vm.runInContext(source, context);
setTimeout(() => {
  const preferred = body.dataset.preferredTimezone;
  process.stdout.write(JSON.stringify({posts, session: store, preferred}));
}, 20);
"""


@skipIf(shutil.which("node") is None, "node is not installed")
class TimezonePreferenceScriptTests(SimpleTestCase):
    """Runs the shipped script in node with stubbed browser APIs."""

    def run_page_view(self, *, zone, response, session=None):
        scenario = {"zone": zone, "response": response, "session": session or {}}
        completed = subprocess.run(
            ["node", "-e", NODE_HARNESS, str(SCRIPT_PATH), json.dumps(scenario)],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(completed.stdout)

    def test_rejected_zone_posts_once_per_browser_session(self):
        rejected = {"ok": True, "body": {"status": "ignored"}}

        first = self.run_page_view(zone="Mars/Olympus", response=rejected)
        second = self.run_page_view(
            zone="Mars/Olympus", response=rejected, session=first["session"]
        )

        self.assertEqual(first["posts"], [{"timezone": "Mars/Olympus", "passive": True}])
        self.assertEqual(second["posts"], [])

    def test_error_response_is_also_not_retried(self):
        failed = {"ok": False, "body": {"error": "Invalid timezone"}}

        first = self.run_page_view(zone="Mars/Olympus", response=failed)
        second = self.run_page_view(zone="Mars/Olympus", response=failed, session=first["session"])

        self.assertEqual(len(first["posts"]), 1)
        self.assertEqual(second["posts"], [])

    def test_saved_zone_is_not_remembered_as_rejected(self):
        saved = {"ok": True, "body": {"status": "ok", "timezone": "Europe/Berlin", "label": "x"}}

        result = self.run_page_view(zone="Europe/Berlin", response=saved)

        self.assertEqual(len(result["posts"]), 1)
        self.assertEqual(result["session"], {})
        self.assertEqual(result["preferred"], "Europe/Berlin")

    def test_a_different_zone_after_a_rejection_still_posts(self):
        rejected = {"ok": True, "body": {"status": "ignored"}}
        first = self.run_page_view(zone="Mars/Olympus", response=rejected)

        moved = self.run_page_view(
            zone="Europe/Berlin",
            response={"ok": True, "body": {"status": "ok", "timezone": "Europe/Berlin"}},
            session=first["session"],
        )

        self.assertEqual(len(moved["posts"]), 1)
