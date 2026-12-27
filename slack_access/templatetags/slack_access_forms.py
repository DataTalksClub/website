"""Fast, accessible form-field rendering for private Slack access pages.

Renders standard input/textarea/checkbox ``BoundField`` rows directly in Python
instead of invoking Django's per-widget template engine 9+ times per page render,
preserving the exact accessibility attributes (``aria-describedby``,
``aria-invalid``, ``aria-errormessage``) and markup of ``_field.html``.
"""

from __future__ import annotations

from django import forms, template
from django.forms.boundfield import BoundField
from django.forms.utils import flatatt
from django.utils.html import conditional_escape, format_html
from django.utils.safestring import SafeString, mark_safe

from core.templatetags.accessibility import field_error_id, field_help_id

register = template.Library()

_REQUIRED_MARKUP = (
    '<span class="a11y-required" aria-hidden="true">*</span><span class="sr-only">(required)</span>'
)
_INLINE_REQUIRED_MARKUP = "&nbsp;" + _REQUIRED_MARKUP


def _render_widget(field: BoundField) -> SafeString:
    widget = field.field.widget
    described_by: list[str] = []
    if field.help_text:
        described_by.append(field_help_id(field))
    if field.errors:
        described_by.append(field_error_id(field))
    existing = widget.attrs.get("aria-describedby", "")
    if existing:
        described_by.extend(str(existing).split())

    a11y_attrs: dict[str, str | bool] = {}
    if described_by:
        a11y_attrs["aria-describedby"] = " ".join(dict.fromkeys(described_by))
    if field.errors:
        a11y_attrs["aria-invalid"] = "true"
        a11y_attrs["aria-errormessage"] = field_error_id(field)

    if isinstance(widget, forms.Textarea):
        attrs = field.build_widget_attrs(dict(widget.attrs), widget)
        if field.auto_id and "id" not in attrs:
            attrs["id"] = field.auto_id
        attrs.update(a11y_attrs)
        attrs["name"] = field.html_name
        val = widget.format_value(field.value())
        return format_html(
            "<textarea{}>{}</textarea>", flatatt(attrs), val if val is not None else ""
        )

    if isinstance(widget, forms.CheckboxInput):
        attrs = field.build_widget_attrs(dict(widget.attrs), widget)
        if field.auto_id and "id" not in attrs:
            attrs["id"] = field.auto_id
        attrs.update(a11y_attrs)
        attrs["type"] = "checkbox"
        attrs["name"] = field.html_name
        if widget.check_test(field.value()):
            attrs["checked"] = True
        return format_html("<input{}>", flatatt(attrs))

    if isinstance(widget, forms.widgets.Input):
        attrs = field.build_widget_attrs(dict(widget.attrs), widget)
        if field.auto_id and "id" not in attrs:
            attrs["id"] = field.auto_id
        attrs.update(a11y_attrs)
        attrs["type"] = widget.input_type
        attrs["name"] = field.html_name
        val = widget.format_value(field.value())
        if val is not None and val != "":
            attrs["value"] = val
        return format_html("<input{}>", flatatt(attrs))

    return mark_safe(field.as_widget(attrs=a11y_attrs))


@register.simple_tag
def render_slack_fields(
    form: forms.BaseForm, inline_checkbox: bool = False, *, omit_attribution: bool = False
) -> SafeString:
    """Render all fields of ``form`` with deterministic help and error markup."""
    parts: list[str] = []
    for field in form:
        if omit_attribution and field.name in {"heard_from", "heard_from_other"}:
            continue
        widget = field.field.widget
        is_checkbox = getattr(widget, "input_type", None) == "checkbox"
        id_for_label = conditional_escape(field.id_for_label)
        label_html = conditional_escape(field.label)
        widget_html = _render_widget(field)

        parts.append('<div class="field">')
        if is_checkbox:
            parts.append('<div class="form-check">')
            parts.append(widget_html)
            if inline_checkbox:
                req = _INLINE_REQUIRED_MARKUP if field.field.required else ""
                parts.append(
                    f'<label class="form-check-label" for="{id_for_label}">'
                    f"<span>{label_html}{req}</span></label>"
                )
            else:
                req = f" {_REQUIRED_MARKUP}" if field.field.required else ""
                parts.append(
                    f'<label class="form-check-label" for="{id_for_label}">'
                    f"{label_html}{req}</label>"
                )
            parts.append("</div>")
        else:
            req = f" {_REQUIRED_MARKUP}" if field.field.required else ""
            parts.append(
                f'<label class="field-label" for="{id_for_label}">{label_html}{req}</label>'
            )
            parts.append(widget_html)

        if field.help_text:
            help_id = conditional_escape(field_help_id(field))
            parts.append(
                f'<p id="{help_id}" class="a11y-help">{conditional_escape(field.help_text)}</p>'
            )
        if field.errors:
            error_id = conditional_escape(field_error_id(field))
            joined = conditional_escape(" ".join(str(e) for e in field.errors))
            parts.append(
                f'<p id="{error_id}" class="a11y-error">'
                f'<span class="sr-only">Error:</span> {joined}</p>'
            )
        parts.append("</div>")
    return mark_safe("".join(parts))
