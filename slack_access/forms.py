from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.urls import reverse
from django.utils.html import format_html

from . import linkedin_short_links, services
from .models import Application

VOUCH_WARNING = (
    "If you know this person, vouch only if you trust them to join. "
    "If you haven't met them, look at their public profile and check that it belongs to a "
    "real person before you decide. If you're unsure, leave the request unconfirmed. "
    "By vouching, you take responsibility for this person with your own Slack account. "
    "If someone you vouch for is confirmed to be a spammer, both accounts can be suspended."
)
KNOWN_MEMBER_VOUCH_WARNING = (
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


class VouchForm(forms.Form):
    acknowledge = forms.BooleanField(
        label="I've checked who this person is and accept responsibility for vouching for them.",
        help_text="Confirm only after reading the responsibility warning.",
        widget=forms.CheckboxInput(
            attrs={
                "class": "form-check-input",
                "aria-describedby": "slack-responsibility-warning",
            }
        ),
    )


class KnownMemberVouchForm(VouchForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["acknowledge"].label = "I know this person and accept this responsibility."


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
        value = self.cleaned_data["post_url"]
        if linkedin_short_links.is_short_link(value):
            # A LinkedIn app share link: one bounded request to lnkd.in, here and
            # only here (outside any transaction); the service gets the post URL.
            try:
                return linkedin_short_links.resolve(value)
            except linkedin_short_links.ShortLinkError as error:
                raise forms.ValidationError(str(error)) from None
        return self._clean_url("post_url", "post")

    def clean_profile_url(self):
        if not self.cleaned_data["profile_url"].strip():
            return ""
        return self._clean_url("profile_url", "profile")


#: The profile-completion step's copy (owner wording, intake 2955fb98).
PROFILE_STEP_TITLE = "Complete your profile"
PROFILE_STEP_LEDE = (
    "Add a short bio and any links you would like to share. We use these details to "
    "review your Slack request and give other members a way to get to know you if your "
    "profile is public. If you want someone to vouch for you, finish your profile so "
    "it has more trust. You can edit them later in Account settings."
)


class SlackProfileForm(forms.Form):
    """The Slack request: a short bio and optional links on the person's own profile.

    The same ``LearnerProfile`` fields Account settings edits. The links are
    profile details, not verification: a new request is still approved by a
    member vouch or a reviewed LinkedIn post (``LinkedInEvidenceForm``).
    A stored value submitted unchanged is accepted as it is, so an older
    profile link never blocks the request.
    """

    about_me = forms.CharField(
        label="Short bio",
        max_length=2000,
        help_text="What you do, or what you want to learn or discuss in the community.",
        widget=forms.Textarea(attrs={"class": "field-input", "rows": 4}),
    )
    linkedin_url = forms.CharField(
        label="LinkedIn profile URL",
        required=False,
        max_length=services.LINKEDIN_URL_MAX,
        help_text="Optional, for example https://www.linkedin.com/in/your-name/. Sharing it "
        "does not replace the member vouch or the LinkedIn post we verify for a new request.",
        widget=forms.URLInput(
            attrs={"class": "field-input", "inputmode": "url", "autocomplete": "url"}
        ),
    )
    x_url = forms.CharField(
        label="X profile URL",
        required=False,
        max_length=200,
        help_text="Optional, for example https://x.com/your_handle",
        widget=forms.URLInput(attrs={"class": "field-input", "inputmode": "url"}),
    )
    personal_website_url = forms.CharField(
        label="Personal website",
        required=False,
        max_length=200,
        help_text="Optional, for example https://your-site.com",
        widget=forms.URLInput(attrs={"class": "field-input", "inputmode": "url"}),
    )

    def _unchanged(self, name, value):
        return value == str(self.initial.get(name) or "").strip()

    def clean_about_me(self):
        value = self.cleaned_data["about_me"].strip()
        if not value:
            raise forms.ValidationError("Add a short bio.")
        return value

    def clean_linkedin_url(self):
        value = (self.cleaned_data.get("linkedin_url") or "").strip()
        if not value or self._unchanged("linkedin_url", value):
            return value
        try:
            return services.clean_linkedin_url(value, kind="profile")
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None

    def clean_x_url(self):
        from accounts.profile_links import clean_x_url

        value = (self.cleaned_data.get("x_url") or "").strip()
        if not value or self._unchanged("x_url", value):
            return value
        try:
            return clean_x_url(value)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None

    def clean_personal_website_url(self):
        value = (self.cleaned_data.get("personal_website_url") or "").strip()
        if not value or self._unchanged("personal_website_url", value):
            return value
        if "://" not in value:
            value = f"https://{value}"
        try:
            URLValidator(schemes=["http", "https"])(value)
        except ValidationError:
            raise forms.ValidationError("Enter a valid website URL.") from None
        return value


#: The consent a vouch link asks for (owner wording: the community profile is
#: the one profile, shared per request, never edited on the request page).
VOUCH_PROFILE_CONSENT_LABEL = (
    "Show my name, bio and profile links from my community profile on my vouch page, "
    "so Slack members can recognize me."
)
VOUCH_PROFILE_CONSENT_ERROR = (
    "Confirm that Slack members can see your community profile on your vouch page."
)


class AttributionRadioSelect(forms.RadioSelect):
    def id_for_label(self, id_, index=None):
        return super().id_for_label(id_, index if index is not None else "0")


class JoinRulesForm(forms.Form):
    """The method pages' one form: the community rules, and (for a vouch link) the sharing consent.

    Each dedicated join page (/community/slack/join/vouch/, /join/linkedin/)
    asks only what its method needs: the three rules boxes the first time the
    person opens a Slack request, and the consent to show the community
    profile on the vouch page. No profile fields: the profile is completed
    where every member edits it.
    """

    def __init__(
        self,
        *args,
        ask_rules: bool = True,
        ask_consent: bool = False,
        ask_attribution: bool = False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        if ask_rules:
            self.fields.update(rules_acknowledgement_fields())
        if ask_attribution:
            self.fields["heard_from"] = forms.ChoiceField(
                label="How did you hear about DataTalks.Club?",
                required=False,
                choices=Application.HeardFrom.choices,
                widget=AttributionRadioSelect(attrs={"class": "form-check-input"}),
            )
            self.fields["heard_from_other"] = forms.CharField(
                label="Other (please specify)",
                max_length=255,
                required=False,
                widget=forms.TextInput(attrs={"class": "field-input"}),
            )
        if ask_consent:
            self.fields["public_profile_consent"] = forms.BooleanField(
                label=VOUCH_PROFILE_CONSENT_LABEL,
                error_messages={"required": VOUCH_PROFILE_CONSENT_ERROR},
                widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
            )

    def clean_heard_from_other(self):
        if self.cleaned_data.get("heard_from") == Application.HeardFrom.OTHER:
            return self.cleaned_data["heard_from_other"]
        return ""


#: The existing community docs the join form's three rules boxes link to (the
#: pages under /docs/general/guidelines/; no rules are restated here).
RULES_DOCUMENTS = (
    (
        "rules_guidelines",
        "general/guidelines/",
        "community guidelines",
        "I have read and agree to follow the",
    ),
    ("rules_asking", "general/guidelines/asking-for-help/", "how to ask questions", "I have read"),
    (
        "rules_promotion",
        "general/guidelines/promotion/",
        "rules for promoting my own content",
        "I have read the",
    ),
)
RULES_FIELD_NAMES = tuple(name for name, *_ in RULES_DOCUMENTS)
RULES_DOCUMENT_PATHS = tuple(path for _, path, *_ in RULES_DOCUMENTS)


def rules_acknowledgement_fields():
    """The three mandatory checkboxes, each labelled with a link to its existing doc."""

    fields = {}
    for name, path, text, lead in RULES_DOCUMENTS:
        fields[name] = forms.BooleanField(
            label=format_html(
                '{} <a href="{}" target="_blank" rel="noopener">{}</a>',
                lead,
                reverse("docs-page", args=[path.rstrip("/")]),
                text,
            ),
            error_messages={"required": f"Confirm that you have read the {text}."},
            widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        )
        # The summary lists the message alone: the label carries a link.
        fields[name].error_only = True  # type: ignore[attr-defined]
    return fields
