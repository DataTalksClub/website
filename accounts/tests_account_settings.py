from pathlib import Path

from allauth.socialaccount.models import SocialAccount, SocialApp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse

from accounts.studio_roles import synchronize_studio_roles
from accounts.tests_account_settings_base import AccountSettingsViewTestBase
from courses.models.learner_profile import LearnerProfile


class AccountSettingsRouteTests(SimpleTestCase):
    def test_account_settings_uses_settings_and_not_the_allauth_connections_route(self):
        self.assertEqual(reverse("account_settings"), "/accounts/settings/")
        self.assertEqual(resolve("/accounts/settings/").url_name, "account_settings")

        # allauth's connections URL is kept — allauth reverses it itself after a
        # provider is connected — but it now leads into the sign-in methods
        # section of settings rather than to a page of its own.
        self.assertEqual(reverse("socialaccount_connections"), "/accounts/3rdparty/")
        self.assertEqual(
            resolve("/accounts/3rdparty/").func.__name__,
            "social_connections_moved",
        )


class AccountSettingsThemeAssetTests(SimpleTestCase):
    def test_settings_toggle_applies_the_shared_theme_state_and_storage_key(self):
        script = (
            Path(settings.BASE_DIR) / "courses" / "static" / "settings_toggles.js"
        ).read_text()

        self.assertIn("window.applyDarkModePreference?.(data.value);", script)
        # The signed-out key is refreshed from the account so signing out does
        # not flip the theme.  It is only ever read back when the body is not
        # authenticated, so it cannot diverge from the account that owns it.
        self.assertIn("localStorage.setItem('darkMode', data.value.toString());", script)

    def test_the_shared_shell_never_reads_the_browser_key_while_signed_in(self):
        shell = (
            Path(settings.BASE_DIR) / "templates" / "core" / "_site_shell_foot.html"
        ).read_text()
        head = (
            Path(settings.BASE_DIR) / "templates" / "core" / "_site_shell_head.html"
        ).read_text()

        # Pre-paint: the stored value is applied only for a signed-out visitor.
        self.assertIn("data-authenticated') !== 'true'", head)
        # The pill exists only for a signed-out visitor, and the shell script
        # reads the browser key only once it has found that pill.  The signed-in
        # account-menu switch posts to the account and never reads the key.
        self.assertIn("{% if not user.is_authenticated %}", head)
        guard = shell.index("if (!toggle) {")
        self.assertNotIn("localStorage.getItem", shell[:guard])
        self.assertIn("localStorage.getItem('darkMode')", shell[guard:])


class AccountSettingsAuthViewTestCase(AccountSettingsViewTestBase):
    def test_account_settings_requires_login(self):
        account_settings_url = reverse("account_settings")
        login_url = reverse("login")
        expected_redirect_url = f"{login_url}?next={account_settings_url}"

        response = self.client.get(account_settings_url)

        self.assertEqual(response.status_code, 302)
        is_expected_redirect = response.url.startswith(expected_redirect_url)
        self.assertTrue(is_expected_redirect)


class AccountSettingsOverviewViewTestCase(AccountSettingsViewTestBase):
    def test_account_settings_shows_user_and_enrolled_courses(self):
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")
        courses_studio_url = reverse("studio_courses_course_list")

        response = self.client.get(account_settings_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "student@example.com")
        self.assertContains(response, "Data Course")
        self.assertContains(response, "Student One")
        self.assertNotContains(response, courses_studio_url)
        self.assertNotContains(
            response,
            'class="nav-link user-menu-item" href="/courses">Courses</a>',
        )

    def test_account_settings_uses_lavender_content_without_an_eyebrow(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("account_settings"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertRegex(
            body,
            r'<section\s+class="band band-lavender"\s+id="account-settings-content"',
        )
        self.assertIn('<h1 id="account-settings-heading">Account settings</h1>', body)
        self.assertNotIn('class="mono-label mono-label-indigo">Account</p>', body)

    def test_the_lede_names_every_section_the_page_actually_owns(self):
        """The page absorbed the theme and sign-in methods; the lede said neither."""

        self.client.force_login(self.user)

        body = self.client.get(reverse("account_settings")).content.decode()

        lede_start = body.index('class="settings-lede"')
        lede = body[lede_start : body.index("</p>", lede_start)]
        for section in (
            "profile details",
            "display preferences",
            "sign-in methods",
            "email subscriptions",
            "course enrollments",
        ):
            with self.subTest(section=section):
                self.assertIn(section, lede)
        self.assertNotIn("certificate name, timezone, theme preference", body)

    def test_account_theme_toggle_updates_shared_state_and_persists_on_reload(self):
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")

        light_response = self.client.get(account_settings_url)
        self.assertContains(light_response, 'data-dark-mode="false"')
        self.assertContains(light_response, "window.applyDarkModePreference = apply;")
        self.assertContains(light_response, 'src="/static/settings_toggles.js"')

        toggle_response = self.client.post(
            reverse("update_account_toggle"),
            {"field": "dark_mode", "value": "true"},
        )

        self.assertEqual(toggle_response.status_code, 200)
        self.assertEqual(toggle_response.json()["dark_mode"], True)
        dark_response = self.client.get(account_settings_url)
        self.assertContains(dark_response, 'class="dark dark-mode"')
        self.assertContains(dark_response, 'data-dark-mode="true"')

    def test_theme_leads_display_preferences_and_replaces_the_masthead_pill(self):
        """The signed-in theme control lives here, and only here.

        It is grouped with the other display preference (timezone) and comes
        first in that group, because it is what a member arrives looking for now
        that the masthead pill is the signed-out control.
        """

        self.client.force_login(self.user)

        response = self.client.get(reverse("account_settings"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="dark-mode-toggle"', body)

        section = body.index('id="display-preferences-section"')
        theme = body.index('for="id_dark_mode"')
        timezone = body.index('for="id_preferred_timezone"')
        email_subscriptions = body.index('id="email-subscriptions-heading"')
        self.assertLess(section, theme)
        self.assertLess(theme, timezone)
        self.assertLess(timezone, email_subscriptions)
        self.assertIn(
            f'data-toggle-url="{reverse("update_account_toggle")}"',
            body,
        )

    def test_the_account_menu_offers_a_dark_mode_switch_on_the_account(self):
        """Owner feedback: switch light/dark quickly from the account dropdown.

        The row writes the same account field as Display preferences, and its
        pressed state is the served theme, so it never disagrees with the page.
        """

        self.client.force_login(self.user)
        toggle_url = reverse("update_account_toggle")

        light = self.client.get(reverse("home")).content.decode()
        panel = light[light.index('class="mobile-nav-panel user-menu-panel"') :]
        panel = panel[: panel.index("</details>")]
        self.assertIn('id="account-theme-toggle"', panel)
        self.assertIn(f'data-toggle-url="{toggle_url}"', panel)
        self.assertIn('aria-pressed="false"', panel)
        self.assertIn(">Dark mode</span>", panel)
        self.assertLess(panel.index("account-theme-toggle"), panel.index(">Logout</a>"))

        self.client.post(toggle_url, {"field": "dark_mode", "value": "true"})
        dark = self.client.get(reverse("home")).content.decode()
        toggle_start = dark.index('id="account-theme-toggle"')
        self.assertIn('aria-pressed="true"', dark[toggle_start : dark.index(">", toggle_start)])

        self.client.logout()
        signed_out = self.client.get(reverse("home")).content.decode()
        self.assertNotIn('id="account-theme-toggle"', signed_out)
        self.assertIn('id="dark-mode-toggle"', signed_out)

    def test_the_settings_page_can_apply_a_theme_without_a_masthead_pill(self):
        """The shared apply hook must not be gated on the pill that page lacks.

        ``settings_toggles.js`` calls ``window.applyDarkModePreference`` so the
        new theme lands on the page the member changed it on.  The shell script
        returns early when there is no ``#dark-mode-toggle`` — as on this page —
        so the assignment has to happen before that guard.
        """

        self.client.force_login(self.user)

        body = self.client.get(reverse("account_settings")).content.decode()

        assignment = body.index("window.applyDarkModePreference = apply;")
        guard = body.index("if (!toggle) {")
        self.assertLess(assignment, guard)

    def test_account_menu_uses_studio_for_authorized_course_operator(self):
        """Studio is the one management entry point the account menu offers.

        The account page joined the design system shell with issue #179, and that
        shell's account menu carries a single ``Studio`` destination instead of
        the adopted shell's deeper ``Studio Courses`` row.  The characterized
        rule is unchanged: an explicitly authorized course operator reaches
        management through Studio, and through nothing else.
        """

        self.user.is_staff = True
        self.user.save()
        groups = {group.name: group for group in synchronize_studio_roles()}
        self.user.groups.add(groups["course_operator"])
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")
        studio_url = reverse("studio:home")
        courses_studio_url = reverse("studio_courses_course_list")

        response = self.client.get(account_settings_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{studio_url}">Studio</a>')
        self.assertNotContains(response, courses_studio_url)

    def test_account_settings_renders_with_local_email_preferences(self):
        self.user.email_course_updates = False
        self.user.save(update_fields=["email_course_updates"])
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")

        response = self.client.get(account_settings_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            "email_submission_confirmations",
            response.context["form"].fields,
        )


class AccountSettingsProfileViewTestCase(AccountSettingsViewTestBase):
    def test_account_settings_updates_profile(self):
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")
        payload = self.account_settings_profile_payload()

        response = self.client.post(account_settings_url, payload)

        self.assertRedirects(response, account_settings_url)
        self.assert_profile_update_saved()

    def test_account_settings_save_is_confirmed_at_the_top_of_the_page(self):
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")

        response = self.client.post(
            account_settings_url, self.account_settings_profile_payload(), follow=True
        )

        body = response.content.decode()
        confirmation = (
            '<div class="callout callout-info flash-message" role="status">'
        )
        self.assertEqual(body.count(confirmation), 1)
        self.assertIn("Your account settings are saved.", body)
        # Above the form the member just saved, not down in sign-in methods.
        self.assertLess(body.index(confirmation), body.index('<form method="post">'))
        again = self.client.get(account_settings_url).content.decode()
        self.assertNotIn("Your account settings are saved.", again)

    def test_invalid_account_settings_save_is_not_confirmed(self):
        self.client.force_login(self.user)
        payload = self.account_settings_profile_payload()
        payload["github_url"] = "not a url"

        response = self.client.post(reverse("account_settings"), payload)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Your account settings are saved.")

    def test_account_settings_profile_save_preserves_dark_mode_toggle(self):
        LearnerProfile.objects.update_or_create(user=self.user, defaults={"dark_mode": True})
        self.client.force_login(self.user)
        account_settings_url = reverse("account_settings")
        payload = {
            "certificate_name": "Student Certificate",
            "github_url": "",
            "linkedin_url": "",
            "personal_website_url": "",
            "about_me": "",
        }

        response = self.client.post(account_settings_url, payload)

        self.assertRedirects(response, account_settings_url)
        self.user.refresh_from_db()
        self.assertTrue(LearnerProfile.objects.get(user=self.user).dark_mode)


class AccountSettingsRoleAndCountryTestCase(AccountSettingsViewTestBase):
    """Owner feedback: Role showed a raw "data_engineer" in a text box.

    Role and country offer course registration's own choices: the role select
    over ``CourseRegistration.Role`` and the shared country combobox.
    """

    def set_profile(self, **values):
        LearnerProfile.objects.update_or_create(user=self.user, defaults=values)

    def settings_body(self):
        self.client.force_login(self.user)
        return self.client.get(reverse("account_settings")).content.decode()

    def test_role_is_a_select_with_the_stored_value_selected_by_label(self):
        self.set_profile(registration_role="data_engineer")

        body = self.settings_body()

        select_start = body.index('<select name="registration_role"')
        select = body[select_start : body.index("</select>", select_start)]
        self.assertIn('<option value="data_engineer" selected>Data Engineer</option>', select)
        self.assertIn('<option value="student_stem">Student (STEM)</option>', select)
        self.assertNotIn('name="registration_role" value="data_engineer"', body)

    def test_a_role_stored_as_its_label_selects_that_option(self):
        from accounts.forms import AccountSettingsForm

        self.set_profile(registration_role="Data Engineer")

        form = AccountSettingsForm(instance=self.user)

        self.assertEqual(form["registration_role"].value(), "data_engineer")

    def test_an_unknown_stored_role_stays_selectable(self):
        from accounts.forms import AccountSettingsForm

        self.set_profile(registration_role="astronaut")

        form = AccountSettingsForm(instance=self.user)

        self.assertIn(("astronaut", "astronaut"), form.fields["registration_role"].choices)

    def test_country_uses_the_registration_combobox_and_list(self):
        self.set_profile(country="Germany")

        body = self.settings_body()

        self.assertIn('<div class="country-combobox-field">', body)
        self.assertIn("data-country-combobox-input", body)
        self.assertIn('value="Germany"', body)
        self.assertIn('<script id="country-options-json" type="application/json">', body)
        self.assertIn("data-country-combobox-panel", body)
        self.assertIn("/static/country_combobox.js", body)

    def test_saving_a_country_matches_the_list_and_derives_the_region(self):
        from core.countries import region_for_country

        self.client.force_login(self.user)
        payload = {
            **self.account_settings_profile_payload(),
            "country": "germany",
            "registration_role": "data_analyst",
        }

        response = self.client.post(reverse("account_settings"), payload)

        self.assertRedirects(response, reverse("account_settings"))
        profile = LearnerProfile.objects.get(user=self.user)
        self.assertEqual(profile.country, "Germany")
        self.assertEqual(profile.region, region_for_country("Germany"))
        self.assertEqual(profile.registration_role, "data_analyst")

    def test_an_unlisted_country_is_refused_but_an_unchanged_one_saves(self):
        self.set_profile(country="United States of America")
        self.client.force_login(self.user)
        payload = self.account_settings_profile_payload()

        refused = self.client.post(reverse("account_settings"), {**payload, "country": "Atlantis"})
        self.assertEqual(refused.status_code, 200)
        self.assertContains(refused, "Select a valid country.")

        kept = self.client.post(
            reverse("account_settings"), {**payload, "country": "United States of America"}
        )
        self.assertRedirects(kept, reverse("account_settings"))
        self.assertEqual(
            LearnerProfile.objects.get(user=self.user).country, "United States of America"
        )

    def test_an_unknown_role_is_refused(self):
        self.client.force_login(self.user)
        payload = {**self.account_settings_profile_payload(), "registration_role": "wizard"}

        response = self.client.post(reverse("account_settings"), payload)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice.")
        self.assertFalse(
            LearnerProfile.objects.filter(user=self.user, registration_role="wizard").exists()
        )


class AccountSignInMethodsViewTestCase(AccountSettingsViewTestBase):
    """Sign-in methods live in account settings, not on a page of their own."""

    def setUp(self):
        super().setUp()
        SocialApp.objects.create(
            provider="github",
            name="GitHub",
            client_id="client",
            secret="secret",
        ).sites.add(Site.objects.get_current())

    def link_github(self, user=None, uid="4242"):
        return SocialAccount.objects.create(
            user=user or self.user,
            provider="github",
            uid=uid,
            extra_data={"login": "student"},
        )

    def test_the_old_connections_page_leads_into_the_settings_section(self):
        self.client.force_login(self.user)

        response = self.client.get("/accounts/3rdparty/")

        self.assertRedirects(
            response,
            f"{reverse('account_settings')}#sign-in-methods",
            fetch_redirect_response=False,
        )

    def test_the_old_connections_page_still_requires_a_session(self):
        response = self.client.get("/accounts/3rdparty/")

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_settings_lists_each_linked_provider_with_its_own_disconnect(self):
        self.link_github()
        self.client.force_login(self.user)

        response = self.client.get(reverse("account_settings"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="sign-in-methods"', body)
        self.assertIn('<h2 id="sign-in-methods-heading">Sign-in methods</h2>', body)
        self.assertIn("GitHub", body)
        self.assertIn("student", body)
        self.assertIn(f'action="{reverse("disconnect_social_account")}"', body)
        # Identity is its own section, after the profile form rather than
        # inside it: an HTML form cannot nest, and each disconnect is a POST.
        self.assertLess(body.index("</form>"), body.index('id="sign-in-methods"'))
        self.assertLess(
            body.index('id="sign-in-methods"'),
            body.index('id="email-subscriptions-heading"'),
        )

    def add_slack_app(self):
        SocialApp.objects.create(
            provider="slack",
            name="Slack",
            client_id="client",
            secret="secret",
        ).sites.add(Site.objects.get_current())

    def add_section(self, body):
        start = body.index('id="sign-in-methods"')
        return body[start : body.index("</section>", start)]

    def test_add_a_sign_in_method_offers_only_unconnected_providers(self):
        """Owner feedback: Google and Slack were offered though both were linked."""

        self.add_slack_app()
        self.link_github()
        self.client.force_login(self.user)

        section = self.add_section(self.client.get(reverse("account_settings")).content.decode())

        self.assertIn("Add a sign-in method", section)
        self.assertIn("Connect Slack", section)
        self.assertNotIn("Connect GitHub", section)

    def test_every_provider_connected_hides_the_add_heading(self):
        self.add_slack_app()
        self.link_github()
        SocialAccount.objects.create(user=self.user, provider="slack", uid="U42")
        self.client.force_login(self.user)

        section = self.add_section(self.client.get(reverse("account_settings")).content.decode())

        self.assertNotIn("Add a sign-in method", section)
        self.assertNotIn("Connect ", section)
        self.assertIn("Disconnect", section)

    # The suite shares one cache across parallel workers, and allauth's login
    # rate limit keys on the client address, so the real login POST here must
    # not depend on how many other tests signed in first.
    @override_settings(ACCOUNT_RATE_LIMITS=False)
    def test_no_stale_signed_in_message_on_the_settings_page(self):
        """allauth's "Successfully signed in as ..." is never queued.

        Few pages render queued messages, so it waited for the next visit to
        account settings and showed up there long after the sign-in.
        """

        from allauth.account.models import EmailAddress

        self.user.set_password("settings-pass-123")
        self.user.save()
        EmailAddress.objects.update_or_create(
            user=self.user,
            email=self.user.email,
            defaults={"verified": True, "primary": True},
        )

        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": "settings-pass-123"},
        )
        self.assertEqual(response.status_code, 302)
        body = self.client.get(reverse("account_settings")).content.decode()

        self.assertNotIn("Successfully signed in", body)
        self.assertNotIn('class="callout callout-info flash-message"', body)

    def test_a_change_the_member_just_made_is_still_reported(self):
        from django.contrib.messages import SUCCESS, get_messages
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.contrib.sessions.backends.db import SessionStore
        from django.test import RequestFactory

        from accounts.auth import AccountAdapter

        request = RequestFactory().get("/")
        request.session = SessionStore()
        request._messages = FallbackStorage(request)
        adapter = AccountAdapter(request)

        adapter.add_message(request, SUCCESS, "account/messages/logged_in.txt", {"user": self.user})
        adapter.add_message(request, SUCCESS, "socialaccount/messages/account_connected.txt")

        self.assertEqual(
            [str(message) for message in get_messages(request)],
            ["The third-party account has been connected."],
        )

    def test_settings_explains_the_empty_state_without_offering_a_disconnect(self):
        self.client.force_login(self.user)

        body = self.client.get(reverse("account_settings")).content.decode()

        self.assertIn('id="sign-in-methods"', body)
        self.assertIn("Email and password", body)
        self.assertNotIn(f'action="{reverse("disconnect_social_account")}"', body)

    def test_disconnect_removes_the_provider_and_returns_to_the_section(self):
        from allauth.account.models import EmailAddress

        self.user.set_password("a-usable-password")
        self.user.save(update_fields=["password"])
        # With mandatory verification allauth also wants a verified address
        # before the account may lose a provider.
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        connection = self.link_github()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("disconnect_social_account"),
            {"account": connection.pk},
        )

        self.assertRedirects(
            response,
            f"{reverse('account_settings')}#sign-in-methods",
            fetch_redirect_response=False,
        )
        self.assertFalse(SocialAccount.objects.filter(pk=connection.pk).exists())

    def test_disconnect_refuses_to_remove_the_only_way_back_in(self):
        """allauth's own guard decides; this page does not restate the rule."""

        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        connection = self.link_github()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("disconnect_social_account"),
            {"account": connection.pk},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(SocialAccount.objects.filter(pk=connection.pk).exists())
        self.assertContains(response, "password")
        # The refusal is an error, drawn by the shared messages partial inside
        # the section the redirect returns to.
        body = response.content.decode()
        refusal = '<div class="callout callout-attention flash-message" role="alert">'
        self.assertEqual(body.count(refusal), 1)
        self.assertGreater(body.index(refusal), body.index('id="sign-in-methods"'))

    def test_disconnect_ignores_a_primary_key_that_is_not_this_account(self):
        other = get_user_model().objects.create_user(
            username="other-member@example.invalid",
            email="other-member@example.invalid",
        )
        connection = self.link_github(user=other, uid="9999")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("disconnect_social_account"),
            {"account": connection.pk},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(SocialAccount.objects.filter(pk=connection.pk).exists())

    def test_disconnect_needs_a_session_and_a_post(self):
        disconnect_url = reverse("disconnect_social_account")

        anonymous = self.client.post(disconnect_url, {"account": "1"})
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn(reverse("login"), anonymous.url)

        self.client.force_login(self.user)
        self.assertEqual(self.client.get(disconnect_url).status_code, 405)


class AccountSettingsWriteBudgetTests(AccountSettingsViewTestBase):
    """POST /accounts/settings/ primary-statement budgets (speed/accounts-auth-posts).

    Before: a valid POST wrote the whole user row (triggering the accounts_ext
    identity sync: BEGIN + SELECT + UPDATE), re-read the profile via
    ``ensure_learner_profile`` and saved it whole (firing the leaderboard
    DISTINCT rescan even when the name did not change): 9 primary statements.
    After: session + user read on the standby, one limited user UPDATE only
    when the timezone changed, one limited profile UPDATE, and the rescan
    only when the certificate name changed.
    """

    def _valid_payload(self, **overrides):
        payload = {
            "preferred_timezone": "Europe/Berlin",
            "certificate_name": "Budget Student",
            "country": "Germany",
            "registration_role": "data_engineer",
            "company_name": "",
            "years_experience": "",
            "github_url": "",
            "linkedin_url": "",
            "personal_website_url": "",
            "x_url": "",
            "about_me": "",
        }
        payload.update(overrides)
        return payload

    def test_valid_post_skips_identity_sync_and_limits_writes(self):
        from django.db import connections
        from django.test.utils import CaptureQueriesContext

        self.client.force_login(self.user)
        url = reverse("account_settings")
        with CaptureQueriesContext(connections["default"]) as ctx:
            response = self.client.post(url, self._valid_payload())
        sql = "\n".join(q["sql"] for q in ctx.captured_queries)
        self.assertRedirects(response, url)
        # The partial user save never writes the identity row (the session's
        # joined read mentions the table, but there is no extra write).
        self.assertNotIn('UPDATE "accounts_ext_identitystate"', sql)
        self.assertNotIn('INSERT INTO "accounts_ext_identitystate"', sql)
        # No full-row user UPDATE.
        self.assertNotIn('"accounts_user" SET "password"', sql)
        # Profile UPDATE is limited, not a full-row save.
        self.assertIn("UPDATE", sql)

    def test_noop_post_writes_only_the_confirmation_stamp(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.models.learner_profile import ensure_learner_profile

        profile = ensure_learner_profile(self.user)
        profile.certificate_name = "Same Name"
        profile.country = "Germany"
        profile.registration_role = "data_engineer"
        profile.save()
        self.user.preferred_timezone = "Europe/Berlin"
        self.user.save(update_fields=["preferred_timezone"])
        self.client.force_login(self.user)
        url = reverse("account_settings")
        payload = self._valid_payload(
            preferred_timezone="Europe/Berlin",
            certificate_name="Same Name",
        )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.post(url, payload)
        sql = "\n".join(q["sql"] for q in ctx.captured_queries)
        self.assertRedirects(response, url)
        # Timezone unchanged: no user UPDATE at all.
        self.assertNotIn('UPDATE "accounts_user"', sql)
        # Name unchanged: no leaderboard rescan.
        self.assertNotIn("display_public_profile", sql)
        # At most the confirmation stamp moves (zero writes when already
        # confirmed, one when this POST confirms it).
        updates = [q["sql"] for q in ctx.captured_queries if "UPDATE" in q["sql"]]
        self.assertLessEqual(len(updates), 1)
        for update in updates:
            self.assertIn("profile_confirmed_at", update)

    def test_login_and_settings_read_standby_until_write(self):
        from django.conf import settings as dj_settings

        names = set(dj_settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)
        self.assertIn("login", names)
        self.assertIn("account_settings", names)

    def test_email_collision_check_uses_upper_index(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.auth import _has_unresolved_email_collision

        with CaptureQueriesContext(connection) as ctx:
            self.assertFalse(
                _has_unresolved_email_collision(
                    email="nobody-here@example.invalid", user_id=self.user.pk
                )
            )
        sql = "\n".join(q["sql"] for q in ctx.captured_queries)
        # UPPER equality rides the existing indexes; ILIKE would seq-scan 35k rows.
        self.assertNotIn("ILIKE", sql)
        self.assertNotIn("~~*", sql)


class NewsletterConfirmBudgetTests(AccountSettingsViewTestBase):
    """GET /accounts/newsletter/confirm/ writes once, then re-clicks read-only."""

    def test_second_click_is_read_only(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.services.newsletter_consent import (
            confirmation_token,
            record_signup_email_choice,
        )

        record_signup_email_choice(self.user, subscribe=True, source="test")
        self.user.refresh_from_db()
        token = confirmation_token(self.user)
        first = self.client.get(reverse("newsletter_confirm"), {"token": token})
        self.assertEqual(first.status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            second = self.client.get(reverse("newsletter_confirm"), {"token": token})
        writes = []
        for q in ctx.captured_queries:
            if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
                writes.append(q["sql"])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(writes, [])


class AccountSettingsGetBudgetTests(AccountSettingsViewTestBase):
    """GET /accounts/settings/ read budgets (speed/accounts-settings-get-speed).

    Before: a warm GET ran 12 statements for a member with 3 enrollments, 2
    registrations, a download and a linked provider (session, user,
    social accounts, downloads, the visible-families + page-overrides
    catalogue reads, the SocialApp read, registrations, enrollments, plus
    one family read per enrollment while the template rendered).  After:
    the enrollments join the cohort and its family, the registrations join
    only the campaign they render, the SocialApp rows and the catalogue
    metadata come from TTL windows, and both row lists materialize in the
    view so no lazy read runs inside the template render.
    """

    #: Session, user, combined course/download rows and social connections.
    SETTINGS_BUDGET = 4

    def _login(self):
        self.client.force_login(self.user)
        return reverse("account_settings")

    def test_warm_get_runs_four_statements_without_writes(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from core.db_router import _is_write_sql
        from test_support.cache_calls import count_cache_calls

        url = self._login()
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertLessEqual(len(sql), self.SETTINGS_BUDGET, sql)
        self.assertEqual([s for s in sql if _is_write_sql(s)], [], sql)
        # The timezone select's fragment cache: one cache GET on a warm GET.
        self.assertLessEqual(calls.total, 2, calls)

    def test_combined_settings_rows_keep_ownership_and_pending_management_token(self):
        from django.core import signing

        from accounts.models import ResourceDownload
        from accounts.views.account_settings import _settings_rows
        from courses.models import CourseRegistration, Enrollment, RegistrationCampaign
        from courses.registration_confirmation import MANAGEMENT_TOKEN_SALT

        other = get_user_model().objects.create_user(
            username="other-settings", email="other-settings@example.com"
        )
        campaign = RegistrationCampaign.objects.create(slug="pending", title="Pending")
        pending = CourseRegistration.objects.create(
            campaign=campaign, email=self.user.email, email_confirmed=False
        )
        CourseRegistration.objects.create(campaign=campaign, user=other, email=other.email)
        Enrollment.objects.create(student=other, course=self.course, display_name="Other member")
        ResourceDownload.objects.create(user=other, download_slug="private-worksheet")
        ResourceDownload.objects.create(user=self.user, download_slug="own-worksheet")

        enrollments, registrations, downloads = _settings_rows(self.user)
        self.assertEqual(len(enrollments), 1)
        self.assertNotEqual(enrollments[0]["display_name"], "Other member")
        self.assertEqual([row.download_slug for row in downloads], ["own-worksheet"])
        self.assertEqual([row.pk for row in registrations], [pending.pk])
        self.assertEqual(
            signing.loads(
                registrations[0].confirmation_management_token, salt=MANAGEMENT_TOKEN_SALT
            ),
            [pending.pk, pending.email_normalized],
        )

    def test_busy_member_pays_no_per_row_reads(self):
        from allauth.socialaccount.models import SocialAccount, SocialApp
        from django.contrib.sites.models import Site
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.models import ResourceDownload
        from courses.models import (
            Cohort,
            Course,
            CourseRegistration,
            Enrollment,
            RegistrationCampaign,
        )

        site = Site.objects.get_current()
        for provider in ("google", "github", "slack"):
            app, _ = SocialApp.objects.get_or_create(
                provider=provider,
                defaults={"name": provider.title(), "client_id": "c", "secret": "s"},
            )
            app.sites.add(site)
        cohorts = []
        for index in range(3):
            family = Course.objects.create(slug=f"budget-fam-{index}", title=f"Budget {index}")
            cohort = Cohort.objects.create(
                slug=f"budget-cohort-{index}",
                title=f"Budget Cohort {index}",
                description="d",
                course=family,
                identifier=f"2026-{index}",
            )
            cohorts.append(cohort)
            Enrollment.objects.create(
                student=self.user, course=cohort, display_name=f"Budget Student {index}"
            )
        for index in (0, 1):
            campaign = RegistrationCampaign.objects.create(
                slug=f"budget-camp-{index}",
                title=f"Budget Camp {index}",
                current_course=cohorts[index],
                is_active=True,
            )
            CourseRegistration.objects.create(
                campaign=campaign,
                course=cohorts[index],
                user=self.user,
                email=self.user.email,
                email_normalized=self.user.email.lower(),
                name="Budget",
                country="Germany",
                role=CourseRegistration.Role.DATA_ENGINEER,
                email_confirmed=bool(index == 0),
            )
        ResourceDownload.objects.create(user=self.user, download_slug="budget-sheet")
        SocialAccount.objects.create(
            user=self.user, provider="github", uid="4242", extra_data={"login": "budget"}
        )

        url = self._login()
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        enrollment_reads = [s for s in sql if 'FROM "courses_enrollment"' in s]
        registration_reads = [s for s in sql if 'FROM "courses_courseregistration"' in s]
        # The cohort and its family join the enrollment read; the campaign
        # joins the registration read.  No per-row family lookup, no second
        # catalogue or SocialApp read on a warm GET.
        self.assertEqual(len(enrollment_reads), 1, sql)
        self.assertEqual([s for s in sql if 'FROM "courses_course_family"' in s], [], sql)
        self.assertEqual(len(registration_reads), 1, sql)
        # Do not transfer whole cohort descriptions or registration details.
        self.assertNotIn('"description"', enrollment_reads[0])
        self.assertNotIn('"country"', registration_reads[0])
        self.assertContains(response, "Budget Camp 1")
        self.assertContains(response, "Budget Student 2")
        self.assertIn("courses_registrationcampaign", registration_reads[0])
        self.assertEqual(enrollment_reads, registration_reads)
        self.assertIn('FROM "accounts_resourcedownload"', registration_reads[0])
        registration_branch = next(
            branch
            for branch in registration_reads[0].split("UNION ALL")
            if 'FROM "courses_courseregistration"' in branch
        )
        self.assertNotIn('JOIN "courses_course"', registration_branch)
        self.assertEqual([s for s in sql if 'FROM "socialaccount_socialapp"' in s], [], sql)
        self.assertEqual([s for s in sql if 'FROM "content_resourcepagesettings"' in s], [], sql)
        self.assertLessEqual(len(sql), self.SETTINGS_BUDGET, sql)


class AccountSignupGetBudgetTests(AccountSettingsViewTestBase):
    """GET /accounts/signup/ stays free of database reads once warm."""

    def test_warm_signup_get_reads_nothing(self):
        from allauth.socialaccount.models import SocialApp
        from django.contrib.sites.models import Site
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from test_support.cache_calls import count_cache_calls

        site = Site.objects.get_current()
        for provider in ("google", "github"):
            app, _ = SocialApp.objects.get_or_create(
                provider=provider,
                defaults={"name": provider.title(), "client_id": "c", "secret": "s"},
            )
            app.sites.add(site)

        url = reverse("account_signup")
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertEqual(sql, [])
        # The provider list's own cache entry: one cache GET on a warm GET.
        self.assertLessEqual(calls.total, 2, calls)
