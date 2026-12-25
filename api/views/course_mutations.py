from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_date

from api.safety import error_response, validation_error_response
from api.utils import parse_json_object
from courses.models.cohort import Cohort, Enrollment

COURSE_PATCH_FIELDS = {
    "year",
    "identifier",
    "title",
    "description",
    "start_date",
    "end_date",
    "registration_url",
    "github_repo_url",
    "social_media_hashtag",
    "min_projects_to_pass",
    "certificate_date",
    "certificate_course_name",
    "homework_problems_comments_field",
    "project_passing_score",
    "finished",
    "visible",
    "curriculum_format",
}

COURSE_DATE_FIELDS = {"start_date", "end_date", "certificate_date"}

COURSE_CREATE_DEFAULTS = (
    ("description", ""),
    ("start_date", None),
    ("end_date", None),
    ("registration_url", ""),
    ("github_repo_url", ""),
    ("social_media_hashtag", ""),
    ("min_projects_to_pass", 1),
    ("homework_problems_comments_field", False),
    ("project_passing_score", 0),
    ("finished", False),
    ("visible", True),
)


def course_create_data_from_request(request):
    data, err = parse_json_object(request)
    if err:
        return None, err

    data, err = normalize_course_data(data)
    if err:
        return None, err

    return data, None


def validated_course_from_create_data(data):
    err = missing_course_create_fields_response(data)
    if err:
        return None, err

    err = duplicate_course_slug_response(data)
    if err:
        return None, err

    course = course_from_create_data(data)
    err = course_validation_error(course)
    if err:
        return None, err

    return course, None


def course_patch_data_from_request(request):
    data, err = parse_json_object(request)
    if err:
        return None, err

    err = invalid_course_patch_field_response(data)
    if err:
        return None, err

    return normalize_course_data(data)


def apply_course_patch_data(course, data):
    for field, value in data.items():
        setattr(course, field, value)


def course_validation_error(course):
    try:
        # Cohort.save() resolves the reusable course family from the legacy
        # slug for API-created records.  Validate all supplied fields now,
        # but let that save-time relationship inference run first.
        exclude = ["course"] if course.course_id is None else None
        course.full_clean(exclude=exclude)
    except ValidationError as exc:
        return validation_error_response(exc)

    return None


def issued_year_change_response(course, data):
    """Refuse a new year once certificates exist: the year is part of their URLs."""
    if data.get("year", course.year) == course.year:
        return None
    issued = Enrollment.objects.filter(course=course).exclude(certificate_url=None)
    if not issued.exclude(certificate_url="").exists():
        return None
    return error_response(
        "The year is part of this cohort's certificate URLs and certificates are already issued",
        "year_has_certificates",
        status=409,
        details={"field": "year"},
    )


def normalize_course_data(data):
    result = data.copy()

    year = result.get("year", 2026)
    if type(year) is not int or not 2000 <= year <= 2100:
        error = error_response(
            "year must be a whole number between 2000 and 2100",
            "invalid_year",
            details={"field": "year"},
        )
        return None, error

    for field in COURSE_DATE_FIELDS:
        if field not in result:
            continue

        value = result[field]
        if value in ("", None):
            result[field] = None
            continue

        parsed = parse_date(value)
        if parsed is None:
            error = error_response(
                f"{field} must use YYYY-MM-DD format",
                "invalid_date",
                details={"field": field},
            )
            return None, error

        result[field] = parsed

    return result, None


def missing_course_create_fields(data):
    missing_fields = []
    for field in ("title", "slug"):
        if not data.get(field):
            missing_fields.append(field)
    return missing_fields


def missing_course_create_fields_response(data):
    if not missing_course_create_fields(data):
        return None

    return error_response(
        "title and slug are required",
        "missing_required_fields",
    )


def duplicate_course_slug_response(data):
    slug = data.get("slug")
    if not Cohort.objects.filter(slug=slug).exists():
        return None

    return error_response(
        f"Course with slug '{slug}' already exists",
        "course_slug_exists",
        details={"slug": slug},
    )


def course_create_values(data):
    slug = data.get("slug")
    title = data.get("title")
    values = {
        "slug": slug,
        "title": title,
    }
    if "year" in data:
        values["year"] = data["year"]
    if "identifier" in data:
        values["identifier"] = data["identifier"]
    elif "year" in data:
        values["identifier"] = str(data["year"])
    else:
        year_field = Cohort._meta.get_field("year")
        values["identifier"] = str(year_field.get_default())
    for field, default in COURSE_CREATE_DEFAULTS:
        values[field] = data.get(field, default)
    return values


def course_from_create_data(data):
    values = course_create_values(data)
    course = Cohort(**values)
    return course


def invalid_course_patch_field(data):
    for field in data:
        if field not in COURSE_PATCH_FIELDS:
            return field
    return None


def invalid_course_patch_field_response(data):
    invalid_field = invalid_course_patch_field(data)
    if invalid_field is None:
        return None

    return error_response(
        f"Cannot update field: {invalid_field}",
        "invalid_field",
        details={"field": invalid_field},
    )
