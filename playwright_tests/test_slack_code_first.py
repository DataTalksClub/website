"""The code-first Slack join in a real browser: a code for everyone (intake 656f687b).

The decided flow (owner, 2026-12-16), implemented beside these tests in
``slack_access``:

* ``/community/slack/join/code/`` opens the code form to everyone. A signed-out
  GET shows the form and approves nothing -- a carried ``?code=`` only prefills
  the field, and no seat, request or acknowledgement is recorded.
* An anonymous POST of a valid code is answered with sign in / create a free
  account, with the code's intent retained server-side -- never a refusal, and
  the raw code never travels in a redirect or comes back on a page.
* An existing verified account resumes the join by signing in: the approval and
  its invitation happen with the sign-in, with no second code entry.
* A new account signs up -- answering the shared community profile the signup
  road asks for -- and verifies the address: the invitation is issued by the
  verification itself, so it arrives even when the emailed link is opened in
  another browser. The invite rides the gated signup only: an account that
  abandons the code gate and signs up ordinarily is not invited by its
  verification, however much intent the ambient session still carries.
* A signed-in, verified account is approved on submit and invited at once;
  resubmitting the same code re-issues nothing (idempotent), and a code's seat
  is charged only when the Slack join is confirmed, never at the approval.
* An unknown code is refused in place and records nothing.

Real accounts in the local test database, the real views, and the capture
mailbox (the test outbox) with synthetic ``@example.invalid`` addresses only.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import pytest
from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from community_base.mail.models import EmailDelivery
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from playwright.sync_api import Locator, Page, expect

from course_management.package_mail import PURPOSE_SLACK_ACCESS
from courses.models.learner_profile import LearnerProfile, learner_profile_for
from playwright_tests.test_slack_join_methods import (
    BIO,
    CODE,
    INVITE_READY,
    LOGIN,
    REQUEST,
    _at,
    _code_form,
    _error_summary,
    _expect_refused,
    _open,
    _person,
    _sign_in,
    _submit_control,
    _tick_every_box,
)
from slack_access import join_codes
from slack_access.models import (
    Application,
    RulesAcknowledgement,
    SlackJoinCodeUse,
    SlackPendingCodeJoin,
)

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-code-first"

PASSWORD = "a-sufficiently-long-password-1"
ONE_LAST_STEP = re.compile(r"^one last step$", re.I)
CONFIRM_EMAIL = "Confirm my email"
SIGNIN_ENTRY = "Sign in"
CREATE_ENTRY = "Create account"
#: What a seat is between the approval and the confirmed Slack join: held, not spent.
RESERVED = SlackJoinCodeUse.State.RESERVED


def _shot(page: Page, name: str) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    # Width review pass: SLACK_CODE_FIRST_SHOT_WIDTH="390x844" resizes the
    # page before every shot so the same journeys can be reviewed at phone
    # and desktop widths without touching the journeys themselves.
    size = os.environ.get("SLACK_CODE_FIRST_SHOT_WIDTH", "")
    if "x" in size:
        width, _, height = size.partition("x")
        page.set_viewport_size({"width": int(width), "height": int(height)})
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


def _join_code(owner, code: str):
    """A join code an owner shares on a stream: usable now, for an hour on either side."""
    now = timezone.now()
    return join_codes.create_join_code(
        label="Synthetic live stream",
        code=code,
        starts_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=1),
        created_by=owner,
    )


def _visitor_code_form(page: Page) -> Locator:
    """The code form whoever opens the page sees (decided: the form is for everyone)."""
    return (
        page.locator("main form")
        .filter(has=page.locator('[name="code"]'))
        .filter(visible=True)
        .first
    )


def _accept_every_box(form: Locator) -> None:
    """Tick what the form asks -- the community rules, whoever the submitter is."""
    for box in form.get_by_role("checkbox").all():
        box.check()


def _offer_code_form(page: Page) -> Locator:
    """The code form on the page -- for everyone, signed in or not (decided flow)."""
    form = _visitor_code_form(page)
    assert form.count(), (
        "/community/slack/join/code/ must offer the code form to signed-out visitors too "
        "(decided flow: the form is for everyone, not a sign-in refusal)"
    )
    return form


def _entry_affordances(page: Page) -> tuple[Locator, Locator]:
    main = page.locator("main")
    return (
        main.locator('a[href*="/accounts/signup/"]').filter(visible=True).first,
        main.locator('a[href*="/accounts/login/"]').filter(visible=True).first,
    )


def _expect_account_gate(page: Page) -> None:
    """A visitor who submitted a valid code is offered sign in or a free account.

    The gate may be the page's own answer (the two affordances on the code page)
    or a redirect to the account entrances themselves.
    """

    path = urlsplit(page.url).path
    if path in {"/accounts/signup/", "/accounts/login/"}:
        return
    signup, signin = _entry_affordances(page)
    missing = [
        what
        for what, affordance in (("create a free account", signup), ("sign in", signin))
        if not affordance.count()
    ]
    assert not missing, (
        f"a signed-out visitor who submits a valid code must be offered sign in or a free "
        f"account, with the code's intent retained; the answer at {path} offers no "
        f"{(' and '.join(missing))} (decided flow: not a refusal, and no seat taken)"
    )


def _watch_redirects(page: Page) -> list[str]:
    """Record the Location of every redirect the page follows while watched."""
    watched: list[str] = []

    def record(response) -> None:
        if 300 <= response.status < 400:
            watched.append(response.headers.get("location", ""))

    page.on("response", record)
    return watched


def _assert_code_never_travels(page: Page, watched: list[str], typed: str) -> None:
    """The raw code is in no redirect and comes back on no page (decided: digest only)."""

    normalized = join_codes.normalize_join_code(typed)
    for url in [*watched, page.url]:
        decoded = unquote(url).casefold()
        assert typed.casefold() not in decoded and normalized.casefold() not in decoded, (
            f"a redirect carried the raw code ({decoded!r}); the intent travels server-side"
        )
    shown = page.locator("body").inner_text()
    for variant in (typed, normalized):
        assert variant.casefold() not in shown.casefold(), (
            "the page echoed the raw code back; the code is typed, never returned"
        )


def _assert_nothing_recorded(user=None) -> None:
    """No request, no seat, no acknowledgement, no invite: the code did nothing yet."""
    applications = (
        Application.objects.filter(user=user) if user is not None else Application.objects.all()
    )
    assert not applications.exists(), "a Slack request was recorded without an approval"
    assert not SlackJoinCodeUse.objects.exists(), "a seat was taken before any approval"
    acknowledgements = (
        RulesAcknowledgement.objects.filter(user=user)
        if user is not None
        else RulesAcknowledgement.objects.all()
    )
    assert not acknowledgements.exists(), "the rules were recorded without a successful submit"
    assert not EmailDelivery.objects.filter(purpose=PURPOSE_SLACK_ACCESS).exists(), (
        "an invitation email was sent without an approval"
    )


def _approved_code_application(user, code_row) -> Application:
    """The account's single request, approved through ``code_row``, invitation live."""
    applications = list(Application.objects.filter(user=user))
    assert len(applications) == 1, f"account {user.pk} has {len(applications)} Slack requests"
    (application,) = applications
    assert application.state == Application.State.APPROVED, application.get_state_display()
    assert application.approval_source == Application.JOIN_CODE, application.approval_source
    assert application.join_code_id == code_row.pk, (
        "the request was not approved through the code the visitor typed"
    )
    assert application.redirect_digest and application.redirect_issued_at is not None, (
        "the approval issued no invitation"
    )
    return application


def _assert_one_invite_email(user) -> EmailDelivery:
    deliveries = list(
        EmailDelivery.objects.filter(purpose=PURPOSE_SLACK_ACCESS, recipient_email=user.email)
    )
    assert len(deliveries) == 1, (
        f"expected exactly one Slack invitation email, the outbox holds {len(deliveries)}"
    )
    return deliveries[0]


def _seat_of(application: Application) -> SlackJoinCodeUse:
    return SlackJoinCodeUse.objects.get(application=application)


def _assert_shared_profile_persisted(user, saved: dict[str, str]) -> None:
    """The signup wrote what was typed to the account's one shared profile row.

    Not a signup-private copy: the row is the one ``LearnerProfile`` the
    shared editor owns, holding the typed values already -- before any
    verification, so the profile never rides the invite.
    """
    rows = LearnerProfile.objects.filter(user=user)
    assert rows.count() == 1, (
        f"the code-first signup must write the one shared LearnerProfile row; "
        f"the account holds {rows.count()}"
    )
    profile = learner_profile_for(user)
    assert profile is not None, "learner_profile_for(user) found no shared profile row"
    for field, typed in saved.items():
        held = str(getattr(profile, field) or "").strip()
        assert held == str(typed).strip(), (
            f"profile field {field!r}: the shared row holds {held!r}, "
            f"not what the signup typed ({typed!r})"
        )
    assert profile.profile_confirmed_at is not None, (
        "the shared profile row was written but never marked confirmed"
    )


#: The gated signup's canned community-profile answers: like the shared
#: profile helper's, but with an X handle within the real 15-character limit.
#: The shared helper's ``https://x.com/synthetic_person`` (16 characters) is
#: refused by the site's X validator, first reached on this signup road.
CODE_SIGNUP_PROFILE_ANSWERS = (
    ("certificate_name", "Synthetic Person"),
    ("about_me", BIO),
    ("linkedin_url", "https://www.linkedin.com/in/synthetic-person/"),
    ("x_url", "https://x.com/synthetic_p"),
    ("personal_website_url", "https://synthetic.example/"),
)


def _fill_code_signup_profile(form: Locator) -> dict[str, str]:
    """Type the gated signup's profile fields; return ``{field: typed}``.

    Only the fields the gated form actually shows are typed and returned, so
    the caller can require that the road actually asked for the profile.
    """
    saved: dict[str, str] = {}
    for name, value in CODE_SIGNUP_PROFILE_ANSWERS:
        field = form.locator(f'[name="{name}"]')
        if field.count():
            field.fill(value)
            saved[name] = value
    return saved


def _create_account(page: Page, email: str) -> dict[str, str]:
    """From the account gate, take the sign-up road to the verification screen.

    The signup road may ask for the shared community profile on the form
    itself; whatever empty fields it shows, this answers them too.
    """
    signup, _signin = _entry_affordances(page)
    if urlsplit(page.url).path != "/accounts/signup/":
        assert signup.count(), "the gate offers no way to create a free account"
        signup.click()
        page.wait_for_load_state()
    _at(page, "/accounts/signup/")
    form = page.locator("form.entrance-form")
    expect(form).to_be_visible()
    form.locator('[name="email"]').fill(email)
    form.locator('[name="password1"]').fill(PASSWORD)
    form.locator('[name="password2"]').fill(PASSWORD)
    # Answer everything else the signup road asks -- the gated community
    # profile fields, wherever the signup form carries them.
    saved = _fill_code_signup_profile(form)
    if saved:
        # The gated signup's own screen, profile fields and all, for the
        # width review pass (it is the road's one new piece of UI).
        _shot(page, "code-gated-signup-form")
    form.get_by_role("button", name=CREATE_ENTRY, exact=True).click()
    page.wait_for_load_state()
    expect(page.get_by_role("heading", name=ONE_LAST_STEP)).to_be_visible()
    return saved


def _sign_in_through_form(page: Page, email: str) -> None:
    """From the account gate, take the sign-in road with an existing account."""
    if urlsplit(page.url).path != "/accounts/login/":
        _signin, signin = _entry_affordances(page)
        assert signin.count(), "the gate offers no way to sign in"
        signin.click()
        page.wait_for_load_state()
    _at(page, LOGIN)
    form = page.locator("form.auth-form")
    expect(form).to_be_visible()
    form.locator('[name="login"]').fill(email)
    form.locator('[name="password"]').fill(PASSWORD)
    form.get_by_role("button", name=SIGNIN_ENTRY, exact=True).click()
    page.wait_for_load_state()


def _verify_the_address(page: Page, live_server, user) -> None:
    """The emailed link is opened in a browser of its own and confirmed there."""
    address = EmailAddress.objects.get(user=user)
    key = EmailConfirmationHMAC(address).key
    page.context.clear_cookies()
    _open(page, live_server, f"/accounts/confirm-email/{key}/")
    page.get_by_role("button", name=CONFIRM_EMAIL, exact=True).click()
    page.wait_for_load_state()
    address.refresh_from_db()
    assert address.verified, "the emailed confirmation link did not verify the address"


# --- the form is for everyone -------------------------------------------------------------


def test_signed_out_page_offers_the_code_form_and_a_get_approves_nothing(
    page: Page, live_server
) -> None:
    owner = _person("scf-owner-get", is_staff=True)
    _join_code(owner, "DTCLIVE26")
    typed = "dtc live 26"
    _sign_in(page, live_server)
    _open(page, live_server, CODE)
    form = _offer_code_form(page)
    field = form.locator('[name="code"]')
    expect(field).to_be_visible()
    expect(_submit_control(form)).to_be_visible()
    assert form.get_attribute("method") == "post"
    _shot(page, "signed-out-code-form")

    # A code the link carried fills the field, and nothing else happens:
    # no approval on a bare GET, no seat, nothing sent.
    _open(page, live_server, f"{CODE}?code={quote(typed)}")
    expect(_visitor_code_form(page).locator('[name="code"]')).to_have_value("DTCLIVE26")
    _assert_nothing_recorded()
    _shot(page, "signed-out-code-form-prefilled")


# --- the signed-out submit is an account gate ---------------------------------------------


def test_signed_out_code_post_leads_to_sign_in_or_account_creation(page: Page, live_server) -> None:
    owner = _person("scf-owner-gate", is_staff=True)
    _join_code(owner, "DTCLIVE27")
    typed = "dtc live 27"
    _sign_in(page, live_server)
    _open(page, live_server, CODE)
    form = _offer_code_form(page)
    _accept_every_box(form)
    form.locator('[name="code"]').fill(typed)
    watched = _watch_redirects(page)
    _submit_control(form).click()
    page.wait_for_load_state()

    _expect_account_gate(page)
    _assert_code_never_travels(page, watched, typed)
    _assert_nothing_recorded()
    _shot(page, "code-account-gate")


# --- an existing account resumes by signing in --------------------------------------------


def test_existing_verified_sign_in_resumes_the_code_join_without_re_entry(
    page: Page, live_server
) -> None:
    owner = _person("scf-owner-login", is_staff=True)
    code_row = _join_code(owner, "DTCLIVE28")
    returning = _person("scf-returning", password=PASSWORD)
    _sign_in(page, live_server)
    _open(page, live_server, CODE)
    form = _offer_code_form(page)
    _accept_every_box(form)
    form.locator('[name="code"]').fill("dtc live 28")
    _submit_control(form).click()
    page.wait_for_load_state()
    _expect_account_gate(page)

    # Signing in resumes the join: approved and invited, with no second entry.
    _sign_in_through_form(page, returning.email)
    application = _approved_code_application(returning, code_row)
    assert RulesAcknowledgement.objects.filter(user=returning).exists(), (
        "the rules accepted with the code were not recorded with the approval"
    )
    assert _seat_of(application).state == RESERVED, (
        "the seat is charged only when the Slack join is confirmed"
    )
    _assert_one_invite_email(returning)
    _shot(page, "resumed-after-sign-in")


# --- a new account is invited by its verification -----------------------------------------


def test_new_account_signs_up_completes_the_profile_and_verifies_email_for_the_invite(
    page: Page, live_server
) -> None:
    owner = _person("scf-owner-signup", is_staff=True)
    code_row = _join_code(owner, "DTCLIVE29")
    email = "scf-newcomer@example.invalid"
    _sign_in(page, live_server)
    _open(page, live_server, CODE)
    form = _offer_code_form(page)
    _accept_every_box(form)
    form.locator('[name="code"]').fill("dtc live 29")
    _submit_control(form).click()
    page.wait_for_load_state()
    _expect_account_gate(page)

    # The free account, then its one verification email in the outbox.
    saved = _create_account(page, email)
    user = get_user_model().objects.get(email=email)
    address = EmailAddress.objects.get(user=user)
    assert not address.verified
    assert EmailDelivery.objects.filter(
        purpose="account-verify-email", recipient_email=email
    ).exists(), "the signup's verification email never reached the outbox"
    assert not Application.objects.filter(user=user).exists(), (
        "an unverified account holds no Slack request"
    )
    assert not EmailDelivery.objects.filter(
        purpose=PURPOSE_SLACK_ACCESS, recipient_email=email
    ).exists(), "an unverified account was invited"

    # The signup road asked for the community profile and received it: the
    # browser typed the required name and short bio into the gated form, and
    # the one shared profile row already holds them -- before any verification.
    assert saved.get("certificate_name") and saved.get("about_me"), (
        "the code-first signup must actually ask and receive the community "
        "profile on its form (the required name and short bio); the browser "
        f"typed only {sorted(saved)}"
    )
    _assert_shared_profile_persisted(user, saved)

    # The emailed link is opened in a browser of its own; the verification
    # itself issues the invitation -- no browser session can be required.
    _verify_the_address(page, live_server, user)
    application = _approved_code_application(user, code_row)
    assert RulesAcknowledgement.objects.filter(user=user).exists(), (
        "the rules accepted with the code were not recorded with the approval"
    )
    assert _seat_of(application).state == RESERVED
    _assert_one_invite_email(user)
    _shot(page, "invite-after-verification-in-another-browser")

    # Back with the account: the request page shows the invitation. The code
    # is never asked for again.
    page.context.clear_cookies()
    _sign_in(page, live_server)
    page.goto(live_server.url + LOGIN)
    sign_in = page.locator("form.auth-form")
    expect(sign_in).to_be_visible()
    sign_in.locator('[name="login"]').fill(email)
    sign_in.locator('[name="password"]').fill(PASSWORD)
    sign_in.get_by_role("button", name=SIGNIN_ENTRY, exact=True).click()
    page.wait_for_load_state()
    _open(page, live_server, REQUEST)
    expect(page.get_by_role("heading", name=INVITE_READY)).to_be_visible()
    expect(_visitor_code_form(page)).to_have_count(0)
    _shot(page, "request-page-invite-ready")


# --- abandoning the code gate invites nothing ----------------------------------------------


def test_abandoning_the_code_gate_for_an_ordinary_signup_invites_nothing_on_verification(
    page: Page, live_server
) -> None:
    """A valid code entered, then the gate abandoned for an ordinary signup.

    The decided flow invites by the gated signup: the account answers the
    community profile on the signup road back to the join-code page. A person
    who enters a code and then signs up ordinarily -- no ``next`` naming the
    join-code page, no profile asked -- must not be invited when the address
    verifies, however much intent the ambient session still carries
    (``persist_signup_intent`` may not trust it blindly).
    """
    owner = _person("scf-owner-abandon", is_staff=True)
    code_row = _join_code(owner, "DTCLIVE31")
    email = "scf-abandon@example.invalid"
    _sign_in(page, live_server)
    _open(page, live_server, CODE)
    form = _offer_code_form(page)
    _accept_every_box(form)
    form.locator('[name="code"]').fill("dtc live 31")
    _submit_control(form).click()
    page.wait_for_load_state()
    _expect_account_gate(page)

    # The gate is abandoned: the browser goes to the bare signup page, no
    # ``next`` anywhere, the code road's gate closed behind it.
    _open(page, live_server, "/accounts/signup/")
    form = page.locator("form.entrance-form")
    expect(form).to_be_visible()
    assert (
        not form.locator('[name="certificate_name"]').count()
        and not form.locator('[name="about_me"]').count()
    ), "an ordinary signup (the code gate abandoned) must not ask the community profile"
    form.locator('[name="email"]').fill(email)
    form.locator('[name="password1"]').fill(PASSWORD)
    form.locator('[name="password2"]').fill(PASSWORD)
    _shot(page, "abandon-ordinary-signup-form")
    form.get_by_role("button", name=CREATE_ENTRY, exact=True).click()
    page.wait_for_load_state()
    expect(page.get_by_role("heading", name=ONE_LAST_STEP)).to_be_visible()

    user = get_user_model().objects.get(email=email)
    assert not LearnerProfile.objects.filter(user=user).exists(), (
        "an ordinary signup wrote a community profile"
    )
    assert not Application.objects.filter(user=user).exists(), (
        "an ordinary signup holds a Slack request before any verification"
    )

    # The address is verified in a browser of its own: the regression. The
    # verification must invite nobody -- no approval, no invitation email,
    # no pending join left behind to invite later.
    _verify_the_address(page, live_server, user)
    address = EmailAddress.objects.get(user=user)
    assert address.verified
    assert not Application.objects.filter(user=user).exists(), (
        "verification invited an account that abandoned the code gate and "
        "signed up ordinarily: persist_signup_intent trusted the ambient "
        "session instead of the code road's own gate"
    )
    assert not Application.objects.filter(join_code_id=code_row.pk).exists(), (
        "the abandoned code approved an account through its verification"
    )
    deliveries = EmailDelivery.objects.filter(purpose=PURPOSE_SLACK_ACCESS, recipient_email=email)
    assert not deliveries.exists(), "verification emailed a Slack invitation for an ordinary signup"
    assert not SlackPendingCodeJoin.objects.filter(user=user).exists(), (
        "the ordinary signup left a pending code join behind"
    )


# --- the signed-in direct path and its replays ---------------------------------------------


def test_verified_direct_submit_invites_immediately_and_replays_idempotently(
    page: Page, live_server
) -> None:
    owner = _person("scf-owner-direct", is_staff=True)
    code_row = _join_code(owner, "DTCLIVE30")
    applicant = _person("scf-direct")
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CODE)
    form = _code_form(page)
    expect(form.locator('[name="code"]')).to_be_visible()

    # A code the link carried fills the field and nothing else happens.
    _open(page, live_server, f"{CODE}?code={quote('dtc-live-30')}")
    expect(_code_form(page).locator('[name="code"]')).to_have_value("DTCLIVE30")
    assert not Application.objects.filter(user=applicant).exists()

    _open(page, live_server, CODE)
    form = _code_form(page)
    # The three community rules are the page's own gate, accepted here.
    _tick_every_box(form)
    form.locator('[name="code"]').fill("dtc live 30")
    _submit_control(form).click()
    page.wait_for_load_state()
    _at(page, REQUEST)
    expect(page.get_by_role("heading", name=INVITE_READY)).to_be_visible()
    application = _approved_code_application(applicant, code_row)
    assert RulesAcknowledgement.objects.filter(user=applicant).exists()
    assert _seat_of(application).state == RESERVED, (
        "the seat is charged only when the Slack join is confirmed"
    )
    _assert_one_invite_email(applicant)
    body = page.locator("body").inner_text().casefold()
    assert "dtc live 30" not in body and "dtclive30" not in body, (
        "the page echoed the raw code back"
    )
    _shot(page, "direct-invite-ready")

    # The same code, entered again: the standing invitation is reused, no new
    # approval email, and the rules are not asked again.
    digest = application.redirect_digest
    _open(page, live_server, CODE)
    form = _code_form(page)
    expect(form.get_by_role("checkbox")).to_have_count(0)
    form.locator('[name="code"]').fill("DTCLIVE30")
    _submit_control(form).click()
    page.wait_for_load_state()
    _at(page, REQUEST)
    application.refresh_from_db()
    assert application.redirect_digest == digest, "a replay replaced the live invitation"
    assert _assert_one_invite_email(applicant).recipient_email == applicant.email


# --- refusals record nothing ----------------------------------------------------------------


def test_invalid_code_is_refused_and_records_nothing(page: Page, live_server) -> None:
    _person("scf-owner-invalid", is_staff=True)
    applicant = _person("scf-invalid")
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CODE)
    form = _code_form(page)
    code = form.locator('[name="code"]')

    # An empty field is the form's own error.
    code.fill("")
    _submit_control(form).click()
    page.wait_for_load_state()
    expect(_error_summary(page)).to_be_visible()
    _assert_nothing_recorded(applicant)

    # A code nobody issued is refused in place: the error summary names the
    # code, never its value, and the refused submit records nothing -- not
    # even the rules it took with it.
    code.fill("NO-SUCH-CODE")
    _tick_every_box(form)
    _expect_refused(page, live_server, CODE, {403}, lambda: _submit_control(form).click())
    expect(_error_summary(page)).to_be_visible()
    expect(_error_summary(page)).to_contain_text(re.compile("code", re.I))
    expect(_error_summary(page)).not_to_contain_text("NO-SUCH-CODE")
    _assert_nothing_recorded(applicant)
