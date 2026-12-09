PROFILE_FIELD_NAMES = (
    "certificate_name",
    "country",
    "region",
    "registration_role",
)


def update_user_profile_from_registration(user, registration):
    from courses.models.learner_profile import LearnerProfile, ensure_learner_profile

    # The registration POST already read the member's profile for its form
    # (``learner_profile_for``); reuse that row instead of a second SELECT on
    # the primary (intake 488a5ac3).
    profile = None
    known = LearnerProfile.user.field.remote_field.is_cached(user)
    if known:
        profile = getattr(user, "learner_profile", None)
    if profile is None and known:
        # The joined read found no row (a new account): an unsaved row the
        # caller writes in one upsert with its values (intake 921b7eb3),
        # instead of SELECT, INSERT of the defaults and UPDATE.
        profile = LearnerProfile(user=user)
    elif profile is None:
        profile = ensure_learner_profile(user)
    update_fields = []
    profile_values = registration_profile_values(registration)
    for field_name, value in profile_values:
        update_user_profile_field(
            profile,
            update_fields,
            field_name,
            value,
        )
    return profile, update_fields


def registration_profile_values(registration):
    profile_values = []
    certificate_name_value = registration.name.strip()
    certificate_name = (
        "certificate_name",
        certificate_name_value,
    )
    country = ("country", registration.country)
    region = ("region", registration.region)
    registration_role = (
        "registration_role",
        registration.role,
    )
    profile_values.append(certificate_name)
    profile_values.append(country)
    profile_values.append(region)
    profile_values.append(registration_role)
    return profile_values


def update_user_profile_field(profile, update_fields, field_name, value):
    if not value or getattr(profile, field_name) == value:
        return

    setattr(profile, field_name, value)
    update_fields.append(field_name)


def write_learner_profile(user, profile, update_fields) -> None:
    """Save the registration's profile values: an UPDATE, or one upsert for a new row.

    A row the request found missing is written as ``INSERT ... ON CONFLICT
    (user_id) DO UPDATE`` of the changed fields, so a row created meanwhile
    (another tab, the welcome step) gets the same values an UPDATE would
    have written and nothing fails on the unique user.
    """

    from courses.models.learner_profile import LearnerProfile

    if not profile._state.adding:
        if update_fields:
            profile.save(update_fields=update_fields)
        return
    if update_fields:
        LearnerProfile.objects.bulk_create(
            [profile],
            update_conflicts=True,
            unique_fields=["user"],
            update_fields=list(dict.fromkeys(update_fields)),
        )
    else:
        LearnerProfile.objects.bulk_create([profile], ignore_conflicts=True)
    if profile.pk is None:
        # The backend returned no id (a conflict it ignored): read the row.
        profile = LearnerProfile.objects.get(user=user)
    profile._state.adding = False
    LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
