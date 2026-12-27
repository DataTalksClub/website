"""The ``slack`` action: create or resume the one Slack request.

An adapter over ``slack_access.services.apply`` kept in onboarding, so the
Slack application owns its policy (verification, bans, the staff review
queue) and onboarding only supplies the person's stored questionnaire
answers. Completing creates the request so the applicant can choose an approval route.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

#: The member invitation token the request page accepts as ``?invite=``;
#: same salt and lifetime as ``slack_access.views``.
INVITE_SALT = "slack-member-invite"
INVITE_MAX_AGE_SECONDS = 7 * 86400
MAX_INVITE_LENGTH = 512

MESSAGES = {
    "pending": (
        "Your request to join DataTalks.Club Slack is in. Open your request to see "
        "how to ask for a member vouch or submit a LinkedIn post for review."
    ),
    "approved": "Your Slack request is approved. Open the request page to get your invitation.",
    "joined": "You are already a member of DataTalks.Club Slack.",
    "closed": "We could not open a Slack request for this account. The request page explains why.",
}


def _sponsor(token: object, user: Any) -> Any:
    """The inviting member, or None: an unusable invitation leaves the plain request."""

    from slack_access.services import invite_sponsor

    if not isinstance(token, str) or not token:
        return None
    try:
        pk = signing.loads(token, salt=INVITE_SALT, max_age=INVITE_MAX_AGE_SECONDS)
        return invite_sponsor(pk, user.pk)
    except (signing.BadSignature, ValueError, TypeError):
        return None


def _legacy_bio(intent: PendingIntent) -> str:
    """The bio an intent started before the profile step carries, never stored.

    The questionnaire no longer asks or writes the old questions: only an
    unconfirmed intent's own ``what`` still opens the request this link was
    sent for, in memory. Pending applications keep working through it.
    """

    entrance = intent.entrance or {}
    return str(entrance.get("what") or "").strip()[:2000]


class SlackHandler(HandlerBase):
    kind = "slack"
    title = "join DataTalks.Club Slack"
    return_to_result = True

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        from slack_access.forms import PROFILE_STEP_LEDE, PROFILE_STEP_TITLE

        return PageCopy(title=PROFILE_STEP_TITLE, lede=PROFILE_STEP_LEDE, submit="Request access")

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        invite = context.get("invite")
        if invite in (None, ""):
            return {}
        if not isinstance(invite, str) or len(invite) > MAX_INVITE_LENGTH:
            raise ValidationError("This member invitation is not valid.")
        return {"invite": invite}

    def prepare(self, intent: PendingIntent) -> None:
        # A fresh signed-in intent can resolve its invitation on the standby.
        # The primary still locks and validates the candidate before saving it.
        if (
            intent.pk is None
            and intent.user_id is not None
            and (invite := intent.context.get("invite"))
        ):
            intent._slack_sponsor = _sponsor(invite, intent.user)  # type: ignore[attr-defined]

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from slack_access import request_details, shared_links
        from slack_access import services as slack_services
        from slack_access.attribution import attribution_fields
        from slack_access.existing_member import current_member
        from slack_access.models import Application

        url = reverse("slack-access:application")
        # Retry a standby miss on the primary in case replay is behind.
        sponsor = getattr(intent, "_slack_sponsor", None) or _sponsor(
            (intent.context or {}).get("invite"), user
        )
        profile = {
            name: value
            for name, value in (intent.answers or {}).items()
            if name in request_details.SLACK_PROFILE_FIELDS
        }
        if not profile.get("about_me"):
            # An intent started before the profile step carries the old
            # questionnaire's bio: it still opens this request, in memory.
            legacy = _legacy_bio(intent)
            if legacy:
                profile = {"about_me": legacy}
        try:
            if profile.get("about_me"):
                # The profile-completion step (intake 2955fb98). A signed-out
                # start for an address that already has an account only fills
                # empty profile fields: anyone can type an address.
                signed_in = intent.user_id is not None
                application = request_details.submit(
                    user,
                    profile,
                    sponsor=sponsor,
                    fill_only=not signed_in,
                    vouch_answers=intent.answers if signed_in else None,
                    new_only=signed_in
                    and (intent.pk is None or not getattr(intent, "_ob_has_slack_app", True)),
                )
            else:
                # Opened from a dedicated join page (/community/slack/join/...):
                # the request opens without a profile step, and the vouch
                # page's consent travels with it (``slack_access.shared_links``).
                if current_member(user) is not None:
                    return CompletionResult(url=url, message=MESSAGES["joined"], followup=False)
                signed_in = intent.user_id is not None
                application = request_details.open_request(
                    user,
                    sponsor=sponsor,
                    attribution=attribution_fields(intent.answers or {}),
                    new_only=signed_in
                    and (intent.pk is None or not getattr(intent, "_ob_has_slack_app", True)),
                    consent=signed_in
                    and (intent.answers or {}).get(shared_links.CONSENT_FIELD) is True,
                )
        except slack_services.AlreadyInSlack:
            # Workspace access, not a request: nothing is written or sent.
            return CompletionResult(url=url, message=MESSAGES["joined"], followup=False)
        except (PermissionDenied, ValueError):
            return CompletionResult(url=url, message=MESSAGES["closed"])
        state = application.state
        if state == Application.State.PENDING:
            return CompletionResult(url=url, message=MESSAGES["pending"])
        if state == Application.State.APPROVED:
            return CompletionResult(url=url, message=MESSAGES["approved"])
        if state == Application.State.JOINED:
            return CompletionResult(url=url, message=MESSAGES["joined"])
        return CompletionResult(url=url, message=MESSAGES["closed"])
