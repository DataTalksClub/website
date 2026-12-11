"""Staff service that adds or edits one site-wide testimonial (``courses.Testimonial``).

The homepage's "What people say" band and the tour read published
``homepage``/``tour`` rows from the database.  The Django admin that used to
edit them is gone, so this is the write path the management API and Studio
share: one testimonial per call, keyed on its placement and the person's name.
A replay with equal values writes nothing, so a repeated call is safe.

Course-family testimonials are out of scope on purpose: this capability edits
only the two site-wide placements.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max

from courses.models import Testimonial, TestimonialPlacement

SITE_PLACEMENTS = (TestimonialPlacement.HOMEPAGE.value, TestimonialPlacement.TOUR.value)

#: Editable text fields; ``name`` and ``placement`` form the key.
TEXT_FIELDS = (
    "attribution",
    "quote",
    "source_url",
    "portrait_asset_key",
    "role_before",
    "role_after",
    "elapsed",
)
WRITABLE_FIELDS = ("placement", "name", *TEXT_FIELDS, "position", "published")


class TestimonialAdminError(Exception):
    """Domain error mapped to HTTP status codes by the adapters."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _state(row: Testimonial) -> dict[str, Any]:
    return {
        "id": row.pk,
        "placement": row.placement,
        "name": row.name,
        **{field: getattr(row, field) for field in TEXT_FIELDS},
        "position": row.position,
        "published": row.published,
    }


def _wanted(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    unknown = sorted(set(payload) - set(WRITABLE_FIELDS))
    if unknown:
        raise TestimonialAdminError(
            400, "unknown_fields", f"Unknown field(s): {', '.join(unknown)}."
        )
    placement = str(payload.get("placement") or TestimonialPlacement.HOMEPAGE.value).strip()
    if placement not in SITE_PLACEMENTS:
        raise TestimonialAdminError(
            400, "invalid_placement", "placement must be 'homepage' or 'tour'."
        )
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise TestimonialAdminError(400, "invalid_name", "name is required.")
    values: dict[str, Any] = {}
    for field in TEXT_FIELDS:
        if field in payload:
            value = payload[field]
            if not isinstance(value, str):
                raise TestimonialAdminError(400, "invalid_field", f"{field} must be a string.")
            values[field] = value.strip()
    if "position" in payload:
        position = payload["position"]
        if isinstance(position, bool) or not isinstance(position, int) or position < 0:
            raise TestimonialAdminError(
                400, "invalid_position", "position must be a non-negative integer."
            )
        values["position"] = position
    if "published" in payload:
        if not isinstance(payload["published"], bool):
            raise TestimonialAdminError(400, "invalid_published", "published must be a boolean.")
        values["published"] = payload["published"]
    return placement, name.strip(), values


def set_site_testimonial(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Create or update the site-wide testimonial for ``payload["name"]``.

    A new row needs a ``quote``; it is published unless ``published`` is
    false and, without a ``position``, lands after every existing row in its
    placement.  An existing row keeps every field the payload leaves out.
    """

    del context
    placement, name, values = _wanted(payload)
    with transaction.atomic():
        matches = list(
            Testimonial.objects.filter(
                placement=placement, name=name, course__isnull=True
            ).order_by("id")[:2]
        )
        if len(matches) > 1:
            raise TestimonialAdminError(
                409,
                "ambiguous_name",
                "More than one testimonial in this placement has that name.",
            )
        created = not matches
        if created:
            if not values.get("quote"):
                raise TestimonialAdminError(400, "invalid_quote", "quote is required.")
            row = Testimonial(placement=placement, name=name, published=True)
            if "position" not in values:
                last = Testimonial.objects.filter(placement=placement).aggregate(
                    last=Max("position")
                )["last"]
                values["position"] = 0 if last is None else last + 1
        else:
            row = matches[0]
        changed = created or any(getattr(row, key) != value for key, value in values.items())
        if not changed:
            return {"testimonial": _state(row), "created": False, "changed": False}
        for key, value in values.items():
            setattr(row, key, value)
        try:
            row.full_clean()
        except ValidationError as error:
            fields = ", ".join(sorted(error.message_dict))
            raise TestimonialAdminError(
                400, "invalid_testimonial", f"Invalid field(s): {fields}."
            ) from error
        row.save()
    return {"testimonial": _state(row), "created": created, "changed": True}
