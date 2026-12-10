import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.studio_roles import synchronize_studio_roles
from core.models import AuditEvent
from partners import services
from partners.models import PartnerCode, PartnerRedemption
from slack_access.models import Application


def person(name, *, staff=False, domain="dtcdev.click"):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@{domain}", is_staff=staff
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def make_code(**overrides):
    values = {
        "partner_name": "Synthetic Partner",
        "code": "SYNTH",
        "destination": "/community/slack/",
        "expires_at": timezone.now() + timedelta(days=30),
    }
    values.update(overrides)
    return PartnerCode.objects.create(**values)


class ResolveTests(TestCase):
    def test_resolve_is_case_insensitive_and_trims(self):
        code = make_code()
        self.assertEqual(services.resolve(" synth "), code)
        self.assertEqual(services.resolve("Synth"), code)

    def test_resolve_returns_none_for_every_unusable_state(self):
        make_code(code="EXPIRED", expires_at=timezone.now() - timedelta(seconds=1))
        make_code(code="OFF", is_disabled=True)
        make_code(code="FULL", max_redemptions=1, redemption_count=1)
        for value in ("EXPIRED", "OFF", "FULL", "MISSING", "", "x", "a b", None, 42, "Ü" * 5):
            with self.subTest(value=value):
                self.assertIsNone(services.resolve(value))

    def test_codes_are_stored_upper_case_and_unique(self):
        make_code()
        with self.assertRaises(IntegrityError):
            make_code(code="SYNTH", partner_name="Other")

    def test_lower_case_storage_is_refused_by_the_database(self):
        with self.assertRaises(IntegrityError):
            make_code(code="lower")

    def test_derived_code_comes_from_the_partner_name_and_stays_unique(self):
        self.assertEqual(services.derive_code("Acme Corp"), "ACME-CORP")
        make_code(code="ACME-CORP")
        self.assertEqual(services.derive_code("Acme Corp"), "ACME-CORP-2")
        self.assertEqual(services.derive_code("Q"), "Q-PARTNER")

    def test_destination_must_be_a_local_resolvable_path(self):
        self.assertEqual(services.clean_destination(" /community/slack/ "), "/community/slack/")
        self.assertEqual(
            services.clean_destination("/community/slack/?utm_source=x"),
            "/community/slack/?utm_source=x",
        )
        for value in (
            "https://evil.example/",
            "//evil.example/",
            "community/slack/",
            "/\\evil.example",
            "/community/slack/ x",
            "/no-such-page-anywhere/zzz/",
            "/p/SYNTH/",
            None,
        ):
            with self.subTest(value=value), self.assertRaises(services.PartnerCodeError):
                services.clean_destination(value)

    def test_destination_url_prefills_the_partner_parameter(self):
        code = make_code(destination="/events/?utm_source=x&partner=OLD")
        self.assertEqual(services.destination_url(code), "/events/?utm_source=x&partner=SYNTH")

    def test_a_slack_destination_opens_the_join_section(self):
        # Both Slack destinations land on the Join Slack section of /slack,
        # keeping their own query (intake 2955fb98).
        for destination in ("/community/slack/?utm_source=x&partner=OLD", "/slack?utm_source=x"):
            with self.subTest(destination):
                PartnerCode.objects.all().delete()
                code = make_code(destination=destination)
                self.assertEqual(
                    services.destination_url(code),
                    "/slack?join=1&utm_source=x&partner=SYNTH#join",
                )


class EmailRuleTests(TestCase):
    def test_no_rule_accepts_any_address(self):
        self.assertTrue(services.check_email(make_code(), "dev+a@dtcdev.click"))

    def test_rule_accepts_domain_and_subdomains_only(self):
        code = make_code(email_domain="example.com")
        self.assertTrue(services.check_email(code, "dev@example.com"))
        self.assertTrue(services.check_email(code, "dev@Eng.Example.COM"))
        for email in (
            "dev@badexample.com",
            "dev@example.com.evil.test",
            "dev@example.co",
            "example.com",
            "",
            None,
            "a@b@example.com",
        ):
            with self.subTest(email=email):
                self.assertFalse(services.check_email(code, email))


class RedeemTests(TestCase):
    def setUp(self):
        self.user = person("member")

    def test_redeem_is_idempotent_per_user_and_stores_domain_only(self):
        code = make_code()
        first = services.redeem(code, self.user, "intent-1")
        again = services.redeem(code, self.user, "intent-1")
        assert first is not None
        self.assertEqual(first, again)
        self.assertEqual(first.email_domain, "dtcdev.click")
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)
        self.assertEqual(PartnerRedemption.objects.count(), 1)
        stored = PartnerRedemption.objects.values().get()
        self.assertNotIn(self.user.email, str(stored))

    def test_limit_is_enforced_and_repeats_still_return_the_existing_row(self):
        code = make_code(max_redemptions=1)
        mine = services.redeem(code, self.user, "a")
        self.assertIsNone(services.redeem(code, person("second"), "b"))
        self.assertEqual(services.redeem(code, self.user, "a"), mine)
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)
        self.assertIsNone(services.resolve("SYNTH"))

    def test_limit_holds_when_the_code_object_is_stale(self):
        code = make_code(max_redemptions=2)
        stale = PartnerCode.objects.get(pk=code.pk)
        self.assertIsNotNone(services.redeem(code, person("a"), "a"))
        self.assertIsNotNone(services.redeem(code, person("b"), "b"))
        self.assertIsNone(services.redeem(stale, person("c"), "c"))
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 2)

    def test_concurrent_duplicate_rolls_back_its_count(self):
        code = make_code()
        services.redeem(code, self.user, "a")
        with patch.object(services, "_existing", side_effect=[None, "existing"]):
            self.assertEqual(services.redeem(code, self.user, "b"), "existing")
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)

    def test_domain_rule_blocks_redemption(self):
        code = make_code(email_domain="example.com")
        self.assertIsNone(services.redeem(code, self.user, "a"))
        self.assertIsNotNone(services.redeem(code, None, "b", email="dev@team.example.com"))

    def test_unusable_codes_and_bad_input_return_none_without_raising(self):
        self.assertIsNone(services.redeem(None, self.user, "a"))
        self.assertIsNone(services.redeem(make_code(code="OFF", is_disabled=True), self.user, "a"))
        expired = make_code(code="OLD", expires_at=timezone.now() - timedelta(days=1))
        self.assertIsNone(services.redeem(expired, self.user, "a"))
        code = make_code()
        self.assertIsNone(services.redeem(code, None, ""))
        self.assertIsNone(services.redeem(code, AnonymousUser(), ""))
        self.assertIsNone(services.redeem(code, self.user, "x" * 129))
        self.assertIsNone(services.redeem(code, None, None))  # type: ignore[arg-type]
        # A verified user needs no intent reference; a junk reference is ignored.
        self.assertIsNotNone(services.redeem(code, self.user, None))  # type: ignore[arg-type]
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)

    def test_anonymous_intent_binds_the_verified_user_later(self):
        code = make_code()
        pending = services.redeem(code, None, "intent-7", email="dev+x@dtcdev.click")
        assert pending is not None
        self.assertIsNone(pending.user)
        self.assertEqual(services.redeem(code, None, "intent-7"), pending)
        bound = services.redeem(code, self.user, "intent-7")
        assert bound is not None
        self.assertEqual(bound.pk, pending.pk)
        self.assertEqual(bound.user, self.user)
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)
        # Another account cannot take over an intent that is already bound.
        self.assertIsNone(services.redeem(code, person("other"), "intent-7"))

    def test_user_with_an_earlier_redemption_retires_a_second_anonymous_intent(self):
        code = make_code()
        mine = services.redeem(code, self.user, "first")
        services.redeem(code, None, "second")
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 2)
        self.assertEqual(services.redeem(code, self.user, "second"), mine)
        code.refresh_from_db()
        self.assertEqual(code.redemption_count, 1)
        self.assertEqual(PartnerRedemption.objects.count(), 1)

    def test_redemption_never_changes_slack_access(self):
        pending_user = person("pending")
        application = Application.objects.create(
            user=pending_user, who="Synthetic", work="Synthetic", what="Synthetic"
        )
        before = Application.objects.values().get(pk=application.pk)
        code = make_code()
        self.assertIsNotNone(services.redeem(code, pending_user, "intent"))
        self.assertIsNotNone(services.redeem(code, self.user, "intent-2"))
        self.assertEqual(Application.objects.values().get(pk=application.pk), before)
        self.assertEqual(before["state"], Application.State.PENDING)
        self.assertFalse(Application.objects.filter(user=self.user).exists())
        self.assertFalse(hasattr(self.user, "slack_membership"))


class PartnerLinkTests(TestCase):
    def test_valid_link_remembers_the_code_and_redirects_with_prefill(self):
        make_code(destination="/community/slack/")
        response = self.client.get("/p/synth/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/slack?join=1&partner=SYNTH#join")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.session[services.SESSION_KEY], "SYNTH")

    def test_every_invalid_reason_gets_the_same_neutral_page(self):
        make_code(code="EXPIRED", expires_at=timezone.now() - timedelta(seconds=1))
        make_code(code="OFF", is_disabled=True)
        make_code(code="FULL", max_redemptions=1, redemption_count=1)
        bodies = set()
        for value in ("EXPIRED", "OFF", "FULL", "MISSING"):
            response = self.client.get(f"/p/{value}/")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertContains(response, "This partner link is not available")
            path = response.wsgi_request.path
            # The shell may echo the request path (e.g. a sign-in ``next``); the
            # page itself must say nothing about why the code is unusable.
            body = response.content.decode().replace(path, "").replace(quote(path, safe=""), "")
            body = re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", body)
            for word in ("expired", "disabled", "limit", "exhausted", value):
                self.assertNotIn(word, body)
            bodies.add(body)
        self.assertEqual(len(bodies), 1)

    def test_invalid_link_forgets_an_earlier_code(self):
        make_code()
        self.client.get("/p/SYNTH/")
        self.client.get("/p/MISSING/")
        self.assertNotIn(services.SESSION_KEY, self.client.session)

    def test_remembered_code_is_re_resolved(self):
        code = make_code()
        self.client.get("/p/SYNTH/")
        request = self.client.get("/p/SYNTH/").wsgi_request
        self.assertEqual(services.remembered_code(request), code)
        code.is_disabled = True
        code.save()
        self.assertIsNone(services.remembered_code(request))
        self.assertNotIn(services.SESSION_KEY, request.session)

    def test_link_refuses_writes(self):
        make_code()
        self.assertEqual(self.client.post("/p/SYNTH/").status_code, 405)


class StudioTests(TestCase):
    def setUp(self):
        self.staff = person("operator", staff=True)
        self.staff.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio"),
            Permission.objects.get(
                content_type__app_label="partners", codename="manage_partner_codes"
            ),
        )
        self.list_url = reverse("studio:partner-code-list")

    def form(self, **overrides):
        data = {
            "partner_name": "Acme Corp",
            "code": "",
            "destination": "/community/slack/",
            "expires_at": (timezone.now() + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M"),
            "max_redemptions": "5",
            "email_domain": "",
        }
        data.update(overrides)
        return data

    def test_list_rows_label_every_cell_so_a_phone_can_stack_them(self):
        make_code(max_redemptions=25)
        self.client.force_login(self.staff)
        body = self.client.get(self.list_url).content.decode()
        self.assertIn('class="admin-table partner-code-table"', body)
        self.assertIn("@media (max-width: 35.99rem)", body)
        for label in ("Partner", "Status", "Redemptions", "Expires (UTC)", "Destination"):
            self.assertIn(f'data-label="{label}"', body)

    def test_anonymous_is_sent_to_sign_in_and_others_are_denied(self):
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

        no_permission = person("studio-only", staff=True)
        no_permission.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio")
        )
        self.client.force_login(no_permission)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.assertEqual(self.client.post(self.list_url, self.form()).status_code, 403)
        self.assertFalse(PartnerCode.objects.exists())

        superuser = get_user_model().objects.create_superuser(
            username="root", email="dev+root@dtcdev.click", password="x"
        )
        self.client.force_login(superuser)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)

    def test_list_shows_codes_with_redemption_counts(self):
        code = make_code(max_redemptions=3)
        services.redeem(code, person("a"), "a")
        self.client.force_login(self.staff)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, "SYNTH")
        self.assertContains(response, "1 / 3")

    def test_create_derives_the_code_and_audits(self):
        self.client.force_login(self.staff)
        response = self.client.post(self.list_url, self.form(email_domain="@Example.COM"))
        code = PartnerCode.objects.get()
        self.assertRedirects(
            response,
            reverse("studio:partner-code-detail", args=[code.public_id]) + "?saved=created",
        )
        self.assertEqual(code.code, "ACME-CORP")
        self.assertEqual(code.email_domain, "example.com")
        self.assertEqual(code.max_redemptions, 5)
        self.assertEqual(code.created_by, self.staff)
        event = AuditEvent.objects.get(action="partners.code.created")
        self.assertEqual(event.actor_id, self.staff.pk)

    def test_create_normalizes_a_typed_code_and_rejects_duplicates(self):
        self.client.force_login(self.staff)
        self.client.post(self.list_url, self.form(code="spring-26"))
        self.assertTrue(PartnerCode.objects.filter(code="SPRING-26").exists())
        response = self.client.post(self.list_url, self.form(code="Spring-26"))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "already in use", status_code=400)

    def test_create_reports_field_errors(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            self.list_url,
            self.form(
                destination="https://evil.example/",
                email_domain="not a domain",
                code="-x-",
                expires_at=(timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            ),
        )
        self.assertEqual(response.status_code, 400)
        for field in ("destination", "email_domain", "code", "expires_at"):
            self.assertIn(field, response.context["field_errors"])
        self.assertFalse(PartnerCode.objects.exists())

    def test_edit_keeps_the_code_and_validates_the_limit(self):
        code = make_code()
        services.redeem(code, person("a"), "a")
        services.redeem(code, person("b"), "b")
        self.client.force_login(self.staff)
        url = reverse("studio:partner-code-detail", args=[code.public_id])
        self.assertContains(self.client.get(url), "/p/SYNTH/")
        response = self.client.post(url, self.form(code="HIJACK", max_redemptions="1"))
        self.assertEqual(response.status_code, 400)
        response = self.client.post(url, self.form(code="HIJACK", partner_name="Renamed"))
        self.assertRedirects(response, url + "?saved=updated")
        code.refresh_from_db()
        self.assertEqual(code.code, "SYNTH")
        self.assertEqual(code.partner_name, "Renamed")
        self.assertEqual(code.redemption_count, 2)
        self.assertTrue(AuditEvent.objects.filter(action="partners.code.updated").exists())

    def test_disable_and_enable_control_the_link(self):
        code = make_code()
        self.client.force_login(self.staff)
        url = reverse("studio:partner-code-disable", args=[code.public_id])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(url, {"action": "disable"})
        code.refresh_from_db()
        self.assertTrue(code.is_disabled)
        self.assertIsNotNone(code.disabled_at)
        self.assertContains(self.client.get("/p/SYNTH/"), "not available")
        self.client.post(url, {"action": "enable"})
        code.refresh_from_db()
        self.assertFalse(code.is_disabled)
        self.assertEqual(self.client.get("/p/SYNTH/").status_code, 302)
        self.assertEqual(
            set(
                AuditEvent.objects.filter(action__startswith="partners.code.").values_list(
                    "action", flat=True
                )
            ),
            {"partners.code.disabled", "partners.code.enabled"},
        )


class RoleTests(TestCase):
    def test_partner_permission_is_in_the_reviewed_roles_only(self):
        synchronize_studio_roles()
        holders = set(
            Group.objects.filter(
                permissions__content_type__app_label="partners",
                permissions__codename="manage_partner_codes",
            ).values_list("name", flat=True)
        )
        self.assertEqual(holders, {"site_admin", "content_operator"})
