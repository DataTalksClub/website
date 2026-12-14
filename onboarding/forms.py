"""The entrance questionnaire: a profile-completion step, asked once for every signup but events.

Every signup but an event registration (a course, a worksheet, the newsletter)
completes the person's DataTalks.Club profile the way the Slack request does
(intake 2955fb98): a short bio and optional LinkedIn, X and personal website
links, the same ``LearnerProfile`` fields Account settings edits. An event
seat is taken with one click instead (t4430u): no bio, no links, no extra
form. Name, work and study are never asked: the account's own form or profile
already has them.

Only the Slack request asks for consent to show profile details on its vouch page.
"""

from __future__ import annotations

import copy
from typing import Any

from django import forms

from slack_access.forms import SlackProfileForm, VouchLinksForm, rules_acknowledgement_fields

NEWSLETTER_LABEL = "Send me the weekly DataTalks.Club newsletter. I can unsubscribe at any time."
NEWSLETTER_REQUIRED_ERROR = "Tick the box to subscribe to the newsletter."

EMAIL_FIELD = forms.EmailField(
    label="Email",
    max_length=254,
    widget=forms.EmailInput(attrs={"class": "field-input", "autocomplete": "email"}),
    help_text="We send one link to confirm it is yours.",
)
NEWSLETTER_FIELD = forms.BooleanField(
    label=NEWSLETTER_LABEL,
    required=False,
    widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
)
#: Outside the Slack request, the LinkedIn field has no verified post to
#: distinguish itself from (``SlackProfileForm`` keeps that note for /slack).
GENERAL_HELP = {
    "linkedin_url": "Optional, for example https://www.linkedin.com/in/your-name/.",
}


def _with_contact_fields(fields, *, ask_email, ask_newsletter):
    if ask_email:
        fields = {"email": copy.deepcopy(EMAIL_FIELD), **fields}
    if ask_newsletter:
        fields["newsletter"] = copy.deepcopy(NEWSLETTER_FIELD)
    return fields


class _ProfileStep(SlackProfileForm):
    """The profile step, with the address (visitors only) and the newsletter box."""

    def __init__(self, *args: Any, ask_email: bool, ask_newsletter: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields = _with_contact_fields(
            self.fields, ask_email=ask_email, ask_newsletter=ask_newsletter
        )


class SlackEntranceForm(VouchLinksForm):
    """The Slack request's profile fields and vouch-page consent."""

    def __init__(self, *args: Any, ask_email: bool, ask_newsletter: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        consent = self.fields.pop("public_profile_consent")
        self.fields = _with_contact_fields(
            self.fields, ask_email=ask_email, ask_newsletter=ask_newsletter
        )
        self.fields.update(rules_acknowledgement_fields())
        self.fields["public_profile_consent"] = consent


class EntranceForm(_ProfileStep):
    """Every other signup's questionnaire: a course, a worksheet, the newsletter.

    The same profile step as the Slack request (``SlackEntranceForm``): the
    address (visitors only), the profile's bio and links and the separate
    newsletter box, which a newsletter signup requires. Event seats are taken
    with one click instead (t4430u) and never start this questionnaire. The
    entrance questions (who, what, work) are never asked.
    """

    def __init__(
        self,
        *args: Any,
        ask_newsletter: bool,
        newsletter_required: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, ask_newsletter=ask_newsletter, **kwargs)
        for name, help_text in GENERAL_HELP.items():
            self.fields[name].help_text = help_text
        if ask_newsletter and newsletter_required:
            field = self.fields["newsletter"]
            field.required = True
            field.error_messages["required"] = NEWSLETTER_REQUIRED_ERROR
