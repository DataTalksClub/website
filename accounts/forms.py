import copy

from allauth.account import forms as allauth_forms
from allauth.core import context as allauth_context
from django import forms
from django.conf import settings

from accounts.development_owner import is_exact_development_owner
from accounts.models import User
from accounts.profile_links import clean_x_url
from accounts.services.timezones import build_timezone_options, is_valid_timezone
from core.countries import (
    COUNTRY_CHOICES,
    country_combobox_widget,
    region_for_country,
)

# ``country``/``registration_role`` are accounts-owned compatibility
# projections of values the courses domain defines: the country list and the
# role vocabulary both live in ``courses``, and course registration is the
# surface that writes them back.  Onboarding must therefore offer exactly the
# same choices, or it would store a country registration then rejects and a
# role that renders as its raw stored value.  Importing them here follows the
# precedent already set by ``accounts/views/account_settings.py``, which reads
# ``courses.models.Enrollment`` for the same reason.
from courses.models.cohort import CourseRegistration
from courses.models.learner_profile import (
    YEARS_EXPERIENCE_CHOICES,
    LearnerProfile,
    ensure_learner_profile,
    learner_profile_for,
    profile_field_default,
)
from courses.services.learner_profile_gate import (
    REQUIRED_PROFILE_FIELDS,
    mark_profile_confirmed,
    missing_required_fields,
)


def _account_for_email(email: str):
    """The one active account that owns ``email``, by the normalized key.

    allauth's own lookup (``filter_users_by_email``) compares the stored
    ``User.email`` exactly, and imported accounts keep the case they were
    created with, so a lowercase address would miss them.  The durable
    backend's normalized lookup is the site's single answer to "whose address
    is this"; two matches count as none.
    """

    from accounts.backends import DurableAccountBackend

    candidates = DurableAccountBackend()._email_candidates(email)
    return candidates[0] if len(candidates) == 1 else None


class SiteLoginForm(allauth_forms.LoginForm):
    """allauth's email + password login, with the development owner exempt.

    The development owner is provisioned by an operator command with an
    address the operator chose, never through a mailed link, so the
    mandatory-verification stage would only lock that account out of the
    development hosts (where Relay is in dry-run).  The exemption reaches the
    exact development owner only, and only where
    ``DEVELOPMENT_OWNER_LOGIN_ENABLED`` lets staff use a password at all.
    """

    def _login_with_password(self, request, redirect_url, credentials):
        if settings.DEVELOPMENT_OWNER_LOGIN_ENABLED and is_exact_development_owner(
            self._login.user
        ):
            self._login.email_verification = "none"
        return super()._login_with_password(request, redirect_url, credentials)


PASSWORD_HELP = "At least 10 characters. Not a common or all-numeric password."


class _QuietPasswordFieldsMixin:
    """One short password hint instead of the validators' four-line list.

    The labels name the fields, so allauth's placeholders that repeat them are
    dropped.  The validators themselves are unchanged and still explain a
    refusal in the field's error.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs.pop("placeholder", None)
            if name in {"password1", "password"} and "password2" in self.fields:
                field.help_text = PASSWORD_HELP
            elif name == "password2":
                field.label = "Repeat the password"


class SiteSetPasswordForm(_QuietPasswordFieldsMixin, allauth_forms.SetPasswordForm):
    pass


class SiteChangePasswordForm(_QuietPasswordFieldsMixin, allauth_forms.ChangePasswordForm):
    pass


class SiteResetPasswordKeyForm(_QuietPasswordFieldsMixin, allauth_forms.ResetPasswordKeyForm):
    pass


class SiteSignupForm(_QuietPasswordFieldsMixin, allauth_forms.SignupForm):
    """Signup with normalized email matching and a name for survey certificates."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from accounts.services.code_signup_profile import (
            PROFILE_FIELD_NAMES,
            is_code_join_signup,
        )
        from surveys import respondents

        request = allauth_context.request
        self.code_signup_profile = False
        if is_code_join_signup(request):
            # The Slack code-first join's signup: the community profile rides
            # the account credentials, one field set borrowed from the shared
            # profile editor and required the way that editor requires it.
            # The gate is the explicit next to the join-code page plus the
            # valid pending intent this session carries; any other signup
            # (a survey claim, a plain signup) sees no profile fields at all.
            self.code_signup_profile = True
            self.fields.update(
                {
                    name: copy.deepcopy(field)
                    for name, field in CodeSignupProfileFields.base_fields.items()
                }
            )
            self.order_fields(["email", "password1", "password2", *PROFILE_FIELD_NAMES])
        if respondents.certificate_claim_response(request) is None:
            return
        if respondents.profile_full_name(getattr(request, "user", None)):
            return
        self.fields["survey_certificate_name"] = forms.CharField(
            label="Name",
            max_length=respondents.MAX_CERTIFICATE_NAME,
            widget=forms.TextInput(attrs={"autocomplete": "name"}),
        )
        self.order_fields(["survey_certificate_name"])

    def save(self, request):
        from allauth.account.adapter import get_adapter
        from allauth.account.models import EmailAddress

        from accounts.auth import _resolve_account_mail_meta
        from accounts.services.timezones import browser_timezone_name

        email = self.cleaned_data.get("email")
        if self.account_already_exists:
            raise ValueError(email)
        adapter = get_adapter()
        user = adapter.new_user(request)
        mail_meta = (
            "account-verify-email",
            *_resolve_account_mail_meta("account-verify-email", category="account", to=email or ""),
        )
        adapter.save_user(request, user, self, commit=False)
        if not user.preferred_timezone and request is not None:
            user.preferred_timezone = browser_timezone_name(request)
        user.save()
        self.custom_signup(request, user)
        if email:
            stashed = adapter.unstash_verified_email(request)
            normalized_email = email.lower()
            is_verified = bool(
                (stashed and stashed.lower() == normalized_email)
                or adapter.is_email_verified(request, normalized_email)
            )
            address = EmailAddress.objects.create(
                user=user,
                email=normalized_email,
                verified=is_verified,
                primary=True,
            )
            EmailAddress.objects.fill_cache_for_user(user, [address])
            if not is_verified:
                user._dtc_signup_email_address = address  # type: ignore[attr-defined]
                user._dtc_mail_meta = mail_meta  # type: ignore[attr-defined]
        name = " ".join(self.cleaned_data.get("survey_certificate_name", "").split())
        if name:
            profile = ensure_learner_profile(user)
            if not profile.certificate_name:
                profile.certificate_name = name
                profile.save(update_fields=["certificate_name"])
        if self.code_signup_profile:
            # The asked community profile, written to the account's one
            # LearnerProfile row before any mail leaves (the confirmation
            # email is sent by the caller, after this save returns).
            from accounts.services.code_signup_profile import save_signup_profile

            save_signup_profile(user, self.cleaned_data)
        return user

    def validate_unique_email(self, value):
        from allauth.account import app_settings as account_settings
        from allauth.account.adapter import get_adapter

        from accounts.auth import _email_claimed_for_signup
        from accounts.identity_values import normalize_account_email
        from core.db_router import replica_reads

        adapter = get_adapter()
        normalized = normalize_account_email(value)
        if normalized is None:
            return super().validate_unique_email(value)
        with replica_reads():
            exists = _email_claimed_for_signup(normalized)
        if exists:
            if not account_settings.PREVENT_ENUMERATION:
                raise adapter.validation_error("email_taken")
            self.account_already_exists = True
        else:
            self.account_already_exists = False
        return adapter.validate_unique_email(value)


class SiteResetPasswordForm(allauth_forms.ResetPasswordForm):
    """Reset request that finds imported, mixed-case addresses too.

    Accounts without a password (social-only, or created by the one-click
    event registration) get the same link: following it is how such an
    account chooses its first password without signing in first.
    """

    def clean_email(self):
        from allauth.account import app_settings as account_settings
        from allauth.account.adapter import get_adapter

        from accounts.auth import _find_active_users_for_password_reset
        from core.db_router import replica_reads

        email = self.cleaned_data["email"].lower()
        email = get_adapter().clean_email(email)
        with replica_reads():
            self.users = _find_active_users_for_password_reset(email)
        if not self.users and not account_settings.PREVENT_ENUMERATION:
            raise get_adapter().validation_error("unknown_email")
        return self.cleaned_data["email"]

    def save(self, request, **kwargs):
        from allauth.account import app_settings as account_settings
        from allauth.account.adapter import get_adapter
        from allauth.account.app_settings import LoginMethod
        from allauth.account.internal.flows.signup import send_unknown_account_mail
        from allauth.account.utils import user_pk_to_url_str, user_username

        from core.db_router import replica_reads

        if account_settings.PASSWORD_RESET_BY_CODE_ENABLED:
            return super().save(request, **kwargs)
        email = self.cleaned_data["email"]
        if not self.users:
            send_unknown_account_mail(request, email)
            return email
        adapter = get_adapter()
        token_generator = kwargs.get("token_generator", allauth_forms.default_token_generator)
        with replica_reads():
            prepared = [
                (
                    user,
                    (
                        token_generator or account_settings.PASSWORD_RESET_TOKEN_GENERATOR()
                    ).make_token(user),
                )
                for user in self.users
            ]
        for user, temp_key in prepared:
            uid = user_pk_to_url_str(user)
            key = f"{uid}-{temp_key}"
            url = adapter.get_reset_password_from_key_url(key)
            context = {
                "user": user,
                "password_reset_url": url,
                "uid": uid,
                "key": temp_key,
                "request": request,
            }
            if LoginMethod.USERNAME in account_settings.LOGIN_METHODS:
                context["username"] = user_username(user)
            adapter.send_password_reset_mail(user, email, context)
        return email


PREFERRED_TIMEZONE_WIDGET = forms.Select(attrs={"class": "form-control"})
CERTIFICATE_NAME_WIDGET = forms.TextInput(
    attrs={
        "class": "form-control",
        "placeholder": "Your name for certificates",
    }
)
# The registration form's own country combobox (spec §7.3 names it for the
# onboarding page); its attributes are defined once in ``core.countries``.
COUNTRY_COMBOBOX_WIDGET = country_combobox_widget()
REGISTRATION_ROLE_SELECT_WIDGET = forms.Select(attrs={"class": "form-control"})
YEARS_EXPERIENCE_SELECT_WIDGET = forms.Select(attrs={"class": "form-control"})
COMPANY_NAME_WIDGET = forms.TextInput(
    attrs={"class": "form-control", "autocomplete": "organization"}
)
REGISTRATION_ROLE_CHOICES = [("", "Select role"), *CourseRegistration.Role.choices]
GITHUB_URL_WIDGET = forms.TextInput(attrs={"class": "form-control"})
LINKEDIN_URL_WIDGET = forms.TextInput(attrs={"class": "form-control"})
PERSONAL_WEBSITE_URL_WIDGET = forms.TextInput(attrs={"class": "form-control"})
X_URL_WIDGET = forms.TextInput(
    attrs={"class": "form-control", "placeholder": "https://x.com/your_handle"}
)
ABOUT_ME_WIDGET = forms.Textarea(
    attrs={
        "class": "form-control",
        "rows": 3,
        "style": "height: 100px;",
    }
)
DARK_MODE_WIDGET = forms.CheckboxInput(attrs={"class": "h-4 w-4"})


class XProfileURLField(forms.CharField):
    """The X profile URL field: one shared validator, one canonical stored form.

    ``clean`` runs the site's one X-profile rule (``accounts.profile_links
    .clean_x_url``): only ``https://x.com/<handle>`` links pass, and what is
    stored is that canonical form.  Carrying the rule on the *field* keeps
    it intact wherever the field object travels -- including the deep copy
    the code-first signup injects into allauth's signup form, where a form
    ``clean_x_url`` method would never run.
    """

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return ""
        try:
            return clean_x_url(value)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None


class CodeSignupProfileFields(forms.Form):
    """The community-profile fields the Slack code-first signup asks on its form.

    The same ``LearnerProfile`` fields the shared profile editor owns,
    declared here only so the signup form can borrow them (a deep copy per
    open signup): the community name and the short bio required -- the pair
    the site's own profile step requires.  The public profile links are not
    asked on this path; the shared profile editor keeps them.  Nothing here
    is a second profile: the values are written to the one row the shared
    editor writes (``code_signup_profile.save_signup_profile``).
    """

    certificate_name = forms.CharField(
        label="Name",
        max_length=255,
        help_text="Shown to other members, with your posts and requests.",
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "name"}),
    )
    about_me = forms.CharField(
        label="Short bio",
        max_length=2000,
        help_text="What you do, or what you want to learn or discuss in the community.",
        widget=ABOUT_ME_WIDGET,
        error_messages={"required": "Add a short bio."},
    )


# The account-level profile fields moved to ``courses.LearnerProfile``
# (plan D3.1).  The settings form spans both models -- ``preferred_timezone``
# stays on the user row -- so the moved fields are declared form fields that
# load from and write back to the profile row, keeping one form and one
# template for the page.
PROFILE_FORM_FIELDS = (
    "certificate_name",
    "country",
    "registration_role",
    "company_name",
    "years_experience",
    "github_url",
    "linkedin_url",
    "personal_website_url",
    "x_url",
    "about_me",
    "dark_mode",
)


# ``core.countries`` builds ``COUNTRY_CHOICES`` once at import from
# ``ordered_countries()``; the snapshot below is that same order without
# rebuilding and re-sorting ~250 names on every form and every settings GET.
# The list is static per deploy (it comes from ``countries.txt``), so the
# snapshot has exactly core's own staleness.
_ORDERED_COUNTRIES = tuple(value for value, _label in COUNTRY_CHOICES)
_COUNTRY_BY_LOWER = {country.lower(): country for country in _ORDERED_COUNTRIES}


def cached_ordered_countries() -> list[str]:
    """The registration country list, without rebuilding it per caller."""

    return list(_ORDERED_COUNTRIES)


def _known_country(value: str) -> str:
    """The registration list's spelling of ``value``, or "" if it has none."""

    value = (value or "").strip()
    if region_for_country(value):
        return value
    return _COUNTRY_BY_LOWER.get(value.lower(), "")


class AccountSettingsForm(forms.ModelForm):
    preferred_timezone = forms.ChoiceField(
        required=False,
        choices=[],
        widget=PREFERRED_TIMEZONE_WIDGET,
    )
    certificate_name = forms.CharField(
        required=False,
        max_length=255,
        label="Name",
        help_text="Used for certificates across your course enrollments.",
        widget=CERTIFICATE_NAME_WIDGET,
    )
    # Country and role offer the course registration form's own choices: the
    # country combobox over ``ordered_countries()`` and the role select over
    # ``CourseRegistration.Role``, so a stored value shows as its label.
    country = forms.CharField(
        required=False,
        max_length=100,
        label="Country",
        help_text="Used to prefill course registration forms.",
        widget=country_combobox_widget(),
    )
    registration_role = forms.ChoiceField(
        required=False,
        label="Role",
        help_text="Used to prefill course registration forms.",
        choices=REGISTRATION_ROLE_CHOICES,
        widget=REGISTRATION_ROLE_SELECT_WIDGET,
    )
    company_name = forms.CharField(
        required=False,
        max_length=255,
        label="Company",
        help_text="Optional. Leave empty if you are a student or not employed.",
        widget=COMPANY_NAME_WIDGET,
    )
    years_experience = forms.ChoiceField(
        required=False,
        label="Years of professional experience",
        choices=[("", "Select years of experience"), *YEARS_EXPERIENCE_CHOICES],
        widget=YEARS_EXPERIENCE_SELECT_WIDGET,
    )
    github_url = forms.URLField(
        required=False,
        label="GitHub URL",
        widget=GITHUB_URL_WIDGET,
    )
    linkedin_url = forms.URLField(
        required=False,
        label="LinkedIn URL",
        widget=LINKEDIN_URL_WIDGET,
    )
    personal_website_url = forms.URLField(
        required=False,
        label="Website URL",
        widget=PERSONAL_WEBSITE_URL_WIDGET,
    )
    x_url = forms.CharField(
        required=False,
        max_length=200,
        label="X profile URL",
        widget=X_URL_WIDGET,
    )
    about_me = forms.CharField(
        required=False,
        label="About me",
        widget=ABOUT_ME_WIDGET,
    )
    dark_mode = forms.BooleanField(
        required=False,
        label="Use dark mode",
        widget=DARK_MODE_WIDGET,
    )
    newsletter = forms.BooleanField(
        required=False,
        label="Course and community emails, including the weekly newsletter",
        widget=DARK_MODE_WIDGET,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from accounts.services.newsletter_consent import STATE_OFF, newsletter_state

        self.newsletter_state = newsletter_state(self.instance)
        self.fields["newsletter"].initial = self.newsletter_state != STATE_OFF
        timezone_choices = [("", "UTC until your browser timezone is detected")]
        for option in build_timezone_options():
            timezone_choice = (option.value, option.label)
            timezone_choices.append(timezone_choice)
        self.fields["preferred_timezone"].choices = timezone_choices
        profile = learner_profile_for(self.instance)
        for field_name in PROFILE_FORM_FIELDS:
            value = (
                getattr(profile, field_name)
                if profile is not None
                else profile_field_default(field_name)
            )
            self.fields[field_name].initial = value
        self._prepare_role_and_country()

    def _prepare_role_and_country(self):
        """Show a stored role and country as the option they already are.

        A role stored as its label ("Data Engineer") selects that option; one
        no option knows (an import, a renamed choice) stays selectable as
        itself rather than silently blanking on the next save.  A country is
        matched to the registration list case-insensitively.
        """

        role = self.fields["registration_role"].initial or ""
        known_roles = {value for value, _label in REGISTRATION_ROLE_CHOICES}
        roles_by_label = {label.lower(): value for value, label in REGISTRATION_ROLE_CHOICES}
        if role and role not in known_roles:
            role = roles_by_label.get(role.strip().lower(), role)
            self.fields["registration_role"].initial = role
        if role and role not in known_roles:
            self.fields["registration_role"].choices = [
                *REGISTRATION_ROLE_CHOICES,
                (role, role),
            ]
        country = self.fields["country"].initial or ""
        self.fields["country"].initial = _known_country(country) or country

    def clean_country(self):
        # Registration's rule, so settings cannot store a country registration
        # then rejects -- except an unchanged stored value, which must not
        # block saving the rest of the form.
        country = (self.cleaned_data.get("country") or "").strip()
        if not country:
            return ""
        known = _known_country(country)
        if known:
            return known
        if country == (self.fields["country"].initial or ""):
            return country
        raise forms.ValidationError("Select a valid country.")

    def clean_x_url(self):
        value = (self.cleaned_data.get("x_url") or "").strip()
        if not value or value == (self.fields["x_url"].initial or ""):
            # An unchanged stored value never blocks saving the rest.
            return value
        try:
            return clean_x_url(value)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from None

    def clean_preferred_timezone(self):
        timezone_name = self.cleaned_data.get("preferred_timezone", "")
        if timezone_name and not is_valid_timezone(timezone_name):
            raise forms.ValidationError("Choose a valid timezone.")
        return timezone_name

    def save(self, commit=True):
        # ``super().save(commit=commit)`` would write the whole user row,
        # which triggers the accounts_ext identity sync (a transaction with
        # its own SELECT + UPDATE) even though the email never changes here.
        # Saving only ``preferred_timezone`` -- and only when it changed --
        # skips that sync entirely (the receiver ignores partial saves
        # without ``email``), saving three primary statements.
        user = super().save(commit=False)
        if commit and "preferred_timezone" in self.changed_data:
            user.save(update_fields=["preferred_timezone"])
        # ``get_user`` already joined the profile row, so reuse it instead of
        # another SELECT; only a row-less bulk-seeded account pays for
        # ``ensure_learner_profile``'s lookup, and only when committing.
        profile = learner_profile_for(user)
        if profile is None and commit:
            profile = ensure_learner_profile(user)
        elif profile is None:
            from courses.models.learner_profile import LearnerProfile

            profile = LearnerProfile(user=user)
        for field_name in PROFILE_FORM_FIELDS:
            if field_name == "x_url" and field_name not in self.data:
                # A post from an older page without the X field keeps it.
                continue
            setattr(profile, field_name, self.cleaned_data.get(field_name))
        # Region is derived from the country, as onboarding and registration do.
        if "country" in self.changed_data:
            profile.region = region_for_country(profile.country or "")
        # Saving a complete profile here confirms it as current, exactly as
        # the onboarding form does; an incomplete one stays unconfirmed so
        # registration still asks for the missing fields.
        if not missing_required_fields(profile):
            mark_profile_confirmed(profile)
        if commit:
            # A full ``profile.save()`` always fires the leaderboard's
            # post_save rescan (a DISTINCT enrollment read) even when the
            # certificate name did not change; limit the UPDATE like
            # ``AboutYouForm`` does so that read is skipped.
            update_fields = set(self.changed_data) & set(PROFILE_FORM_FIELDS)
            if "country" in update_fields:
                update_fields.add("region")
            update_fields.add("profile_confirmed_at")
            profile.save(update_fields=sorted(update_fields))
            self._save_newsletter(user)
        return user

    def _save_newsletter(self, user) -> None:
        """Unsubscribe at once; turning emails back on goes through the double opt-in."""

        from accounts.services.newsletter_consent import (
            ACCOUNT_SETTINGS_SOURCE,
            STATE_OFF,
            record_signup_email_choice,
            unsubscribe,
        )

        wanted = bool(self.cleaned_data.get("newsletter"))
        if not wanted and self.newsletter_state != STATE_OFF:
            unsubscribe(user)
        elif wanted and self.newsletter_state == STATE_OFF:
            record_signup_email_choice(user, subscribe=True, source=ACCOUNT_SETTINGS_SOURCE)

    class Meta:
        model = User
        fields = ["preferred_timezone"]
        labels = {
            "preferred_timezone": "Timezone",
        }
        help_texts = {
            "preferred_timezone": (
                "Used to render deadlines and notification emails. We detect "
                "your browser timezone automatically, and you can override it."
            ),
        }


class AboutYouForm(forms.ModelForm):
    """The slim ``/accounts/welcome/`` onboarding form (signed-in-home spec §7.3).

    Owns the person-level fields, not the settings page: three core fields
    (certificate name, country, role) plus a folded-by-default set of links
    and a bio.  Every field saves if present; nothing here is required, so the
    page is safely skippable and trivially resumable.  The fields live on the
    account's ``LearnerProfile`` row (plan D3.1), so the form binds to that
    row's instance.
    """

    # Declared rather than left to ``Meta``, so it carries the registration role
    # vocabulary; a declared field takes its own label, not ``Meta.labels``.
    registration_role = forms.ChoiceField(
        label="Role",
        required=False,
        choices=REGISTRATION_ROLE_CHOICES,
        widget=REGISTRATION_ROLE_SELECT_WIDGET,
    )

    class Meta:
        model = LearnerProfile
        fields = [
            "certificate_name",
            "country",
            "registration_role",
            "company_name",
            "years_experience",
            "github_url",
            "linkedin_url",
            "personal_website_url",
            "about_me",
        ]
        labels = {
            "certificate_name": "Name",
            "country": "Country",
            "registration_role": "Role",
            "company_name": "Company",
            "years_experience": "Years of professional experience",
            "github_url": "GitHub URL",
            "linkedin_url": "LinkedIn URL",
            "personal_website_url": "Website URL",
            "about_me": "About me",
        }
        help_texts = {
            "certificate_name": ("Used on your certificates, across all your course enrollments."),
            "country": "Used for course registration and regional statistics.",
            "company_name": "Optional. Leave empty if you are a student or not employed.",
        }
        widgets = {
            "certificate_name": CERTIFICATE_NAME_WIDGET,
            "country": COUNTRY_COMBOBOX_WIDGET,
            "company_name": COMPANY_NAME_WIDGET,
            "years_experience": YEARS_EXPERIENCE_SELECT_WIDGET,
            "github_url": GITHUB_URL_WIDGET,
            "linkedin_url": LINKEDIN_URL_WIDGET,
            "personal_website_url": PERSONAL_WEBSITE_URL_WIDGET,
            "about_me": ABOUT_ME_WIDGET,
        }

    newsletter = forms.BooleanField(
        required=True,
        initial=False,
        error_messages={
            "required": "Please agree to receive course and community emails to continue.",
        },
        label=(
            "Send me emails about courses, events, and the DataTalks.Club "
            "weekly newsletter (you can unsubscribe anytime)."
        ),
    )

    #: The course-only fields the Slack vouch return does not ask for: a vouch
    #: link needs the person's bio, not their course details.  The community
    #: name stays required either way: it identifies the person to members.
    VOUCH_OPTIONAL_COURSE_FIELDS = ("country", "registration_role")

    def __init__(
        self,
        *args,
        ask_newsletter=False,
        course_fields_required=True,
        require_bio=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        # The signup-onboarding email consent: asked only on that step
        # (accounts/services/newsletter_consent.py).
        if not ask_newsletter:
            self.fields.pop("newsletter")
        # The learner-profile gate's required set: registration cannot go
        # ahead without these, so the form that completes the profile asks
        # for them.  Everything else saves if present.
        required = set(REQUIRED_PROFILE_FIELDS)
        if not course_fields_required:
            required -= set(self.VOUCH_OPTIONAL_COURSE_FIELDS)
        if require_bio:
            required.add("about_me")
        for field_name in self.fields:
            self.fields[field_name].required = field_name in required
        if "newsletter" in self.fields:
            self.fields["newsletter"].required = True
            self.fields["newsletter"].initial = False
        self.fields["years_experience"].choices = [
            ("", "Select years of experience"),
            *YEARS_EXPERIENCE_CHOICES,
        ]
        # A role stored before a choice was renamed (or by an import) must not
        # silently disappear from the select the person is looking at.
        stored_role = self.initial.get("registration_role") or ""
        known_roles = {value for value, _label in REGISTRATION_ROLE_CHOICES}
        if stored_role and stored_role not in known_roles:
            self.fields["registration_role"].choices = [
                *REGISTRATION_ROLE_CHOICES,
                (stored_role, stored_role),
            ]

    def clean_country(self):
        # The same rule course registration applies, so onboarding cannot store
        # a country that registration would then reject.
        country = self.cleaned_data.get("country") or ""
        if not country:
            return ""
        if not region_for_country(country):
            raise forms.ValidationError("Select a valid country.")
        return country

    def save(self, commit=True):
        # Region is derived, never asked (spec §7.5), exactly as the
        # registration write-back derives it — so a profile completed through
        # onboarding and a profile completed through registration hold the same
        # record rather than one with a country and no region.
        self.instance.region = region_for_country(self.instance.country or "")
        # Saving the whole profile is a confirmation that it is current.
        mark_profile_confirmed(self.instance)
        if commit and self.instance.pk is not None:
            # Update only what the form changed (plus the derived region and
            # the confirmation stamp): the leaderboard's post_save rescan of
            # the member's public courses runs only when the certificate name
            # may have changed, so an edit that leaves the name alone skips
            # that read.
            update_fields = set(self.changed_data) & set(self.Meta.fields)
            if "country" in update_fields:
                update_fields.add("region")
            update_fields.add("profile_confirmed_at")
            self.instance.save(update_fields=sorted(update_fields))
            return self.instance
        return super().save(commit=commit)


def about_you_country_options():
    """The combobox's option list, in the order the registration form uses."""

    return cached_ordered_countries()
