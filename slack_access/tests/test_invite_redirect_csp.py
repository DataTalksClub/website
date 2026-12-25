"""Intake 62522b65: the browser must be allowed to follow the invite's redirect to Slack."""

from fnmatch import fnmatch
from urllib.parse import urlsplit

from django.test import override_settings
from django.urls import reverse

from .test_invite import ENV_URL, Base

WORKSPACE_URL = "https://synthetic-env.slack.com/join/shared_invite/env-canary"


def form_action_allows(policy, url):
    """Whether a CSP ``form-action`` lets a form submission be redirected to ``url``."""

    directive = next(
        part.split()[1:] for part in policy.split(";") if part.split()[:1] == ["form-action"]
    )
    target = urlsplit(url)
    for source in directive:
        if source.startswith("'"):
            continue
        allowed = urlsplit(source)
        # CSP host-source: an exact host, or ``*.`` for subdomains only.
        if allowed.scheme == target.scheme and (
            allowed.hostname == target.hostname
            or (
                allowed.hostname.startswith("*.")
                and fnmatch(target.hostname, allowed.hostname)
                and target.hostname != allowed.hostname[2:]
            )
        ):
            return True
    return False


@override_settings(SLACK_INVITE_URL=ENV_URL)
class InviteRedirectPolicyTests(Base):
    def setUp(self):
        super().setUp()
        self.approve()
        self.email_link = reverse("slack-access:redeem", args=[self.token()])
        self.request_page = reverse("slack-access:application")

    def test_browsers_may_follow_the_redeem_redirect_to_slack(self):
        """Chromium and WebKit apply ``form-action`` to the redirect of a form POST."""

        self.client.force_login(self.applicant)
        for response in (
            self.client.post(self.email_link),
            self.client.post(self.request_page, {"action": "redeem"}),
        ):
            self.assertEqual(response.status_code, 302)
            policy = response.headers["Content-Security-Policy"]
            # join.slack.com, then the workspace host it redirects to.
            self.assertTrue(form_action_allows(policy, response["Location"]))
            self.assertTrue(form_action_allows(policy, WORKSPACE_URL))
            self.assertFalse(form_action_allows(policy, "https://slack.com.evil.invalid/t/x"))
            self.assertFalse(form_action_allows(policy, "https://evil.invalid/t/x"))
