"""The Slack join methods under ``/community/slack/join/`` in a real browser (#670).

``/community/slack/join/`` is a simple method chooser; each method has its own
page. ``join/vouch/`` asks the community rules and the consent to show the
community profile on the vouch page, then hands out the ready-to-copy vouch
link. An applicant whose community profile has no bio first sees "One more
step" with one action, "Complete community profile", which opens the profile
every member edits and comes back to the link; a complete profile skips it.
``join/linkedin/`` holds the LinkedIn proof alone and ``join/code/`` a course
or stream code, neither with a profile step; the code page asks the three
community rules when the account has none recorded. One request per account
serves
every method, so changing method is a navigation, never a second request, and
the links shared before the change keep working.

The pages were built concurrently with these tests, so they locate by route,
role and field name and lean on copy only where it is the owner's wording.
Synthetic ``@example.invalid`` accounts only (a vouch sends mail, and the
capture mailbox refuses every other domain). Design evidence for the reviewed
widths and both themes goes to ``.tmp/screenshots/slack-join-methods``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Locator, Page, Route, expect

from courses.models.learner_profile import LearnerProfile
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access import join_codes, services, shared_links
from slack_access.models import (
    Application,
    Decision,
    LinkedInEvidence,
    Membership,
    RulesAcknowledgement,
)

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-join-methods"
#: The reviewed widths (``_docs/design/design-system.md``): phone, desktop, wide.
WIDTHS = (390, 1440, 1920)
VIEWPORT = {"width": 1280, "height": 900}

CHOICE = "/community/slack/join/"
VOUCH = "/community/slack/join/vouch/"
LINKEDIN = "/community/slack/join/linkedin/"
CODE = "/community/slack/join/code/"
METHODS = {"vouch": VOUCH, "linkedin": LINKEDIN, "code": CODE}
LOGIN = "/accounts/login/"
REQUEST = "/community/slack/"

#: The owner's wording for the profile step and each page's one action.
ONE_MORE_STEP = re.compile(r"^one more step$", re.I)
COMPLETE_PROFILE = re.compile(r"complete\s+(?:\w+\s+)?community profile", re.I)
GET_VOUCH_LINK = re.compile(r"get my vouch link", re.I)
GET_CODE = re.compile(r"get my verification code", re.I)
VOUCH_LINK = re.compile(r"^your vouch link$", re.I)
SHARE_AGAIN = re.compile(r"share my updated profile", re.I)
AWAITING_REVIEW = re.compile(r"awaiting review", re.I)
INVITE_READY = re.compile(r"invitation is ready", re.I)
COPY = re.compile(r"\bcopy\b", re.I)
NOT_THE_VOUCH_LINK = re.compile(r"\bsample\b|\bpost\b|\bmanual\b", re.I)
CREATE_ACCOUNT = re.compile(r"create (a free )?account", re.I)

BIO = "I build synthetic data pipelines and help other learners debug their projects."
APPLICANT_NAME = "Synthetic Person"
POST = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"

_SUBMIT = 'button[type="submit"], input[type="submit"], button:not([type])'
_SAVE = re.compile(r"save|continue|complete|finish|next|update|submit|confirm", re.I)
_NOT_SAVE = re.compile(r"delete|remove|sign out|log ?out|cancel|discard|disconnect|resend|revoke")


# --- accounts -----------------------------------------------------------------------------


def _person(name: str, **account):
    """A verified account; with ``name`` alone it has no names and no community profile."""
    user = get_user_model().objects.create_user(
        username=name, email=f"{name}@example.invalid", **account
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def _complete_person(name: str):
    """An account whose community profile answers every form the site has for it."""
    user = _person(name, first_name="Synthetic", last_name="Person")
    LearnerProfile.objects.create(
        user=user,
        certificate_name=APPLICANT_NAME,
        country="Germany",
        registration_role="data_engineer",
        company_name="Synthetic Corp",
        years_experience="3_6",
        github_url="https://github.com/synthetic-person",
        linkedin_url="https://www.linkedin.com/in/synthetic-person/",
        personal_website_url="https://synthetic.example/",
        x_url="https://x.com/synthetic_person",
        about_me=BIO,
        profile_confirmed_at=timezone.now(),
    )
    return user


def _member(name: str):
    """A current Slack member with a verified address: the account a voucher signs in with."""
    user = _person(name)
    membership = Membership.objects.create(user=user, slack_user_id=f"U{name[-24:]}".upper())
    return user, membership


def _join_code(owner, code: str = "DTCLIVE26"):
    """A join code an owner shares on a stream: usable now, for an hour on either side."""
    now = timezone.now()
    return join_codes.create_join_code(
        label="Synthetic live stream",
        code=code,
        starts_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=1),
        created_by=owner,
    )


def _sign_in(page: Page, live_server, user=None) -> None:
    """A fresh browser: analytics stay off, so the consent banner never covers a page."""
    page.context.clear_cookies()
    cookies = [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    if user is not None:
        client = Client()
        client.force_login(user)
        session = django_settings.SESSION_COOKIE_NAME
        cookies.append(
            {"name": session, "value": client.cookies[session].value, "url": live_server.url}
        )
    page.context.add_cookies(cookies)


# --- navigation and shared locators -------------------------------------------------------


def _open(page: Page, live_server, path: str):
    """Open ``path``; anything but a page answering ``200`` fails naming the reason."""
    response = page.goto(live_server.url + path)
    status = "nothing" if response is None else f"HTTP {response.status}"
    assert response is not None and response.status == 200, (
        f"GET {path} answered {status}: the Slack join-method pages are not built on this tree"
    )
    return response


def _at(page: Page, path: str) -> None:
    expect(page).to_have_url(re.compile(re.escape(path) + r"(?:[?#].*)?$"))


def _query(page: Page) -> dict[str, list[str]]:
    return parse_qs(urlsplit(page.url).query)


def _method_link(page: Page, method: str) -> Locator:
    return page.locator("main").locator(f'a[href*="{METHODS[method]}"]').filter(visible=True).first


def _expect_chooser(page: Page) -> None:
    for method, path in METHODS.items():
        link = _method_link(page, method)
        expect(link, f"the chooser does not offer {method}").to_be_visible()
        assert (link.get_attribute("href") or "").startswith(path), method


def _choose(page: Page, method: str) -> None:
    """Pick a method from the chooser and land on its own page."""
    _method_link(page, method).click()
    page.wait_for_load_state()
    _at(page, METHODS[method])


def _form_of(page: Page, action: re.Pattern) -> Locator:
    """The form whose submit button is named by ``action``."""
    return (
        page.locator("form")
        .filter(has=page.get_by_role("button", name=action))
        .filter(visible=True)
        .first
    )


def _submit_control(scope: Locator) -> Locator:
    return scope.locator(_SUBMIT).filter(visible=True).first


def _error_summary(page: Page) -> Locator:
    return page.locator(".a11y-error-summary").filter(visible=True).first


def _tick_every_box(form: Locator) -> None:
    for box in form.get_by_role("checkbox").all():
        box.check()


def _press(page: Page, form: Locator, action: re.Pattern) -> None:
    """Send ``form`` with its button named by ``action``, and wait for the answer."""
    form.get_by_role("button", name=action).click()
    page.wait_for_load_state()


def _one_more_step(page: Page) -> Locator:
    return page.locator("main").get_by_role("heading", name=ONE_MORE_STEP)


def _complete_profile_control(page: Page) -> Locator:
    """Whatever "Complete community profile" is: a link, a button or a disclosure."""
    return (
        page.get_by_role("link", name=COMPLETE_PROFILE)
        .or_(page.get_by_role("button", name=COMPLETE_PROFILE))
        .or_(page.locator("main summary").filter(has_text=COMPLETE_PROFILE))
        .filter(visible=True)
        .first
    )


def _no_sideways_scroll(page: Page) -> None:
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"the page scrolls sideways by {overflow}px"


# --- the request -------------------------------------------------------------------------


def _the_one_application(user, identity=None, *, state=Application.State.PENDING):
    """The account's single request, opened once, carrying one LinkedIn proof."""
    applications = list(Application.objects.filter(user=user))
    assert len(applications) == 1, (
        f"account {user.pk} has {len(applications)} Slack requests; changing method must "
        "reuse the one"
    )
    (application,) = applications
    if identity is not None:
        assert (application.pk, application.vouch_key) == identity, (
            "changing method replaced the request or its vouch link"
        )
    assert application.state == state, application.get_state_display()
    assert Decision.objects.filter(application=application, action="apply").count() == 1
    assert LinkedInEvidence.objects.filter(application=application).count() == 1
    return application


# --- the vouch link -----------------------------------------------------------------------


_CLIPBOARD_LINK = (
    "() => navigator.clipboard.readText().then((text) => "
    "/^https?:\\/\\/\\S+$/.test(text.trim()) ? text.trim() : false)"
)

#: Every same-origin ``/community/slack/…`` address the page shows that is not one of
#: the applicant's own pages: what is left is a link meant for other people.
_LINKS_FOR_OTHERS = """
() => {
  const own = /^\\/community\\/slack\\/(?:$|join\\/|appeal\\/?$|invite\\/?$|redeem\\/)/;
  const shown = [];
  const take = (value) => String(value || "").trim();
  for (const node of document.querySelectorAll("main [data-copy-value]")) {
    shown.push(take(node.value ?? node.textContent));
  }
  for (const node of document.querySelectorAll('main a[href*="/community/slack/"]')) {
    shown.push(take(node.href));
  }
  const text = (document.querySelector("main") || document.body).innerText;
  for (const match of text.matchAll(/https?:\\/\\/[^\\s<>"'`]+/g)) shown.push(take(match[0]));
  return [...new Set(shown.filter(Boolean))].filter((value) => {
    try {
      const url = new URL(value, location.href);
      return url.origin === location.origin && !own.test(url.pathname);
    } catch { return false; }
  });
}
"""


def _links_for_others(page: Page) -> list[str]:
    return page.evaluate(_LINKS_FOR_OTHERS)


def _copy_vouch_link_button(page: Page) -> Locator | None:
    for button in page.get_by_role("button", name=COPY).filter(visible=True).all():
        if NOT_THE_VOUCH_LINK.search(button.inner_text()):
            continue
        # The script adds the button whatever the page holds; it copies only a filled source.
        filled = button.evaluate(
            "button => { const source = button.closest('[data-vouch-copy]')"
            "?.querySelector('[data-copy-value]');"
            "return source ? (source.value || '').trim() : ''; }"
        )
        if filled:
            return button
    return None


def _offered_vouch_link(page: Page) -> str:
    """The vouch link the page hands out: what Copy puts on the clipboard, else its text."""
    button = _copy_vouch_link_button(page)
    if button is None:
        shown = _links_for_others(page)
        assert shown, "the vouch page offers neither a copy button nor a vouch link"
        return shown[0]
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    # Empty the clipboard first, so a link copied earlier in this browser cannot answer.
    page.evaluate("() => navigator.clipboard.writeText('')")
    button.click()
    return page.wait_for_function(_CLIPBOARD_LINK).json_value()


def _vouch_form(page: Page) -> Locator:
    """The form a Slack member confirms on the shareable vouch page."""
    return (
        page.locator("form")
        .filter(has=page.locator('[name="acknowledge"]'))
        .filter(visible=True)
        .first
    )


def _assert_link_opens_a_vouch_request(page: Page, live_server, link: str, member) -> None:
    """Open ``link`` as a Slack member: it must offer this applicant's vouch form."""
    _sign_in(page, live_server, member)
    target = urlsplit(link)
    assert target.path.startswith("/"), f"the page offered {link!r}, which is not a link"
    query = f"?{target.query}" if target.query else ""
    response = page.goto(f"{live_server.url}{target.path}{query}")
    status = "nothing" if response is None else f"HTTP {response.status}"
    assert response is not None and response.status == 200, (
        f"the offered link {target.path} answered {status} for a Slack member"
    )
    form = _vouch_form(page)
    expect(form.locator('[name="acknowledge"]')).to_be_visible()
    expect(_submit_control(form)).to_be_visible()


def _vouch(page: Page) -> None:
    form = _vouch_form(page)
    form.locator('[name="acknowledge"]').check()
    _submit_control(form).click()
    page.wait_for_load_state()


def _get_vouch_link(page: Page) -> None:
    """Send the vouch page's one form, ticked, and land on the page's ready link."""
    form = _form_of(page, GET_VOUCH_LINK)
    expect(form).to_be_visible()
    _tick_every_box(form)
    _press(page, form, GET_VOUCH_LINK)
    _at(page, VOUCH)


def _assert_vouch_link_ready(page: Page, live_server, applicant) -> str:
    """The page hands out the one link a member vouches through: the request's own."""
    application = _the_one_application(applicant)
    assert application.vouch_profile_consented_at is not None, "the consent was not recorded"
    # The first-ever consent snapshotted the profile it consented to: this is
    # what a member opening the link must read.
    approved = shared_links.approved_values(application)
    assert approved.get("about_me"), (
        "the consent recorded no community profile snapshot for members to read"
    )
    expected = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])
    expect(page.get_by_role("heading", name=VOUCH_LINK)).to_be_visible()
    expect(page.get_by_label("Your vouch link")).to_have_value(expected)
    assert _offered_vouch_link(page) == expected, "Copy did not put the vouch link on the clipboard"
    return expected


# --- the community profile form -----------------------------------------------------------

#: Forms are found by the fields the site's profile forms carry, not by their address.
_PROFILE_FORMS = (
    'form:has([name*="about_me"])',
    'form:has([name*="certificate_name"])',
    'form:has([name*="country"])',
    'form:has([name*="display_name"])',
)
_CONTROL = """
(control) => ({
  tag: control.tagName.toLowerCase(),
  type: control.type || "text",
  name: control.name || "",
  id: control.id || "",
  role: control.getAttribute("role") || "",
  expanded: control.hasAttribute("aria-expanded"),
  value: control.value || "",
  required: control.required === true || control.getAttribute("aria-required") === "true",
  checked: control.checked === true,
})
"""
#: What an empty profile field is answered with, by field name: a synthetic person.
_ANSWERS = (
    (r"display_name|certificate_name|full_name|first_name", "Synthetic Person"),
    (r"last_name|family_name", "Person"),
    (r"country", "Germany"),
    (r"registration_role|role", "data_engineer"),
    (r"years_experience|experience", "3_6"),
    (r"company|employer", "Synthetic Corp"),
    (r"linkedin", "https://www.linkedin.com/in/synthetic-person/"),
    (r"github", "https://github.com/synthetic-person"),
    (r"x_url|x_profile|twitter", "https://x.com/synthetic_person"),
    (r"website|homepage|personal_|blog", "https://synthetic.example/"),
    (r"about_me|bio|headline|summary", BIO),
)
#: The account's own facts and mail choices: never typed by these tests.
_NEVER_TYPED = re.compile(r"email|password|csrf|token|newsletter|timezone|username|login", re.I)
#: ``LearnerProfile`` fields the profile forms write; the others are not checked.
_PROFILE_FIELDS = (
    "about_me",
    "certificate_name",
    "country",
    "registration_role",
    "company_name",
    "linkedin_url",
    "github_url",
    "x_url",
    "personal_website_url",
)


def _profile_form(page: Page) -> Locator:
    for selector in _PROFILE_FORMS:
        form = page.locator(selector).filter(visible=True).first
        if form.count():
            return form
    form = page.locator("main form").filter(visible=True).first
    expect(form).to_be_visible()
    return form


def _answer(page: Page, control: Locator, facts: dict, wanted: str) -> str:
    """Type or pick ``wanted``; returns what the control now holds."""
    key = f"{facts['name']} {facts['id']}"
    if (
        "country" in key.lower()
        and facts["tag"] == "input"
        and (facts["role"] == "combobox" or facts["expanded"])
    ):
        control.fill(wanted)
        option = page.locator(".country-combobox-option").filter(has_text=wanted).first
        if option.count() and option.is_visible():
            option.click()
        else:
            control.press("Enter")  # The widget commits its active option on Enter.
        expect(control).to_have_value(wanted)
        return wanted
    if facts["tag"] == "select":
        options = control.locator("option").evaluate_all("opts => opts.map((o) => o.value)")
        chosen = wanted if wanted in options else next((value for value in options if value), "")
        if not chosen:
            return ""
        control.select_option(chosen)
        return chosen
    control.fill(wanted)
    return wanted


def _fill_profile_form(page: Page, form: Locator) -> dict[str, str]:
    """Answer the empty profile fields; returns ``{LearnerProfile field: what was typed}``."""
    form.locator("details:not([open])").evaluate_all(
        "folds => folds.forEach((f) => { f.open = true; })"
    )
    saved: dict[str, str] = {}
    for control in form.locator("input, select, textarea").all():
        facts = control.evaluate(_CONTROL)
        key = f"{facts['name']} {facts['id']}"
        if (
            facts["type"] in {"hidden", "submit", "button", "reset", "image", "file"}
            or _NEVER_TYPED.search(key)
            or not control.is_visible()
            or not control.is_enabled()
        ):
            continue
        if facts["type"] in {"checkbox", "radio"}:
            if facts["required"] and not facts["checked"]:
                control.check()
            continue
        answer = next(
            ((pattern, value) for pattern, value in _ANSWERS if re.search(pattern, key, re.I)),
            None,
        )
        if facts["value"] or not (facts["required"] or answer):
            continue
        value = _answer(page, control, facts, answer[1] if answer else "Synthetic value")
        field = next(
            (
                name
                for name in _PROFILE_FIELDS
                if facts["name"] == name or facts["name"].endswith(f"_{name}")
            ),
            None,
        )
        if field is not None:
            saved[field] = value
    return saved


def _save_profile_form(page: Page, form: Locator) -> None:
    controls = [control for control in form.locator(_SUBMIT).filter(visible=True).all()]
    controls = [control for control in controls if control.is_enabled()]
    labels = [
        (control, (control.inner_text() or control.get_attribute("value") or "").strip())
        for control in controls
    ]
    assert labels, "the community profile form has no submit control"
    saves = [
        control for control, label in labels if _SAVE.search(label) and not _NOT_SAVE.search(label)
    ]
    (saves or controls)[-1].click()
    page.wait_for_load_state()
    summary = _error_summary(page)
    assert not summary.count(), f"the community profile was not saved: {summary.inner_text()}"


def _assert_profile_saved(applicant, saved: dict[str, str]) -> None:
    profile = LearnerProfile.objects.filter(user=applicant).first()
    assert profile is not None, "the community profile was not saved"
    for field, value in saved.items():
        stored = str(getattr(profile, field) or "").strip()
        assert stored == value, f"{field} reads {stored!r} after saving the community profile"


# --- evidence -----------------------------------------------------------------------------


def _theme(page: Page, dark: bool) -> None:
    page.evaluate("dark => window.applyDarkModePreference(dark)", dark)
    expect(page.locator("body.dark-mode")).to_have_count(int(dark))


def _shot(page: Page, name: str, width: int, dark: bool) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    # Drop keyboard focus so the skip link does not cover the capture.
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.screenshot(
        path=str(SCREENSHOTS / f"{name}-{width}-{'dark' if dark else 'light'}.png"),
        full_page=True,
    )


# --- the chooser --------------------------------------------------------------------------


def test_chooser_offers_the_three_methods_to_everyone_without_a_form(page: Page, live_server):
    member = _person("sjm-chooser")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server)
    _open(page, live_server, CHOICE)
    _expect_chooser(page)
    expect(page.locator("main form")).to_have_count(0)
    # The same choice for an account that has not asked yet; looking opens nothing.
    _sign_in(page, live_server, member)
    _open(page, live_server, CHOICE)
    _at(page, CHOICE)
    _expect_chooser(page)
    expect(page.locator("main form")).to_have_count(0)
    assert not Application.objects.filter(user=member).exists()


def test_chooser_sends_an_applicant_to_the_request_that_offers_the_methods(page: Page, live_server):
    applicant = _complete_person("sjm-chooser-applicant")
    services.apply(applicant)
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CHOICE)
    _at(page, REQUEST)
    status = f"Status: {Application.State.PENDING.label}"
    expect(page.locator("main").get_by_text(status, exact=True)).to_be_visible()
    _expect_chooser(page)


def test_method_pages_send_a_visitor_to_sign_in_and_back(page: Page, live_server):
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server)
    for path in (VOUCH, LINKEDIN):
        _open(page, live_server, path)
        _at(page, LOGIN)
        assert _query(page).get("next") == [path], page.url
    # The code page is public; the account it needs is asked for on the page itself.
    _open(page, live_server, CODE)
    _at(page, CODE)
    expect(page.locator("main form")).to_have_count(0)
    create = page.get_by_role("link", name=CREATE_ACCOUNT)
    expect(create).to_be_visible()
    next_url = urlsplit(create.get_attribute("href") or "")
    assert next_url.path == "/accounts/signup/"
    assert parse_qs(next_url.query).get("next") == [CODE]


# --- vouch --------------------------------------------------------------------------------


def test_incomplete_profile_completes_the_community_profile_then_gets_the_vouch_link(
    page: Page, live_server
):
    applicant = _person("sjm-incomplete")
    member, _membership = _member("sjm-incomplete-voucher")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, VOUCH)
    expect(_one_more_step(page)).to_be_visible()
    step = _complete_profile_control(page)
    expect(step).to_be_visible()
    # The step comes before any link: nothing to copy, nothing to hand out yet.
    expect(page.get_by_role("heading", name=VOUCH_LINK)).to_have_count(0)
    assert not _links_for_others(page), "a vouch link is handed out before the profile is complete"

    step.click()
    page.wait_for_load_state()
    form = _profile_form(page)
    saved = _fill_profile_form(page, form)
    _save_profile_form(page, form)

    # Back on the vouch page at its link: the step is gone, and its one form remains.
    _at(page, VOUCH)
    expect(_one_more_step(page)).to_have_count(0)
    _assert_profile_saved(applicant, saved)
    assert not Application.objects.filter(user=applicant).exists()
    # The rules and the consent are the form: nothing opens without them.
    _press(page, _form_of(page, GET_VOUCH_LINK), GET_VOUCH_LINK)
    expect(_error_summary(page)).to_be_visible()
    assert not Application.objects.filter(user=applicant).exists()

    _get_vouch_link(page)
    link = _assert_vouch_link_ready(page, live_server, applicant)
    # The member side of that link: the form, then the approval.
    _assert_link_opens_a_vouch_request(page, live_server, link, member)


def test_complete_profile_skips_the_step_and_gets_the_vouch_link(page: Page, live_server):
    applicant = _complete_person("sjm-complete")
    member, membership = _member("sjm-complete-voucher")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, VOUCH)
    expect(_one_more_step(page)).to_have_count(0)
    expect(_complete_profile_control(page)).to_have_count(0)

    _get_vouch_link(page)
    link = _assert_vouch_link_ready(page, live_server, applicant)

    _assert_link_opens_a_vouch_request(page, live_server, link, member)
    _vouch(page)
    application = _the_one_application(applicant, state=Application.State.APPROVED)
    assert application.sponsor_id == membership.pk


def test_the_vouch_link_shows_the_approved_community_profile(page: Page, live_server):
    """The consent recorded when a request opens must publish the profile it consented to.

    Owner intent (``slack_access.join_methods``): the rules and the consent are
    asked once, when the request opens, "then the ready-to-copy vouch link" —
    with nothing left to confirm, and the member reading the approved profile
    behind the link.
    """
    applicant = _complete_person("sjm-shared")
    member, _membership = _member("sjm-shared-voucher")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, VOUCH)
    _get_vouch_link(page)
    application = _the_one_application(applicant)
    expected = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])
    problems = []
    if page.get_by_role("button", name=SHARE_AGAIN).count():
        problems.append(
            "right after the request opened, the vouch page asks to share the profile again "
            "('Share my updated profile') instead of only offering the link"
        )
        _shot(page, "finding-vouch-link-asks-to-share-again", VIEWPORT["width"], False)
    _sign_in(page, live_server, member)
    response = page.goto(expected)
    assert response is not None and response.status == 200, "the vouch link did not open"
    if not page.locator("main").get_by_text(BIO, exact=False).count():
        problems.append(
            "a member opening the vouch link reads no community profile: the consent recorded "
            "when the request opened did not snapshot the profile it consented to"
        )
    if not page.get_by_role("heading", name=APPLICANT_NAME).count():
        problems.append("a member opening the vouch link reads no applicant name")
    if problems:
        _shot(page, "finding-vouch-link-member-view", VIEWPORT["width"], False)
    assert not problems, "\n".join(problems)


# --- LinkedIn -----------------------------------------------------------------------------


def _linkedin_form(page: Page) -> Locator:
    return (
        page.locator("form")
        .filter(has=page.locator('[name="post_url"]'))
        .filter(visible=True)
        .first
    )


def _expect_no_vouch_link(page: Page) -> None:
    assert _copy_vouch_link_button(page) is None, (
        "the LinkedIn page offers a copy-vouch-link button"
    )
    assert not _links_for_others(page), "the LinkedIn page shows a vouch link"


def test_linkedin_method_holds_the_linkedin_proof_alone(page: Page, live_server):
    # No community profile: the LinkedIn page asks for the post and nothing else.
    applicant = _person("sjm-linkedin")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CHOICE)
    _choose(page, "linkedin")
    expect(_one_more_step(page)).to_have_count(0)
    _expect_no_vouch_link(page)

    # The rules come before the proof, and nothing opens without them.
    rules = _form_of(page, GET_CODE)
    _press(page, rules, GET_CODE)
    expect(_error_summary(page)).to_be_visible()
    assert not Application.objects.filter(user=applicant).exists()
    _tick_every_box(rules)
    _press(page, rules, GET_CODE)
    _at(page, LINKEDIN)

    application = _the_one_application(applicant)
    evidence = LinkedInEvidence.objects.get(application=application)
    expect(page.locator("[data-linkedin-post]")).to_contain_text(evidence.code)
    _expect_no_vouch_link(page)

    form = _linkedin_form(page)
    post = form.locator('[name="post_url"]')
    post.fill("https://example.invalid/not-linkedin")
    _submit_control(form).click()
    expect(_error_summary(page)).to_be_visible()
    assert not LinkedInEvidence.objects.get(pk=evidence.pk).post_url
    post.fill(POST + "?utm_source=share")
    _submit_control(form).click()
    expect(page.get_by_role("status").filter(has_text=AWAITING_REVIEW)).to_be_visible()
    evidence.refresh_from_db()
    assert (evidence.status, evidence.post_url) == (LinkedInEvidence.Status.SUBMITTED, POST)
    _the_one_application(applicant, (application.pk, application.vouch_key))


# --- code ---------------------------------------------------------------------------------


def _code_form(page: Page) -> Locator:
    return page.locator("form[data-join-code]").filter(visible=True).first


def _expect_refused(page: Page, live_server, path: str, statuses: set[int], submit) -> int:
    """Send a POST the server must refuse, and keep the harness out of it.

    The harness fails a test on every error response the browser console
    reports. A refusal is the expected outcome here, so the real POST goes to
    the server and only its status is rewritten on the way back. The form
    posts to its page with its query string, so the pattern is a glob. The
    single status the server answered is returned.
    """
    answered: list[int] = []

    def refuse(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        response = route.fetch(max_redirects=0)
        answered.append(response.status)
        route.fulfill(response=response, status=200)

    page.route(live_server.url + path + "*", refuse)
    try:
        submit()
        page.wait_for_load_state()
    finally:
        page.unroute(live_server.url + path + "*", refuse)
    assert len(answered) == 1 and answered[0] in statuses, (
        f"the server answered {answered}, expected one of {sorted(statuses)}"
    )
    return answered[0]


def test_code_method_needs_no_profile_and_refuses_a_code_it_does_not_know(page: Page, live_server):
    applicant = _person("sjm-code")
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CHOICE)
    _choose(page, "code")
    expect(_one_more_step(page)).to_have_count(0)
    expect(_complete_profile_control(page)).to_have_count(0)
    form = _code_form(page)
    code = form.locator('[name="code"]')
    expect(code).to_be_visible()
    expect(_submit_control(form)).to_be_visible()

    # A code the link carried fills the field, and nothing else happens.
    _open(page, live_server, CODE + "?code=dtc-live-26")
    expect(code).to_have_value("DTCLIVE26")
    assert not Application.objects.filter(user=applicant).exists()

    # An empty field is the form's own error.
    code.fill("")
    _submit_control(form).click()
    expect(_error_summary(page)).to_be_visible()
    assert not Application.objects.filter(user=applicant).exists()

    # An account with no recorded acknowledgement accepts the three community
    # rules here: an unticked submission is refused and records nothing. The
    # refusal is the form's own answer or the page's 403, whichever the
    # implementation checks first; both show the error and open nothing.
    code.fill("NOT-A-CODE")
    _expect_refused(page, live_server, CODE, {200, 403}, lambda: _submit_control(form).click())
    expect(_error_summary(page)).to_be_visible()
    assert not Application.objects.filter(user=applicant).exists()
    assert not RulesAcknowledgement.objects.filter(user=applicant).exists()
    _tick_every_box(form)

    # With the rules accepted, a code nobody issued is refused in the owner's
    # words, never by repeating the code.
    _expect_refused(page, live_server, CODE, {403}, lambda: _submit_control(form).click())
    expect(_error_summary(page)).to_contain_text(re.compile(r"code", re.I))
    expect(_error_summary(page)).not_to_contain_text("NOT-A-CODE")
    _at(page, CODE)
    assert not Application.objects.filter(user=applicant).exists(), (
        "a refused code opened a request"
    )


def test_a_code_joins_with_no_bio_no_vouch_and_no_linkedin(page: Page, live_server):
    """The third way: accepted rules and a working code, nothing else asked.

    No community profile (no bio), no member vouch and no LinkedIn post: the
    code approves the account's one request on the spot.
    """
    applicant = _person("sjm-code-joins")
    _join_code(_person("sjm-code-joins-owner", is_staff=True))
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CODE)
    form = _code_form(page)
    expect(form.locator('[name="code"]')).to_be_visible()
    # The three community rules are the page's own gate, accepted here.
    _tick_every_box(form)
    form.locator('[name="code"]').fill("dtc live 26")
    _submit_control(form).click()
    page.wait_for_load_state()

    _at(page, REQUEST)
    expect(page.get_by_role("heading", name=INVITE_READY)).to_be_visible()
    application = _the_one_application(applicant, state=Application.State.APPROVED)
    assert application.approval_source == Application.JOIN_CODE
    assert application.sponsor_id is None, "a code never records a sponsor"
    assert application.vouch_key is None, "an approved request carries no vouch link"
    evidence = LinkedInEvidence.objects.get(application=application)
    assert (evidence.status, evidence.post_url) == (LinkedInEvidence.Status.AWAITING, "")
    assert not Decision.objects.filter(application=application, action="linkedin_submit").exists()
    assert RulesAcknowledgement.objects.filter(user=applicant).exists()
    assert not LearnerProfile.objects.filter(user=applicant).exists(), (
        "the code route never asked for a community profile"
    )

    # With an acknowledgement recorded, the rules are not asked again.
    _open(page, live_server, CODE)
    expect(_code_form(page).get_by_role("checkbox")).to_have_count(0)


# --- changing method and earlier links ---------------------------------------------------


def test_changing_method_keeps_the_one_request_and_its_link(page: Page, live_server):
    applicant = _complete_person("sjm-switch")
    _join_code(_person("sjm-switch-owner", is_staff=True))
    page.set_viewport_size(VIEWPORT)
    _sign_in(page, live_server, applicant)
    _open(page, live_server, CHOICE)
    _choose(page, "vouch")
    _get_vouch_link(page)
    first_link = _offered_vouch_link(page)
    application = _the_one_application(applicant)
    identity = (application.pk, application.vouch_key)

    for method in ("linkedin", "code", "vouch"):
        _open(page, live_server, CHOICE)
        _choose(page, method)
        _the_one_application(applicant, identity)
    for path in (LINKEDIN, CODE, REQUEST, VOUCH):
        _open(page, live_server, path)
        _the_one_application(applicant, identity)
    assert _offered_vouch_link(page) == first_link, "changing method changed the vouch link"

    # A code then approves that same request, typed the way a stream shows it.
    _open(page, live_server, CODE)
    form = _code_form(page)
    form.locator('[name="code"]').fill("dtc live 26")
    _submit_control(form).click()
    page.wait_for_load_state()
    _at(page, REQUEST)
    expect(page.get_by_role("heading", name=INVITE_READY)).to_be_visible()
    application = _the_one_application(applicant, state=Application.State.APPROVED)
    assert application.approval_source == Application.JOIN_CODE


def test_links_shared_before_the_change_keep_working(page: Page, live_server):
    applicant = _complete_person("sjm-earlier")
    member, membership = _member("sjm-earlier-voucher")
    # A request opened the earlier way, carrying the link the applicant may already share.
    application = services.apply(applicant)
    shared = reverse("slack-access:vouch", args=[application.vouch_key])
    page.set_viewport_size(VIEWPORT)

    # The earlier Join Slack links land on the chooser with what the link carried.
    _sign_in(page, live_server)
    for earlier, carried in (
        ("/slack?join=1&partner=SYNTH-ONB", {"partner": ["SYNTH-ONB"]}),
        (f"{REQUEST}?invite=opaque-invitation", {"invite": ["opaque-invitation"]}),
    ):
        _open(page, live_server, earlier)
        _at(page, CHOICE)
        assert _query(page) == carried, page.url

    # A page addressed without its slash is the same page, wherever it ends up.
    for path in (CHOICE, VOUCH, LINKEDIN, CODE):
        _open(page, live_server, path)
        slashed = page.url
        _open(page, live_server, path.rstrip("/"))
        assert page.url == slashed, f"{path.rstrip('/')} did not land on {slashed}"

    # The link the page hands out is the one that existed before, and a member can vouch.
    _sign_in(page, live_server, applicant)
    _open(page, live_server, VOUCH)
    _get_vouch_link(page)
    offered = _offered_vouch_link(page)
    assert offered == live_server.url + shared
    _sign_in(page, live_server, member)
    _open(page, live_server, shared)
    expect(_vouch_form(page).locator('[name="acknowledge"]')).to_be_visible()
    _assert_link_opens_a_vouch_request(page, live_server, offered, member)
    _vouch(page)
    application.refresh_from_db()
    assert (application.state, application.sponsor_id) == (
        Application.State.APPROVED,
        membership.pk,
    )


# --- layout ------------------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_join_pages_fill_the_width_in_both_themes(page: Page, live_server, width: int):
    fresh = _complete_person(f"sjm-width-fresh-{width}")
    waiting = _complete_person(f"sjm-width-waiting-{width}")
    services.apply(waiting)
    shared_links.consent(waiting)
    step = _person(f"sjm-width-step-{width}")
    page.set_viewport_size({"width": width, "height": 900})

    for name, user, path in (
        ("chooser", fresh, CHOICE),
        ("vouch-form", fresh, VOUCH),
        ("linkedin-form", fresh, LINKEDIN),
        ("code-form", fresh, CODE),
        ("request-with-chooser", waiting, CHOICE),
        ("vouch-link", waiting, VOUCH),
        ("linkedin-route", waiting, LINKEDIN),
        ("vouch-one-more-step", step, VOUCH),
    ):
        _sign_in(page, live_server, user)
        _open(page, live_server, path)
        _no_sideways_scroll(page)
        expect(page.locator("main").get_by_role("heading", level=1)).to_have_count(1)
        for dark in (False, True):
            _theme(page, dark)
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            _shot(page, name, width, dark)
        assert_accessible_page(page, f"slack.join-methods.{name}.{width}")

    # The step's one action opens the profile every member edits.
    _sign_in(page, live_server, step)
    _open(page, live_server, VOUCH)
    _complete_profile_control(page).click()
    page.wait_for_load_state()
    _at(page, "/accounts/welcome/")
    assert _query(page).get("next") == [f"{VOUCH}#vouch-link"]
    expect(_profile_form(page)).to_be_visible()
    for dark in (False, True):
        _theme(page, dark)
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        _shot(page, "community-profile-form", width, dark)
