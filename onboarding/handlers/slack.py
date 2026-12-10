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

from ..models import EntranceAnswers, PendingIntent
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

    from slack_access.models import Membership

    if not isinstance(token, str) or not token:
        return None
    try:
        pk = signing.loads(token, salt=INVITE_SALT, max_age=INVITE_MAX_AGE_SECONDS)
        member = Membership.objects.get(pk=pk, banned_at__isnull=True, present=True)
    except (signing.BadSignature, Membership.DoesNotExist, ValueError, TypeError):
        return None
    return None if member.user_id == user.pk else member


def _saved_answers(user: Any) -> EntranceAnswers | None:
    """The answers the engine just saved (cached on the user), else one read."""

    reverse = EntranceAnswers.user.field.remote_field
    if reverse.is_cached(user):
        cached = reverse.get_cached_value(user)
        if isinstance(cached, EntranceAnswers):
            return cached
    return EntranceAnswers.objects.filter(user=user).first()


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

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from slack_access import request_details
        from slack_access import services as slack_services
        from slack_access.existing_member import current_member
        from slack_access.models import Application

        url = reverse("slack-access:application")
        sponsor = _sponsor((intent.context or {}).get("invite"), user)
        profile = {
            name: value
            for name, value in (intent.answers or {}).items()
            if name in request_details.PROFILE_FIELDS
        }
        try:
            if profile.get("about_me"):
                # The profile-completion step (intake 2955fb98). A signed-out
                # start for an address that already has an account only fills
                # empty profile fields: anyone can type an address.
                application = request_details.submit(
                    user, profile, sponsor=sponsor, fill_only=intent.user_id is None
                )
            else:
                # An intent started before the profile step keeps its answers.
                answers = _saved_answers(user)
                if answers is None:
                    if current_member(user) is not None:
                        return CompletionResult(url=url, message=MESSAGES["joined"], followup=False)
                    return CompletionResult(url=url, message=MESSAGES["closed"])
                application = slack_services.apply_in_transaction(
                    user,
                    who=answers.who,
                    work=answers.work_answer,
                    what=answers.what,
                    sponsor=sponsor,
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
