"""The entrance questionnaire: the Slack request's questions, asked once for every signup.

Wording follows ``slack_access.forms.ApplicationForm`` (who are you, what do
you do, where do you work), with the explicit "not currently working" answer
the Slack specification asks for as its own checkbox.
"""

from __future__ import annotations

import copy
from typing import Any

from django import forms

from slack_access.forms import SlackProfileForm

NEWSLETTER_LABEL = "Send me the weekly DataTalks.Club newsletter. I can unsubscribe at any time."
NEWSLETTER_REQUIRED_ERROR = "Tick the box to subscribe to the newsletter."
WORK_REQUIRED_ERROR = (
    "Tell us where you work or study, or tick “I’m not currently working or studying”."
)


def _text(**attrs: Any) -> forms.TextInput:
    return forms.TextInput(attrs={"class": "field-input", **attrs})


class EntranceForm(forms.Form):
    """Email (visitors only), the three questions, and the separate newsletter box."""

    email = forms.EmailField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"class": "field-input", "autocomplete": "email"}),
        help_text="We send one link to confirm it is yours.",
    )
    who = forms.CharField(label="Who are you?", max_length=500, widget=_text())
    what = forms.CharField(
        label="What do you do?",
        max_length=2000,
        widget=forms.Textarea(attrs={"class": "field-input", "rows": 4}),
    )
    work = forms.CharField(
        label="Where do you work or study?",
        max_length=500,
        required=False,
        widget=_text(),
        help_text="Your company, university or school.",
    )
    not_working = forms.BooleanField(
        label="I’m not currently working or studying",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    newsletter = forms.BooleanField(
        label=NEWSLETTER_LABEL,
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(
        self,
        *args: Any,
        ask_email: bool,
        ask_newsletter: bool,
        newsletter_required: bool,
        reuse: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.reuse = reuse
        if not ask_email:
            del self.fields["email"]
        if reuse:
            for name in ("who", "what", "work", "not_working"):
                del self.fields[name]
        if not ask_newsletter:
            del self.fields["newsletter"]
        elif newsletter_required:
            field = self.fields["newsletter"]
            field.required = True
            field.error_messages["required"] = NEWSLETTER_REQUIRED_ERROR

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        if (
            not self.reuse
            and not cleaned.get("not_working")
            and not str(cleaned.get("work") or "").strip()
            and "work" not in self.errors
        ):
            self.add_error("work", WORK_REQUIRED_ERROR)
        return cleaned


class SlackEntranceForm(SlackProfileForm):
    """The Slack questionnaire: a profile-completion step (intake 2955fb98).

    Email (visitors only), the profile's bio and links
    (``slack_access.forms.SlackProfileForm``) and the separate newsletter box.
    Never the entrance questions (who, what, work): the Slack request reuses
    what the account already saved instead.
    """

    def __init__(self, *args: Any, ask_email: bool, ask_newsletter: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        fields = {}
        if ask_email:
            fields["email"] = copy.deepcopy(EntranceForm.base_fields["email"])
        fields.update(self.fields)
        if ask_newsletter:
            fields["newsletter"] = copy.deepcopy(EntranceForm.base_fields["newsletter"])
        self.fields = fields
