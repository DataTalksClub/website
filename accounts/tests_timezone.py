import json
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from unittest import skipIf

from django.conf import settings
from django.db import connections
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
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
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE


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

    def test_passive_invalid_timezone_full_request_runs_no_statement_when_pinned(self):
        # The whole request path, middleware included, for a signed-in learner
        # whose last write pinned them to the primary: the answer comes before
        # the session or user is looked up, so no connection runs anything.
        self.client.force_login(self.user)
        self.client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "1"
        captures = [CaptureQueriesContext(connections[alias]) for alias in connections]
        with ExitStack() as stack:
            for capture in captures:
                stack.enter_context(capture)
            response = self.post_timezone_preference({"timezone": "Mars/Olympus", "passive": True})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ignored"})
        self.assertEqual(
            [len(capture.captured_queries) for capture in captures], [0] * len(captures)
        )
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_passive_rejection_middleware_runs_before_the_pin_and_the_session(self):
        middleware = list(settings.MIDDLEWARE)
        position = middleware.index("accounts.middleware.PassiveTimezoneRejectionMiddleware")
        self.assertLess(position, middleware.index("core.db_router.ReadReplicaMiddleware"))
        self.assertLess(
            position, middleware.index("django.contrib.sessions.middleware.SessionMiddleware")
        )

    def test_a_valid_passive_zone_still_reaches_the_view_and_is_stored(self):
        self.client.force_login(self.user)
        self.client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "1"

        response = self.post_timezone_preference({"timezone": "Europe/Berlin", "passive": True})

        self.assertEqual(response.json()["status"], "ok")
        self.user.refresh_from_db()
        self.assertEqual(self.user.preferred_timezone, "Europe/Berlin")

    def test_an_explicit_invalid_zone_is_still_refused(self):
        self.client.force_login(self.user)

        response = self.post_timezone_preference({"timezone": "Mars/Olympus"})

        self.assertEqual(response.status_code, 400)

    def test_passive_legacy_alias_is_stored_as_current_name(self):
        self.client.force_login(self.user)
        for reported, stored in (
            ("Asia/Calcutta", "Asia/Kolkata"),
            ("Europe/Kiev", "Europe/Kyiv"),
            ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
            ("America/Buenos_Aires", "America/Argentina/Buenos_Aires"),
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

    def test_saving_unchanged_timezone_performs_no_write_or_pin(self):
        self.user.preferred_timezone = "Europe/Berlin"
        self.user.save(update_fields=["preferred_timezone"])
        self.client.force_login(self.user)
        self.client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)

        with CaptureQueriesContext(connections["default"]) as captured:
            response = self.post_timezone_preference({"timezone": "Europe/Berlin"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["timezone"], "Europe/Berlin")
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertFalse(any(stmt.startswith('UPDATE "accounts_user"') for stmt in sql), sql)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)


class LegacyTimezoneAliasTests(SimpleTestCase):
    def test_every_alias_target_loads(self):
        for alias, target in LEGACY_TIMEZONE_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertTrue(is_valid_timezone(target))
                self.assertEqual(canonical_timezone_name(alias), target)

    def test_no_alias_maps_to_another_alias(self):
        # A chained alias would store a name the next request rejects again.
        chained = sorted(set(LEGACY_TIMEZONE_ALIASES.values()) & set(LEGACY_TIMEZONE_ALIASES))
        self.assertEqual(chained, [])

    def test_canonical_name_keeps_current_names_and_rejects_unknown(self):
        self.assertEqual(canonical_timezone_name("Europe/Berlin"), "Europe/Berlin")
        self.assertEqual(canonical_timezone_name("Mars/Olympus"), "")
        self.assertEqual(canonical_timezone_name(None), "")

    def test_browser_cookie_alias_renders_in_current_zone(self):
        request = RequestFactory().get("/")
        request.COOKIES["browser_timezone"] = "Asia%2FCalcutta"

        self.assertEqual(browser_timezone_name(request), "Asia/Kolkata")


SCRIPT_PATH = Path(settings.BASE_DIR) / "courses" / "static" / "timezone_preference.js"
# Runs ``pages`` page views of the shipped script in one browser session: one
# sessionStorage and one cookie jar shared by every page.  The first
# ``concurrent`` pages all start before any response settles (the fetch
# promises are held), the rest start after every earlier response settled.
NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [scriptPath, scenarioJson] = process.argv.slice(1);
const scenario = JSON.parse(scenarioJson);
const source = fs.readFileSync(scriptPath, 'utf8');
const store = Object.assign({}, scenario.session);
const jar = {};
const posts = [];
const held = [];
const preferred = [];
const storage = {
  getItem(k) {
    if (scenario.storageBlocked) { throw new Error('SecurityError'); }
    return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
  },
  setItem(k, v) {
    if (scenario.storageBlocked) { throw new Error('SecurityError'); }
    store[k] = String(v);
  },
};
function pageView(index) {
  const body = {dataset: {
    authenticated: 'true', timezoneUpdateUrl: '/tz/',
    preferredTimezone: scenario.savedOnServer ? scenario.savedOnServer : '',
  }};
  const doc = {
    body, readyState: 'complete',
    getElementById() { return null; }, addEventListener() {},
  };
  Object.defineProperty(doc, 'cookie', {
    get() { return Object.keys(jar).map((k) => k + '=' + jar[k]).join('; '); },
    set(v) {
      if (scenario.cookiesBlocked) { return; }
      const pair = v.split(';')[0];
      const at = pair.indexOf('=');
      jar[pair.slice(0, at)] = pair.slice(at + 1);
    },
  });
  const context = {
    document: doc,
    window: {sessionStorage: storage, document: doc},
    Intl: {DateTimeFormat() { return {resolvedOptions() { return {timeZone: scenario.zone}; }}; }},
    fetch(url, init) {
      posts.push(JSON.parse(init.body));
      const r = scenario.response;
      return new Promise((resolve) => {
        held.push(() => resolve({ok: r.ok, json() { return Promise.resolve(r.body); }}));
      });
    },
    JSON, Boolean, Promise, decodeURIComponent, encodeURIComponent,
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  preferred[index] = body;
}
function settle() {
  while (held.length) { held.shift()(); }
  return new Promise((resolve) => setTimeout(resolve, 5));
}
(async () => {
  const pages = scenario.pages || 1;
  const concurrent = scenario.concurrent || 1;
  for (let i = 0; i < pages; i++) {
    pageView(i);
    if (i + 1 >= concurrent) { await settle(); }
  }
  await settle();
  process.stdout.write(JSON.stringify({
    posts, session: store, cookies: jar,
    preferred: preferred.map((b) => b.dataset.preferredTimezone),
  }));
})();
"""


@skipIf(shutil.which("node") is None, "node is not installed")
class TimezonePreferenceScriptTests(SimpleTestCase):
    """Runs the shipped script in node with stubbed browser APIs."""

    REJECTED = {"ok": True, "body": {"status": "ignored"}}
    FAILED = {"ok": False, "body": {"error": "Invalid timezone"}}
    SAVED = {"ok": True, "body": {"status": "ok", "timezone": "Europe/Berlin", "label": "x"}}

    def run_session(self, *, zone, response, session=None, **scenario):
        scenario.update({"zone": zone, "response": response, "session": session or {}})
        completed = subprocess.run(
            ["node", "-e", NODE_HARNESS, str(SCRIPT_PATH), json.dumps(scenario)],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(completed.stdout)

    def test_rejected_zone_posts_once_per_browser_session(self):
        result = self.run_session(zone="Mars/Olympus", response=self.REJECTED, pages=4)

        self.assertEqual(result["posts"], [{"timezone": "Mars/Olympus", "passive": True}])

    def test_pages_started_before_any_response_post_once(self):
        # Two (or three) pages of one session start before either response
        # settles, then another page view follows (verifier reproduction).
        for response in (self.REJECTED, self.FAILED):
            with self.subTest(response=response):
                result = self.run_session(
                    zone="Mars/Olympus", response=response, pages=4, concurrent=3
                )

                self.assertEqual(len(result["posts"]), 1)

    def test_error_response_is_also_not_retried(self):
        result = self.run_session(zone="Mars/Olympus", response=self.FAILED, pages=3)

        self.assertEqual(len(result["posts"]), 1)

    def test_a_stored_zone_updates_the_page_and_is_not_posted_again(self):
        first = self.run_session(zone="Europe/Berlin", response=self.SAVED)
        # The next page view renders the stored zone from the server.
        later = self.run_session(
            zone="Europe/Berlin",
            response=self.SAVED,
            session=first["session"],
            savedOnServer="Europe/Berlin",
        )

        self.assertEqual(len(first["posts"]), 1)
        self.assertEqual(first["preferred"], ["Europe/Berlin"])
        self.assertEqual(later["posts"], [])

    def test_a_different_zone_after_a_rejection_still_posts(self):
        first = self.run_session(zone="Mars/Olympus", response=self.REJECTED)

        moved = self.run_session(
            zone="Europe/Berlin", response=self.SAVED, session=first["session"]
        )

        self.assertEqual(len(moved["posts"]), 1)

    def test_blocked_storage_falls_back_to_a_session_cookie(self):
        result = self.run_session(
            zone="Mars/Olympus",
            response=self.REJECTED,
            pages=3,
            concurrent=2,
            storageBlocked=True,
        )

        self.assertEqual(len(result["posts"]), 1)
        self.assertEqual(result["cookies"].get("dtc_timezone_posted"), "Mars%2FOlympus")

    def test_nowhere_to_remember_the_claim_posts_nothing(self):
        result = self.run_session(
            zone="Mars/Olympus",
            response=self.REJECTED,
            pages=2,
            storageBlocked=True,
            cookiesBlocked=True,
        )

        self.assertEqual(result["posts"], [])
