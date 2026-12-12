from typing import TYPE_CHECKING

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from . import linkedin_short_links, services, shared_links
from .models import SharedLink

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
    "profile is public. You can edit them later in Account settings."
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


# The sharing section's title and disclosure live in ``_shared_links_fields.html``.
#: The sharing fields a form adds on top of the profile's own fields.
SHARED_FIELDS = ("share_linkedin", "slack_profile_url", *shared_links.POST_FIELDS)
_SHOW_LINKEDIN = "Show my LinkedIn profile on my vouch page"
_SLACK_HELP = (
    "If you are in a Slack workspace, open your profile and copy its link, for example "
    "https://datatalks-club.slack.com/team/U0123456789. Members must be signed in to Slack "
    "to open it."
)
_POST_HELP = f"A post that shows who you are, on {shared_links.POST_NETWORKS}."


def _url_input(**attrs):
    return forms.URLInput(
        attrs={"class": "field-input", "inputmode": "url", "autocomplete": "off", **attrs}
    )


if TYPE_CHECKING:
    # ``VouchLinks`` is a mixin for form classes; for the type checker it is a form.
    class _FormBase(forms.Form):
        pass

else:

    class _FormBase:
        pass


class VouchLinks(_FormBase):
    """The request's sharing section (intake 7e1fa8d3), mixed into the two forms that ask for it.

    After ``is_valid()`` the form holds ``vouch_links``: the validated
    ``(kind, url)`` pairs the vouch page lists, in order. ``VouchLinksForm``
    (the request page's fold) declares the fields; ``SlackEntranceForm`` (the
    join form) copies in the ones its profile step does not already ask for.

    The LinkedIn profile is the account's own field, so it is never a prefill
    here: the box that puts it on the vouch page starts unticked and names the
    link it would show. Where the account has none to offer (the request page),
    the section asks for the link itself instead.
    """

    def share_section(self, profile_link="", *, linkedin_field=True):
        """Wire the section; the last step of a form's ``__init__``.

        ``linkedin_field``: the form asks for the LinkedIn profile itself (the
        join form's profile step), so the box is its LinkedIn control.
        Otherwise ``profile_link``, the profile's stored LinkedIn URL, is what
        the box offers for as long as the profile holds one.
        """
        self.profile_link = profile_link
        self.asks_linkedin = linkedin_field
        self.fields["share_linkedin"].help_text = shared_links.display(self._named_linkedin())

    def _named_linkedin(self):
        """The LinkedIn URL the box names, as this submission, or else the profile, holds it."""
        if self.asks_linkedin:
            # A field the post leaves out keeps its stored value.
            typed = (
                self.data.get("linkedin_url", self.initial.get("linkedin_url"))
                if self.is_bound
                else None
            )
            return str(
                typed if typed is not None else self.initial.get("linkedin_url") or ""
            ).strip()
        return self.profile_link

    @property
    def _box_shows_linkedin(self):
        """Whether the box (and not the URL field) is the section's LinkedIn control."""
        return self.asks_linkedin or bool(self.profile_link)

    @property
    def linkedin_control(self):
        """The section's LinkedIn control to draw: the box, or the field that asks for the link."""
        return self["share_linkedin" if self._box_shows_linkedin else "linkedin_url"]

    def _clean_link(self, name, cleaner):
        value = (self.cleaned_data.get(name) or "").strip()
        if not value:
            return ""
        try:
            return cleaner(value)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None

    def clean_slack_profile_url(self):
        return self._clean_link("slack_profile_url", shared_links.clean_slack_url)

    def clean_post_url(self):
        return self._clean_link("post_url", shared_links.clean_post_url)

    def clean_post_url_2(self):
        return self._clean_link("post_url_2", shared_links.clean_post_url)

    def clean_post_url_3(self):
        return self._clean_link("post_url_3", shared_links.clean_post_url)

    def clean(self):
        cleaned = super().clean() or {}
        entries: list[tuple[str, str]] = []

        def keep(kind, url):
            if url and (kind, url) not in entries:
                entries.append((kind, url))

        if self._box_shows_linkedin:
            if cleaned.get("share_linkedin"):
                if self.asks_linkedin:
                    # What the form's own LinkedIn field holds after this
                    # submission: the typed link, or the stored one when the
                    # post leaves the field out.
                    held = (
                        cleaned.get("linkedin_url", "")
                        if "linkedin_url" in self.data
                        else self._named_linkedin()
                    )
                else:
                    # The request page's box shows the link already shared, else the profile's.
                    held = getattr(self, "kept_linkedin", "") or self.profile_link
                try:
                    keep(SharedLink.Kind.LINKEDIN, shared_links.clean_profile_url(held or ""))
                except ValueError:
                    # Empty here, or a link the profile stored before links were
                    # validated. The field's own error already asks for a fix.
                    if "linkedin_url" not in self.errors:
                        self.add_error(
                            "share_linkedin",
                            "That LinkedIn profile URL cannot be shown. Change it, "
                            "or untick this box.",
                        )
                    cleaned["share_linkedin"] = False
        else:
            keep(SharedLink.Kind.LINKEDIN, cleaned.get("linkedin_url") or "")
        keep(SharedLink.Kind.SLACK, cleaned.get("slack_profile_url") or "")
        for name in shared_links.POST_FIELDS:
            keep(SharedLink.Kind.POST, cleaned.get(name) or "")
        self.vouch_links = tuple(entries)
        return cleaned

    @property
    def vouch_link_fields(self):
        """The section's typed links in form order: the Slack profile, then the first post."""
        return [self[name] for name in ("slack_profile_url", "post_url")]

    @property
    def more_post_fields(self):
        """The posts behind the "Add another post" disclosure."""
        return [self[name] for name in shared_links.POST_FIELDS[1:]]

    @property
    def more_posts_open(self):
        """The disclosure opens by itself when it holds a link or an error."""
        return any(field.value() or field.errors for field in self.more_post_fields)


class VouchLinksForm(VouchLinks, forms.Form):
    """The request page's "Links members see on your vouch page" form (intake 7e1fa8d3).

    The same section as the join form's, on its own: a request that is
    already waiting keeps its vouch link and changes only its links.
    """

    share_linkedin = forms.BooleanField(
        label=_SHOW_LINKEDIN,
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    linkedin_url = forms.CharField(
        label="LinkedIn profile URL (optional)",
        required=False,
        max_length=services.LINKEDIN_URL_MAX,
        help_text="Optional, for example https://www.linkedin.com/in/your-name/.",
        widget=_url_input(),
    )
    slack_profile_url = forms.CharField(
        label="Slack profile URL (optional)",
        required=False,
        max_length=shared_links.URL_MAX,
        help_text=_SLACK_HELP,
        widget=_url_input(),
    )
    post_url = forms.CharField(
        label="Public post URL (optional)",
        required=False,
        max_length=shared_links.URL_MAX,
        help_text=_POST_HELP,
        widget=_url_input(),
    )
    post_url_2 = forms.CharField(
        label="Public post URL 2 (optional)",
        required=False,
        max_length=shared_links.URL_MAX,
        widget=_url_input(),
    )
    post_url_3 = forms.CharField(
        label="Public post URL 3 (optional)",
        required=False,
        max_length=shared_links.URL_MAX,
        widget=_url_input(),
    )

    def __init__(self, *args, profile_link="", kept_linkedin="", **kwargs):
        # The request page also holds the LinkedIn evidence form, which has a
        # ``post_url`` field of its own: a prefix keeps every id on the page unique.
        kwargs.setdefault("auto_id", "vouch_links_%s")
        super().__init__(*args, **kwargs)
        # The LinkedIn link the request already shows. Ticking the box again
        # keeps that link: a profile changed since is shown only after the
        # applicant unticks and ticks the box, never silently by saving a
        # Slack or post update.
        self.kept_linkedin = kept_linkedin
        self.share_section(profile_link, linkedin_field=False)
        if kept_linkedin and profile_link:
            self.fields["share_linkedin"].help_text = shared_links.display(kept_linkedin)

    def clean_linkedin_url(self):
        # Strict, unlike the profile's own field (which passes a stored value as
        # it is): a link typed here is shown to members as it is kept.
        return self._clean_link("linkedin_url", shared_links.clean_profile_url)
