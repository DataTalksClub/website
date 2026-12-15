"""Studio join-code management: permissions, create, list states, early disable, secrecy.

Focused on ``slack_access.studio_join_codes``: the shared service contract is
exercised through the real ``join_codes.create_join_code``; seat mechanics
themselves are covered by the join-code flow tests.
"""

from datetime import timedelta

from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from core.models import AuditEvent

from ..join_codes import create_join_code, join_code_digest
from ..models import Application, SlackJoinCode, SlackJoinCodeUse

SECRET = "STREAM26"


def _grant(user, *codenames):
    """The Studio shell gate plus the section's explicit Slack permission."""

    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="core", codename="access_studio"),
        *Permission.objects.filter(content_type__app_label="slack_access", codename__in=codenames),
    )


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M")


class StudioJoinCodeAccessTests(TestCase):
    def setUp(self):
        self.list_url = reverse("studio:slack-join-codes")
        self.reviewer = make_studio_user(username="join-code-reviewer")
        _grant(self.reviewer, "review_applications")
        self.client = authenticated_studio_client(self.reviewer)

    def test_anonymous_is_sent_to_sign_in(self):
        response = Client().get(self.list_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.headers["Location"])

    def test_shell_staff_without_the_section_permission_is_refused(self):
        outsider = make_studio_user(username="join-code-outsider")
        response = authenticated_studio_client(outsider).get(self.list_url)
        self.assertEqual(response.status_code, 403)

    def test_reviewer_page_is_private(self):
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    def test_disable_needs_the_same_permission(self):
        code = create_join_code(
            label="guard",
            code=SECRET,
            starts_at=timezone.now() - timedelta(hours=1),
            expires_at=timezone.now() + timedelta(hours=1),
            created_by=self.reviewer,
        )
        outsider = make_studio_user(username="join-code-poster")
        url = reverse("studio:slack-join-code-disable", args=[code.pk])
        response = authenticated_studio_client(outsider).post(url)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(SlackJoinCode.objects.get(pk=code.pk).enabled)


class StudioJoinCodeCreateTests(TestCase):
    def setUp(self):
        self.list_url = reverse("studio:slack-join-codes")
        self.reviewer = make_studio_user(username="join-code-creator")
        _grant(self.reviewer, "review_applications")
        self.client = authenticated_studio_client(self.reviewer)
        self.window = {
            "starts_at": _stamp(timezone.now() - timedelta(hours=1)),
            "expires_at": _stamp(timezone.now() + timedelta(hours=3)),
        }

    def post_code(self, **overrides):
        payload = {
            "code": SECRET,
            "label": "Week 12 stream",
            **self.window,
            "max_joins": "",
        }
        payload.update(overrides)
        return self.client.post(self.list_url, payload)

    def test_create_routes_through_the_shared_service_and_never_stores_the_code(self):
        response = self.post_code(max_joins="50")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], f"{self.list_url}?saved=created")
        code = SlackJoinCode.objects.get()
        self.assertEqual(code.label, "Week 12 stream")
        self.assertEqual(code.digest, join_code_digest(SECRET))
        self.assertEqual(code.max_joins, 50)
        self.assertTrue(code.enabled)
        self.assertEqual(code.created_by, self.reviewer)
        self.assertNotIn(code.digest, response.content.decode())

    def test_empty_join_limit_means_unlimited(self):
        self.post_code()
        self.assertIsNone(SlackJoinCode.objects.get().max_joins)

    def test_creation_is_audited_without_secret_material(self):
        self.post_code()
        event = AuditEvent.objects.get(action="slack.join_code.created")
        self.assertEqual(event.actor_id, self.reviewer.pk)
        self.assertEqual(event.target_label, "Week 12 stream")
        blob = repr(event.metadata) + repr(event.changes)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(SlackJoinCode.objects.get().digest, blob)

    def test_validation_errors_name_the_field_and_never_echo_the_code(self):
        for overrides, _field, expected in (
            ({"code": "ab"}, "code", "6 to 32 letters"),
            ({"label": ""}, "label", "label"),
            (
                {
                    "starts_at": _stamp(timezone.now() + timedelta(hours=3)),
                    "expires_at": _stamp(timezone.now() + timedelta(hours=1)),
                },
                "expires_at",
                "after the start",
            ),
            ({"max_joins": "0"}, "max_joins", "positive whole number"),
            ({"max_joins": "1.5"}, "max_joins", "whole number"),
        ):
            with self.subTest(overrides=overrides):
                response = self.post_code(**overrides)
                self.assertEqual(response.status_code, 400)
                self.assertIn(expected, response.content.decode())
                self.assertNotIn(SECRET, response.content.decode())
                self.assertEqual(SlackJoinCode.objects.count(), 0)

    def test_duplicate_code_is_refused_without_revealing_it(self):
        self.post_code()
        response = self.post_code(label="Second try")
        self.assertEqual(response.status_code, 400)
        self.assertIn("already exists", response.content.decode())
        self.assertNotIn(SECRET, response.content.decode())
        self.assertEqual(SlackJoinCode.objects.count(), 1)


class StudioJoinCodeListTests(TestCase):
    def setUp(self):
        self.list_url = reverse("studio:slack-join-codes")
        self.reviewer = make_studio_user(username="join-code-watcher")
        _grant(self.reviewer, "review_applications")
        self.client = authenticated_studio_client(self.reviewer)
        now = timezone.now()
        self.scheduled = create_join_code(
            label="later",
            code="LATER26",
            starts_at=now + timedelta(hours=2),
            expires_at=now + timedelta(hours=4),
            created_by=self.reviewer,
        )
        self.active = create_join_code(
            label="live now",
            code=SECRET,
            starts_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
            created_by=self.reviewer,
            max_joins=5,
        )
        self.expired = create_join_code(
            label="done",
            code="DONEDT26",
            starts_at=now - timedelta(days=2),
            expires_at=now - timedelta(hours=1),
            created_by=self.reviewer,
        )
        self.disabled = create_join_code(
            label="stopped",
            code="STOPDT26",
            starts_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
            created_by=self.reviewer,
        )
        SlackJoinCode.objects.filter(pk=self.disabled.pk).update(enabled=False)
        # One confirmed join and one held seat on the active code.
        applicant = make_studio_user(username="join-code-joiner")
        application = Application.objects.create(
            user=applicant,
            state=Application.State.APPROVED,
            approval_source=Application.JOIN_CODE,
            join_code=self.active,
            redirect_digest="a" * 64,
            redirect_issued_at=now - timedelta(minutes=10),
        )
        SlackJoinCodeUse.objects.create(
            code=self.active, application=application, state=SlackJoinCodeUse.State.JOINED
        )
        held = make_studio_user(username="join-code-holder")
        held_application = Application.objects.create(
            user=held,
            state=Application.State.APPROVED,
            approval_source=Application.JOIN_CODE,
            join_code=self.active,
            redirect_digest="b" * 64,
            redirect_issued_at=now - timedelta(minutes=5),
        )
        SlackJoinCodeUse.objects.create(code=self.active, application=held_application)

    def test_page_shows_every_state_and_the_counts_separately(self):
        response = self.client.get(self.list_url)
        page = response.content.decode()
        for state in ("Scheduled", "Active", "Expired", "Disabled"):
            self.assertIn(state, page)
        for label in ("later", "live now", "done", "stopped"):
            self.assertIn(label, page)
        # One confirmed join of five; the held seat is listed separately.
        self.assertIn("1 of 5", page)
        self.assertIn("Reserved", page)
        # Unlimited rows say so instead of showing a fabricated ceiling.
        self.assertIn("(unlimited)", page)

    def test_timezone_is_named_once_and_matches_the_fields(self):
        page = self.client.get(self.list_url).content.decode()
        self.assertIn("Window (UTC)", page)
        self.assertIn("In UTC, the same clock the table above uses.", page)
        self.assertNotIn("Your local timezone", page)

    def test_expired_codes_offer_no_action_and_the_page_links_to_the_form(self):
        page = self.client.get(self.list_url).content.decode()
        expired_url = reverse("studio:slack-join-code-disable", args=[self.expired.pk])
        self.assertNotIn(expired_url, page)
        active_url = reverse("studio:slack-join-code-disable", args=[self.active.pk])
        self.assertIn(active_url, page)
        self.assertIn('href="#create-join-code"', page)

    def test_form_copy_says_the_code_is_never_displayed_again(self):
        page = self.client.get(self.list_url).content.decode()
        self.assertIn("Save your chosen code before you submit", page)
        self.assertNotIn("takes effect at once", page)

    def test_counts_come_from_the_seat_rows(self):
        self.client.get(self.list_url)
        refreshed = SlackJoinCode.objects.get(pk=self.active.pk)
        self.assertEqual(refreshed.joined_count, 1)
        self.assertEqual(refreshed.reserved_count, 1)
        self.assertEqual(refreshed.remaining, 3)


class StudioJoinCodeDisableTests(TestCase):
    def setUp(self):
        self.list_url = reverse("studio:slack-join-codes")
        self.reviewer = make_studio_user(username="join-code-operator")
        _grant(self.reviewer, "review_applications")
        self.client = authenticated_studio_client(self.reviewer)
        now = timezone.now()
        self.code = create_join_code(
            label="mid-stream",
            code=SECRET,
            starts_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=1),
            created_by=self.reviewer,
        )
        self.disable_url = reverse("studio:slack-join-code-disable", args=[self.code.pk])
        self.enable_url = reverse("studio:slack-join-code-enable", args=[self.code.pk])

    def test_disable_early_stops_the_code_and_is_audited(self):
        response = self.client.post(self.disable_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], f"{self.list_url}?saved=disabled")
        self.assertFalse(SlackJoinCode.objects.get(pk=self.code.pk).enabled)
        self.assertEqual(AuditEvent.objects.filter(action="slack.join_code.disabled").count(), 1)
        page = self.client.get(self.list_url).content.decode()
        self.assertIn("Disabled", page)
        self.assertIn("Enable", page)

    def test_enable_restores_the_code(self):
        self.client.post(self.disable_url)
        response = self.client.post(self.enable_url)
        self.assertEqual(response.headers["Location"], f"{self.list_url}?saved=enabled")
        self.assertTrue(SlackJoinCode.objects.get(pk=self.code.pk).enabled)
        self.assertEqual(AuditEvent.objects.filter(action="slack.join_code.enabled").count(), 1)

    def test_state_changes_are_post_only(self):
        self.assertEqual(self.client.get(self.disable_url).status_code, 405)
        self.assertEqual(self.client.get(self.enable_url).status_code, 405)
        # A refused method changes nothing.
        self.assertTrue(SlackJoinCode.objects.get(pk=self.code.pk).enabled)
        self.assertFalse(AuditEvent.objects.filter(action__startswith="slack.join_code").exists())
