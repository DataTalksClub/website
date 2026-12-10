from django import forms

from . import services
from .models import Application

VOUCH_WARNING = (
    "By vouching, you take responsibility for this person with your own Slack account. "
    "If someone you vouched for is confirmed to be a spammer, both accounts can be suspended. "
    "Only vouch for people you know and trust."
)


def linkedin_post_lines(code):
    """The exact LinkedIn post template (#670), the one-time code on the final line."""

    return (
        "I'm applying to join the @DataTalksClub Slack to [say what you want to learn or discuss].",
        "Join the community at https://datatalks.club/slack",
        f"Verification code {code}",
    )


class ApplicationForm(forms.ModelForm):
    class Meta:
        model = Application
        fields = ["who", "work", "what"]
        labels = {
            "who": "Who are you?",
            "work": "Where do you work?",
            "what": "What do you do?",
        }
        help_texts = {"work": "If you are studying or not currently working, say so here."}
        widgets = {
            "who": forms.TextInput(attrs={"class": "field-input"}),
            "work": forms.TextInput(attrs={"class": "field-input"}),
            "what": forms.Textarea(attrs={"class": "field-input", "rows": 4}),
        }


class VouchForm(forms.Form):
    acknowledge = forms.BooleanField(
        label="I know this person and accept this responsibility.",
        help_text="Confirm only after reading the responsibility warning.",
        widget=forms.CheckboxInput(
            attrs={
                "class": "form-check-input",
                "aria-describedby": "slack-responsibility-warning",
            }
        ),
    )


class LinkedInEvidenceForm(forms.Form):
    post_url = forms.CharField(
        label="Published post URL",
        max_length=services.LINKEDIN_URL_MAX,
        help_text="Open your post on LinkedIn and copy its link, for example "
        "https://www.linkedin.com/posts/…",
        widget=forms.URLInput(
            attrs={"class": "field-input", "inputmode": "url", "autocomplete": "off"}
        ),
    )
    profile_url = forms.CharField(
        label="Your LinkedIn profile URL (optional)",
        required=False,
        max_length=services.LINKEDIN_URL_MAX,
        help_text="The profile that published the post, for example "
        "https://www.linkedin.com/in/your-name/. We also find it from the post.",
        widget=forms.URLInput(
            attrs={"class": "field-input", "inputmode": "url", "autocomplete": "url"}
        ),
    )

    def _clean_url(self, field, kind):
        try:
            return services.clean_linkedin_url(self.cleaned_data[field], kind=kind)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None

    def clean_post_url(self):
        return self._clean_url("post_url", "post")

    def clean_profile_url(self):
        if not self.cleaned_data["profile_url"].strip():
            return ""
        return self._clean_url("profile_url", "profile")
