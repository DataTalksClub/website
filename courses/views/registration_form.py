from django import forms

from core.countries import country_combobox_widget, region_for_country
from courses.genmedia_policy import CAMPAIGN_SLUG, UKRAINE_REGION_CHOICES
from courses.models.cohort import CourseRegistration
from courses.registration_questions import (
    REGISTRATION_QUESTION_KEYS,
    campaign_registration_questions,
)
from courses.views.registration_profile import (
    update_user_profile_from_registration,
    write_learner_profile,
)

ACCEPTED_NEWSLETTER_WIDGET = forms.CheckboxInput(attrs={"class": "h-4 w-4"})
EMAIL_WIDGET = forms.EmailInput(attrs={"class": "form-control"})
NAME_WIDGET = forms.TextInput(attrs={"class": "form-control"})
COMPANY_NAME_WIDGET = forms.TextInput(
    attrs={"class": "form-control", "autocomplete": "organization"}
)
COUNTRY_SELECT_WIDGET = forms.Select(attrs={"class": "form-control"})
ROLE_WIDGET = forms.Select(attrs={"class": "form-control"})
YEARS_EXPERIENCE_WIDGET = forms.Select(attrs={"class": "form-control"})
EXPERIENCE_WIDGET = forms.Textarea(
    attrs={
        "class": "form-control",
        "rows": 4,
        "placeholder": "Years of experience, relevant projects, tools you use",
    }
)
MOTIVATION_WIDGET = forms.Textarea(
    attrs={
        "class": "form-control",
        "rows": 4,
        "placeholder": "What do you want to build or learn in this course?",
    }
)
#: A text input, not ``type=url``: "linkedin.com/in/name" without a scheme is
#: accepted and the server adds it (CMP 6c71cce).
PROFILE_URL_WIDGET = forms.TextInput(
    attrs={
        "class": "form-control",
        "inputmode": "url",
        "autocapitalize": "none",
        "spellcheck": "false",
    }
)
PREREQ_WIDGET = forms.CheckboxInput(attrs={"class": "h-4 w-4"})
COMMENT_WIDGET = forms.Textarea(
    attrs={
        "class": "form-control",
        "rows": 4,
        "placeholder": "Anything you would like to add?",
    }
)
OPTIONAL_REGISTRATION_FIELDS = (
    "name",
    "company_name",
    "country",
    "role",
    "comment",
)
#: Application-style campaigns (``RegistrationCampaign.requires_approval``)
#: ask for a name, a role and experience the way Mikhail's course does:
#: limited seats, medium-advanced level, approve targeted applicants after
#: registration. Open campaigns keep the historically optional shape.
#: The Nebius email-sharing consent is offered only there and is optional;
#: other campaigns do not see that checkbox at all.
APPLICATION_REQUIRED_FIELDS = (
    "name",
    "role",
    "experience",
)


def campaign_requires_approval(campaign) -> bool:
    return bool(campaign is not None and getattr(campaign, "requires_approval", False))


def campaign_asks_application(campaign) -> bool:
    """Whether the form presents itself as a live application.

    A closed application campaign (GenMedia after the cutoff: no current
    cohort, ``requires_approval`` kept as history) only collects next-cohort
    interest, so it asks no application questions and no Nebius consent.
    """

    from courses.registration_questions import campaign_asks_application as asks

    return asks(campaign)


#: The registration columns the learner profile answers for a signed-in
#: member: copied from ``LearnerProfile`` on save, never asked again here.
PROFILE_OWNED_REGISTRATION_FIELDS = (
    "name",
    "country",
    "role",
    "company_name",
    "years_experience",
    "linkedin_url",
    "github_url",
)


#: The stored details a member is asked to confirm ("Is this still correct?")
#: when one is missing or the profile was last confirmed too long ago.
PROFILE_REVIEW_FIELDS = ("name", "country", "role")

#: What a new visitor's one form asks besides the email: the profile the
#: account will start with (company optional).
NEW_VISITOR_PROFILE_FIELDS = ("name", "country", "role", "company_name")


def configure_registration_form_fields(form, campaign=None):
    for field_name in OPTIONAL_REGISTRATION_FIELDS:
        form.fields[field_name].required = False

    if campaign_asks_application(campaign):
        for field_name in APPLICATION_REQUIRED_FIELDS:
            if field_name in form.fields:
                form.fields[field_name].required = True
    else:
        form.fields.pop("accepted_nebius_sharing", None)

    if "country" in form.fields:
        form.fields["country"].widget = country_combobox_widget()

    if "role" in form.fields:
        role_choices = [("", "Select role")]
        for role_choice in CourseRegistration.Role.choices:
            role_choices.append(role_choice)
        form.fields["role"].choices = role_choices

    if "years_experience" in form.fields:
        years_choices = [("", "Select years of experience")]
        for years_choice in CourseRegistration.YearsExperience.choices:
            years_choices.append(years_choice)
        form.fields["years_experience"].choices = years_choices


def has_authenticated_registration_user(user):
    return user is not None and user.is_authenticated


def authenticated_registration_initial_values(user):
    from courses.models.learner_profile import learner_profile_for, profile_field_default

    profile = learner_profile_for(user)
    if profile is None:
        certificate_name = profile_field_default("certificate_name")
        country = profile_field_default("country")
        registration_role = profile_field_default("registration_role")
    else:
        certificate_name = profile.certificate_name
        country = profile.country
        registration_role = profile.registration_role
    name = certificate_name or user.get_full_name() or ""
    return {
        "name": name,
        "country": country,
        "role": registration_role,
    }


def registration_role_label(role_value):
    """The human label behind a stored ``registration_role`` value.

    ``LearnerProfile.registration_role`` is a plain ``CharField`` compatibility
    projection, so it has no ``get_..._display``; a profile written before a
    choice was renamed (or by an import) can hold a value the enum no longer
    knows, and that is shown verbatim rather than hidden.
    """

    if not role_value:
        return ""
    try:
        return CourseRegistration.Role(role_value).label
    except ValueError:
        return role_value


def missing_profile_field_names(user):
    """The registration-form names of the required profile fields still empty.

    One rule with the learner-profile gate
    (``courses.services.learner_profile_gate.REQUIRED_PROFILE_FIELDS``),
    reported in this form's vocabulary (``name``, ``country``, ``role``).
    """

    if not has_authenticated_registration_user(user):
        return ()

    from courses.models.learner_profile import learner_profile_for
    from courses.services.learner_profile_gate import missing_required_fields

    form_names = {
        "certificate_name": "name",
        "country": "country",
        "registration_role": "role",
    }
    return tuple(form_names[name] for name in missing_required_fields(learner_profile_for(user)))


def authenticated_registration_identity(user):
    """The read-only identity block of the "One final step" card (§8.2).

    A value the profile does not hold stays empty here, because §8.2 renders
    exactly those as open fields above the fold instead of as a blank row.
    """

    if not has_authenticated_registration_user(user):
        return {}

    from courses.models.learner_profile import learner_profile_for

    initial_values = authenticated_registration_initial_values(user)
    profile = learner_profile_for(user)
    return {
        "name": initial_values.get("name") or "",
        "email": user.email or "",
        "country": initial_values.get("country") or "",
        "role": registration_role_label(initial_values.get("role")),
        "company": (profile.company_name if profile is not None else "") or "",
    }


def configure_authenticated_registration_user(form, user):
    """A signed-in member's card: the profile answers, the campaign asks.

    The learner-profile gate (``courses.services.learner_profile_gate``) has
    already made the profile complete before this form renders, so every
    profile-owned column leaves the form and is copied from the profile on
    save; of the per-registration questions only the ones the campaign asks
    (``campaign_registration_questions``) stay.
    """

    if not has_authenticated_registration_user(user):
        return

    form.fields["email"].initial = user.email
    form.fields["email"].disabled = True
    form.fields["email"].help_text = "Using your account email."
    configure_member_newsletter_field(form, user)

    reviewed = PROFILE_REVIEW_FIELDS if form.profile_review else ()
    for field_name in PROFILE_OWNED_REGISTRATION_FIELDS:
        if field_name not in reviewed:
            form.fields.pop(field_name, None)
    if reviewed:
        initial = authenticated_registration_initial_values(user)
        for field_name in reviewed:
            form.fields[field_name].required = True
            form.fields[field_name].initial = initial.get(field_name) or ""
        if "name" in form.fields:
            form.fields["name"].label = "Full name"
            form.fields["name"].help_text = "As it should appear on your certificate."
            form.fields["name"].widget.attrs["autocomplete"] = "name"
    pop_unasked_questions(form)


def pop_unasked_questions(form):
    asked = set(campaign_registration_questions(form.campaign))
    for field_name in REGISTRATION_QUESTION_KEYS:
        if field_name not in asked:
            form.fields.pop(field_name, None)


def configure_member_newsletter_field(form, user):
    """The newsletter box: hidden once the member decided, else per the switch.

    Owner direction 2026-12-06: a member who is already subscribed, or who
    already said no, is not asked again, and registering never changes that
    answer (``accounts.services.newsletter_consent.has_newsletter_decision``).
    For a member with no decision the box follows
    ``UNDECIDED_REGISTRATION_CONSENT_REQUIRED`` (§8.4 owner ruling: required).
    """

    from accounts.services.newsletter_consent import (
        UNDECIDED_REGISTRATION_CONSENT_REQUIRED,
        has_newsletter_decision,
    )

    if "accepted_newsletter" not in form.fields:
        return
    if has_newsletter_decision(user):
        form.fields.pop("accepted_newsletter")
        return
    form.fields["accepted_newsletter"].required = UNDECIDED_REGISTRATION_CONSENT_REQUIRED


def apply_profile_to_registration(registration, user):
    """Copy the learner profile's answers onto a new registration's columns."""

    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user)
    if profile is None:
        return
    registration.name = (profile.certificate_name or user.get_full_name() or "").strip()
    registration.country = profile.country or ""
    registration.role = profile.registration_role or ""
    registration.company_name = profile.company_name or ""
    registration.years_experience = profile.years_experience or ""
    registration.linkedin_url = profile.linkedin_url or ""
    registration.github_url = profile.github_url or ""


def registration_question_fields(form):
    """The bound per-course question fields, in render order."""

    return [form[name] for name in REGISTRATION_QUESTION_KEYS if name in form.fields]


def normalized_registration_email(email):
    raw_email = email or ""
    email_stripped = raw_email.strip()
    return email_stripped.lower()


def registration_email_taken(campaign, email_normalized):
    rows = CourseRegistration.objects.filter(
        campaign=campaign,
        email_normalized=email_normalized,
    )
    if campaign is not None and campaign.current_course_id is None:
        # A past cohort's row is reopened for the next cohort, not "taken"
        # (``courses.services.self_paced.is_stale_registration``).
        rows = rows.filter(course__isnull=True)
    return rows.exists()


def configure_next_cohort_fields(form, campaign=None):
    """The "next cohort" box and the hidden intent, only while no cohort is open.

    Owner decision 2026-12-09 (``courses.services.self_paced``): one box,
    checked by default.  ``intent`` says whether the registration starts
    self-paced or only asks to be told; a submit button named ``intent``
    (the family page's "Notify me") overrides the hidden default.
    """

    defaults = getattr(campaign, NEXT_COHORT_DEFAULTS_ATTR, _UNRESOLVED)
    if defaults is _UNRESOLVED:
        defaults = next_cohort_defaults(campaign)
    if defaults is None:
        form.fields.pop("rollover", None)
        form.fields.pop("intent", None)
        return
    label, intent = defaults
    form.fields["rollover"].label = label
    form.fields["rollover"].initial = True
    form.fields["intent"].initial = intent


#: Attribute a cached campaign row carries with its :func:`next_cohort_defaults`
#: (``courses.views.registration``'s shared campaign cache sets it on a miss).
NEXT_COHORT_DEFAULTS_ATTR = "_registration_next_cohort_defaults"
_UNRESOLVED = object()


def next_cohort_defaults(campaign) -> tuple[str, str] | None:
    """The "next cohort" box's label and the hidden intent, or ``None`` without the box.

    ``self_paced.rollover_label`` and ``self_paced.default_intent`` each
    resolve the campaign's family (a ``LIKE`` scan plus a same-slug read for a
    campaign promoting no cohort): six reads on every form built for such a
    campaign, four of the six active campaigns in production.  One family
    resolution and one read of the visible editions make it three, and the cache makes it
    none on a warm registration GET or POST.
    """

    from courses.services import self_paced

    if not self_paced.offers_next_cohort_choice(campaign):
        return None
    family = self_paced.campaign_family(campaign)
    if family is None:
        return self_paced.ROLLOVER_LABEL, self_paced.INTENT_NOTIFY
    editions = list(
        family.cohorts.filter(visible=True)
        .order_by("-year", "-id")
        .values_list("delivery_mode", "finished")
    )
    return defaults_for_editions(editions)


def defaults_for_editions(editions) -> tuple[str, str]:
    """The form uses newest-first visible editions of the bound family."""

    from courses.services import self_paced

    paced = self_paced.DeliveryMode.SELF_PACED
    label = (
        self_paced.ROLLOVER_LABEL_SELF_PACED_ONLY
        if editions and editions[0][0] == paced
        else self_paced.ROLLOVER_LABEL
    )
    intent = (
        self_paced.INTENT_SELF_PACED if (paced, False) in editions else self_paced.INTENT_NOTIFY
    )
    return label, intent


def save_registration_user_profile(user, registration, *, confirmed=False):
    """Write the registration's person fields back to the learner profile.

    ``confirmed``: the member just looked at (and maybe corrected) the stored
    name, country and role -- the "Is this still correct?" step -- so the
    profile's confirmation date is stamped too.
    """

    if not has_authenticated_registration_user(user):
        return

    from courses.services.learner_profile_gate import mark_profile_confirmed

    profile, update_fields = update_user_profile_from_registration(
        user,
        registration,
    )
    if confirmed:
        mark_profile_confirmed(profile)
        update_fields.append("profile_confirmed_at")
    write_learner_profile(user, profile, update_fields)


class RegistrationSourceRadioSelect(forms.RadioSelect):
    def id_for_label(self, id_, index=None):
        # The error summary links to the first option of the group.
        return super().id_for_label(id_, index if index is not None else "0")


class CourseRegistrationForm(forms.ModelForm):
    heard_from = forms.ChoiceField(
        label="How did you hear about this course?",
        required=False,
        choices=CourseRegistration.HeardFrom.choices,
        widget=RegistrationSourceRadioSelect(attrs={"class": "form-check-input"}),
    )
    heard_from_other = forms.CharField(
        label="Other (please specify)",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    accepted_newsletter = forms.BooleanField(
        label=("I agree to be added to the DataTalks.Club newsletter and receive course updates."),
        required=True,
        widget=ACCEPTED_NEWSLETTER_WIDGET,
    )
    experience = forms.CharField(
        label="Experience",
        required=False,
        widget=EXPERIENCE_WIDGET,
        help_text=("Your background: years of experience, relevant projects, tools you use."),
    )
    motivation = forms.CharField(
        label="Why do you want to join?",
        required=False,
        widget=MOTIVATION_WIDGET,
    )
    years_experience = forms.ChoiceField(
        label="Years of professional software or ML experience",
        required=False,
        widget=YEARS_EXPERIENCE_WIDGET,
        choices=[],
        help_text="Optional.",
    )
    linkedin_url = forms.URLField(
        label="LinkedIn profile",
        required=False,
        widget=PROFILE_URL_WIDGET,
        help_text="Optional. A link to your LinkedIn profile, like linkedin.com/in/your-name.",
    )
    github_url = forms.URLField(
        label="GitHub profile",
        required=False,
        widget=PROFILE_URL_WIDGET,
        help_text="Optional. A link to your GitHub profile, like github.com/your-name.",
    )
    prereq_python = forms.BooleanField(
        label="I am comfortable with Python",
        required=False,
        widget=PREREQ_WIDGET,
    )
    prereq_docker = forms.BooleanField(
        label="I know Docker basics",
        required=False,
        widget=PREREQ_WIDGET,
    )
    prereq_http_apis = forms.BooleanField(
        label="I have worked with HTTP APIs",
        required=False,
        widget=PREREQ_WIDGET,
    )
    prereq_cli = forms.BooleanField(
        label="I am comfortable with the command line",
        required=False,
        widget=PREREQ_WIDGET,
    )
    accepted_nebius_sharing = forms.BooleanField(
        label=(
            "Share my email with Nebius B.V. so it can send me "
            "Nebius credits after Homework 2"
        ),
        required=False,
        widget=ACCEPTED_NEWSLETTER_WIDGET,
        help_text="Optional. Only your email is shared, and only for this purpose.",
    )
    rollover = forms.BooleanField(
        label="Do you want to be enrolled in the next cohort?",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "h-4 w-4"}),
    )
    intent = forms.ChoiceField(
        required=False,
        choices=[("self_paced", "Start self-paced"), ("notify", "Notify me about the next cohort")],
        widget=forms.HiddenInput,
    )
    ukraine_region = forms.ChoiceField(
        label="Which part of Ukraine do you live in?",
        required=False,
        choices=UKRAINE_REGION_CHOICES,
        widget=forms.Select(attrs={"class": "form-control", "data-ukraine-region-input": ""}),
    )

    class Meta:
        model = CourseRegistration
        fields = [
            "email",
            "name",
            "company_name",
            "country",
            "ukraine_region",
            "role",
            "experience",
            "years_experience",
            "prereq_python",
            "prereq_docker",
            "prereq_http_apis",
            "prereq_cli",
            "linkedin_url",
            "github_url",
            "motivation",
            "comment",
            "heard_from",
            "heard_from_other",
            "accepted_newsletter",
            "accepted_nebius_sharing",
            "rollover",
        ]
        widgets = {
            "email": EMAIL_WIDGET,
            "name": NAME_WIDGET,
            "company_name": COMPANY_NAME_WIDGET,
            "country": COUNTRY_SELECT_WIDGET,
            "role": ROLE_WIDGET,
            "experience": EXPERIENCE_WIDGET,
            "linkedin_url": PROFILE_URL_WIDGET,
            "github_url": PROFILE_URL_WIDGET,
            "motivation": MOTIVATION_WIDGET,
            "comment": COMMENT_WIDGET,
        }

    def __init__(self, *args, **kwargs):
        self.campaign = kwargs.pop("campaign", None)
        self.user = kwargs.pop("user", None)
        self.profile_review = bool(kwargs.pop("profile_review", False))
        super().__init__(*args, **kwargs)
        configure_registration_form_fields(self, self.campaign)
        configure_next_cohort_fields(self, self.campaign)
        if not self.campaign or self.campaign.slug != CAMPAIGN_SLUG:
            self.fields.pop("ukraine_region", None)
        configure_authenticated_registration_user(self, self.user)

    def clean_email(self):
        if has_authenticated_registration_user(self.user):
            email = self.user.email
        else:
            email = self.cleaned_data["email"]

        email_normalized = normalized_registration_email(email)
        if has_authenticated_registration_user(self.user) and self.campaign is not None:
            # The account's own address: the request already read every row
            # owned by the account or its address (``viewer_registrations``,
            # memoized), so no second primary round trip (intake 86f46b12).
            # The (campaign, email_normalized) constraint still catches races.
            from courses.services.self_paced import is_stale_registration
            from courses.services.viewer_state import viewer_registrations

            taken = any(
                row.campaign_id == self.campaign.pk
                and row.email_normalized == email_normalized
                and not is_stale_registration(row, self.campaign)
                for row in viewer_registrations(self.user)
            )
        else:
            taken = registration_email_taken(self.campaign, email_normalized)
        if taken:
            raise forms.ValidationError("You have already registered for this course.")
        if has_authenticated_registration_user(self.user):
            # The account's own address: never re-checked for typos or MX.
            return email_normalized
        from courses.email_validation import (
            email_domain_has_mx,
            suggest_email_correction,
        )

        suggestion = suggest_email_correction(email_normalized)
        if suggestion and suggestion.lower() != email_normalized:
            raise forms.ValidationError(f"Did you mean {suggestion}?")
        mx_result = email_domain_has_mx(email_normalized)
        if mx_result is False:
            raise forms.ValidationError(
                "That email domain does not accept mail. Please check the address."
            )
        return email_normalized

    def clean_country(self):
        country = self.cleaned_data["country"]
        if not country:
            return ""
        if not region_for_country(country):
            raise forms.ValidationError("Select a valid country.")
        return country

    def _effective_country(self, cleaned_data):
        if "country" in self.fields:
            return cleaned_data.get("country", "") or ""
        from courses.models.learner_profile import learner_profile_for

        profile = learner_profile_for(self.user)
        return (profile.country if profile is not None else "") or ""

    def clean(self):
        cleaned_data = super().clean()
        if self.campaign and self.campaign.slug == CAMPAIGN_SLUG:
            if self._effective_country(cleaned_data).strip().casefold() == "ukraine":
                if not cleaned_data.get("ukraine_region"):
                    self.add_error("ukraine_region", "Select your region or oblast.")
            else:
                cleaned_data["ukraine_region"] = ""
        return cleaned_data

    def clean_heard_from_other(self):
        if self.cleaned_data.get("heard_from") == CourseRegistration.HeardFrom.OTHER:
            return self.cleaned_data["heard_from_other"]
        return ""

    def clean_accepted_newsletter(self):
        accepted_newsletter = self.cleaned_data["accepted_newsletter"]
        if self.fields["accepted_newsletter"].required and not accepted_newsletter:
            raise forms.ValidationError("This field is required.")
        return bool(accepted_newsletter)

    def clean_accepted_nebius_sharing(self):
        # Optional: an unticked box is a valid, stored "no".
        return bool(self.cleaned_data.get("accepted_nebius_sharing"))

    def save(self, commit=True, *, before_insert=None):
        """Save the registration and copy its answers to the member's profile.

        ``before_insert`` is called with the unsaved row right before its
        ``INSERT`` (the member flow stamps the confirmation token there).
        """

        registration = super().save(commit=False)
        registration.campaign = self.campaign
        registration.course = self.campaign.current_course
        if has_authenticated_registration_user(self.user):
            apply_profile_to_registration(registration, self.user)
            for field_name in PROFILE_REVIEW_FIELDS:
                if field_name in self.fields:
                    setattr(registration, field_name, self.cleaned_data.get(field_name) or "")
        registration.region = region_for_country(registration.country)
        registration.ukraine_region = self.cleaned_data.get("ukraine_region", "")
        if campaign_requires_approval(self.campaign):
            registration.status = CourseRegistration.Status.PENDING
        else:
            registration.status = CourseRegistration.Status.APPROVED
        if has_authenticated_registration_user(self.user):
            registration.user = self.user
            registration.email = self.user.email
        else:
            # clean_email() normalizes; keep the exact address the user
            # typed so the pending page shows it back verbatim.
            raw_email = ""
            if hasattr(self, "data") and self.data is not None:
                raw_email = self.data.get("email", "")
            raw_email = (raw_email or "").strip()
            if raw_email:
                registration.email = raw_email
        if commit:
            if before_insert is not None:
                before_insert(registration)
            registration.save()
            save_registration_user_profile(self.user, registration, confirmed=self.profile_review)
        return registration


class NewVisitorRegistrationForm(CourseRegistrationForm):
    """A new visitor's one form: email, profile, questions, newsletter box.

    Owner decision 2026-12-06: someone without an account registers (or
    applies) without ever filling a second form.  The form is validated here
    and never saved: its answers wait in a ``PendingCourseRegistration``
    until the emailed link is confirmed
    (``courses.services.registration_flow``).
    """

    def __init__(self, *args, **kwargs):
        kwargs["user"] = None
        kwargs.pop("profile_review", None)
        super().__init__(*args, **kwargs)
        for field_name in ("years_experience", "linkedin_url", "github_url"):
            self.fields.pop(field_name, None)
        pop_unasked_questions(self)
        for field_name in ("name", "country", "role"):
            self.fields[field_name].required = True
        self.fields["name"].label = "Full name"
        self.fields["name"].help_text = "As it should appear on your certificate."
        self.fields["company_name"].label = "Company (optional)"
        self.fields["email"].widget.attrs["autocomplete"] = "email"
        self.fields["name"].widget.attrs["autocomplete"] = "name"
        from accounts.services.newsletter_consent import UNDECIDED_REGISTRATION_CONSENT_REQUIRED

        self.fields["accepted_newsletter"].required = UNDECIDED_REGISTRATION_CONSENT_REQUIRED

    def save(self, commit=True):
        raise NotImplementedError("A new visitor's answers wait in a pending registration.")
