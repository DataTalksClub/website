import re
from urllib.parse import quote, urlsplit

from django import template
from django.template.defaultfilters import stringfilter
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import escape
from django.utils.html import urlize as urlize_impl
from django.utils.safestring import mark_safe

from accounts.services.timezones import (
    format_user_datetime,
    format_user_deadline,
    format_user_timezone,
)
from courses.services.deadline_availability import (
    homework_submission_timing,
    project_review_timing,
    project_submission_timing,
)

register = template.Library()


INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


@register.filter
def registration_role_label(value):
    """Show a registration role's label; the breakdowns group by its stored key."""

    from courses.models.cohort import CourseRegistration

    return dict(CourseRegistration.Role.choices).get(value, value)


@register.filter(is_safe=True)
@stringfilter
def inline_code(value):
    """Render backtick-delimited inline code spans safely as `<code class="inline-code">`.

    Escapes the entire string first so arbitrary HTML in question text or
    option labels is never interpreted, then wraps `` `...` `` spans in
    ``<code class="inline-code">``.
    """
    escaped = escape(value)
    return mark_safe(INLINE_CODE_RE.sub(r'<code class="inline-code">\1</code>', escaped))


@register.filter(is_safe=True, needs_autoescape=True)
@stringfilter
def urlize_target_blank(value, limit=30, autoescape=None):
    trim_url_limit = int(limit)
    urlized_value = urlize_impl(
        value,
        trim_url_limit=trim_url_limit,
        nofollow=True,
        autoescape=autoescape,
    )
    target_blank_value = urlized_value.replace("<a", '<a target="_blank"')
    return mark_safe(target_blank_value)


@register.simple_tag(takes_context=True)
def login_next_url(context):
    """The login URL that returns the visitor to the page they are on."""

    login_url = reverse("login")
    request = context.get("request")
    if request is None:
        return login_url
    return f"{login_url}?next={quote(request.get_full_path(), safe='/')}"


@register.filter
def user_datetime(value, user):
    return format_user_datetime(value, user)


@register.filter
def user_date_short(value, user):
    """Render a deadline as the compact "Sep 22" the module rows show beside a title.

    The full deadline is always rendered too, by ``user_datetime``; this is the same
    instant in the same timezone, written short enough to sit on one summary row.
    """
    return format_user_datetime(value, user, fmt="%b %-d")


@register.filter
def user_deadline(value, user):
    return format_user_deadline(value, user)


@register.filter
def user_calendar_deadline(value, user):
    return format_user_deadline(value, user, fmt="%a %-d %b %Y")


@register.simple_tag(takes_context=True)
def deadline(
    context,
    due=None,
    label="",
    *,
    stamp_class="",
    countdown=False,
    done=False,
    inline=False,
    past_tone="",
    note=False,
    note_class="",
    part="",
    date_only=False,
):
    """Draw one deadline line with the shared ``courses/_deadline.html`` partial.

    ``{% deadline homework.due_date "Due" countdown=True %}`` writes the date in
    the schedule form, in the viewer's timezone, with the live countdown; the
    partial documents every option.  ``part="note"`` and ``part="note_line"``
    write only the timezone note and take no date.
    """

    return render_to_string(
        "courses/_deadline.html",
        {
            "request": context.get("request"),
            "due": due,
            "label": label,
            "stamp_class": stamp_class,
            "countdown": countdown,
            "done": done,
            "inline": inline,
            "past_tone": past_tone,
            "note": note,
            "note_class": note_class,
            "part": part,
            "date_only": date_only,
        },
    )


@register.simple_tag(takes_context=True, name="homework_submission_timing")
def homework_timing_tag(context, homework):
    return homework_submission_timing(homework, request=context.get("request"))


@register.simple_tag(takes_context=True, name="project_review_timing")
def project_review_timing_tag(context, project):
    return project_review_timing(project, request=context.get("request"))


@register.simple_tag(takes_context=True, name="project_submission_timing")
def project_submission_timing_tag(context, project):
    return project_submission_timing(project, request=context.get("request"))


@register.filter
def user_timezone(value, user):
    """The timezone a ``user_deadline`` is shown in: "GMT+01:00 Europe/Berlin"."""
    return format_user_timezone(value, user)


@register.filter
def is_question_answered(answer):
    """Whether a rendered ``question_answers`` entry already carries an answer.

    A pure rendering concern for the homework progress rail/disc: it only
    reads the shape `courses.views.homework_answers` already builds -- an
    ``options`` list with per-option ``is_selected`` for MC/CB questions, or
    a ``text`` value for FF/FL ones -- so the initial disc/progress state on
    a GET request matches what was actually saved, without waiting on the
    client-side script that keeps it live afterwards.
    """
    if not isinstance(answer, dict):
        return False
    options = answer.get("options")
    if options is not None:
        return any(option.get("is_selected") for option in options)
    text = answer.get("text")
    return bool(text and text.strip())


@register.filter
def thousands(value):
    """Render an integer with comma thousands separators ("8009" -> "8,009")."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return value


LINK_LABEL_MAX_LENGTH = 48


@register.filter
def link_label(url):
    """A readable label for a pasted link: host and path, shortened.

    "https://www.linkedin.com/posts/jane_mlzoomcamp-activity-7123/" reads
    "linkedin.com/posts/jane_mlzoomcamp-activity-7123"; a path longer than
    the label keeps its start and ends in an ellipsis. The full address
    stays in the link's href.
    """
    text = str(url or "").strip()
    parsed = urlsplit(text)
    if not parsed.netloc:
        label = text
    else:
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        label = host + parsed.path.rstrip("/")
    if len(label) > LINK_LABEL_MAX_LENGTH:
        label = label[: LINK_LABEL_MAX_LENGTH - 1].rstrip() + "…"
    return label


@register.filter
def certificate_page(certificate_url: str) -> str:
    """The public certificate page (with the share panel) for a certificate file URL.

    Falls back to the file URL itself for a certificate URL of another shape.
    """
    from courses.certificate_pages import certificate_page_path

    return certificate_page_path(certificate_url or "") or (certificate_url or "")


@register.simple_tag(takes_context=True)
def can_operate_cohort(context, cohort) -> bool:
    """Whether the current viewer has Studio operator access to ``cohort``."""
    if not context.get("can_access_course_studio"):
        return False
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is None:
        return False
    from accounts.course_operator_scope import can_operate_cohort as _can_operate_cohort

    return _can_operate_cohort(user, cohort)
