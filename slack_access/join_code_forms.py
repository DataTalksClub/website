"""The join-code form: the code field plus the method pages' shared rules form.

``JoinRulesForm`` owns the three community-rules checkboxes (``slack_access.
forms``); this subclass only adds the code field, so the code page asks the
rules exactly the way the vouch and LinkedIn pages do, and only the first
time (``ask_rules``).
"""

from django import forms

from .forms import JoinRulesForm


class JoinCodeForm(JoinRulesForm):
    """One code field, then the rules boxes when the person has not accepted them yet."""

    code = forms.CharField(
        label="Join code",
        max_length=64,
        widget=forms.TextInput(
            attrs={
                "class": "field-input",
                "autocomplete": "off",
                "autocapitalize": "characters",
                "spellcheck": "false",
            }
        ),
        error_messages={"required": "Enter the code you were given."},
    )
