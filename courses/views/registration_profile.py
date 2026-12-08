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
    if LearnerProfile.user.field.remote_field.is_cached(user):
        profile = getattr(user, "learner_profile", None)
    if profile is None:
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
