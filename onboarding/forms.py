"""The entrance questionnaire: a profile-completion step, asked once for every signup.

Every signup (a course, an event, a worksheet, the newsletter) completes the
person's DataTalks.Club profile the way the Slack request does (intake
2955fb98): a short bio and optional LinkedIn, X and personal website links,
the same ``LearnerProfile`` fields Account settings edits. Name, work and
study are never asked: the account's own form or profile already has them.

Only the Slack request also asks which links members may see on its vouch page
(intake 7e1fa8d3): ``SlackEntranceForm`` adds the sharing section that
``slack_access.forms.VouchLinks`` describes.
"""

from __future__ import annotations

import copy
from typing import Any

from django import forms

from slack_access.forms import SHARED_FIELDS, SlackProfileForm, VouchLinks, VouchLinksForm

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


class _ProfileStep(SlackProfileForm):
    """The profile step, with the address (visitors only) and the newsletter box."""

    def __init__(self, *args: Any, ask_email: bool, ask_newsletter: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        fields: dict[str, forms.Field] = {}
        if ask_email:
            fields["email"] = copy.deepcopy(EMAIL_FIELD)
        fields.update(self.fields)
        if ask_newsletter:
            fields["newsletter"] = copy.deepcopy(NEWSLETTER_FIELD)
        self.fields = fields


class SlackEntranceForm(VouchLinks, _ProfileStep):
    """The Slack request's questionnaire: a profile-completion step and a
    sharing section (intake 2955fb98, 7e1fa8d3).

    Email (visitors only), the profile's bio and links
    (``slack_access.forms.SlackProfileForm``), then the links members see on
    the vouch page, then the separate newsletter box. Never the entrance
    questions (who, what, work): the Slack request reuses what the account
    already saved instead. ``EntranceForm`` is the same questionnaire for
    every other signup, without the sharing section.
    """

    def __init__(self, *args: Any, ask_email: bool, ask_newsletter: bool, **kwargs: Any) -> None:
        super().__init__(*args, ask_email=ask_email, ask_newsletter=ask_newsletter, **kwargs)
        # The sharing section follows the profile's own links and comes before
        # the newsletter box; the LinkedIn profile stays the profile's field.
        names = list(self.fields)
        before = names[: names.index("newsletter")] if "newsletter" in names else names
        after = names[len(before) :]
        self.fields = {
            **{name: self.fields[name] for name in before},
            **{name: copy.deepcopy(VouchLinksForm.base_fields[name]) for name in SHARED_FIELDS},
            **{name: self.fields[name] for name in after},
        }
        self.share_section(linkedin_field=True)

    def _outside_section(self, *, after: bool) -> list:
        """The bound fields before the sharing section, or the ones after it."""
        names = list(self.fields)
        start = names.index("share_linkedin")
        if after:
            start += len(SHARED_FIELDS)
            return [self[name] for name in names[start:]]
        return [self[name] for name in names[:start]]

    @property
    def before_fields(self):
        """The fields ahead of the sharing section."""
        return self._outside_section(after=False)

    @property
    def after_fields(self):
        """The newsletter box, which follows the sharing section."""
        return self._outside_section(after=True)


class EntranceForm(_ProfileStep):
    """Every other signup's questionnaire: a course, an event, a worksheet, the newsletter.

    The same profile step as the Slack request (``SlackEntranceForm``): the
    address (visitors only), the profile's bio and links and the separate
    newsletter box, which a newsletter signup requires. The entrance questions
    (who, what, work) are never asked.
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
