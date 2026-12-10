"""The course rail's data for every page that draws ``courses/_shared_module_rail.html``."""

from django import template

from django.urls import reverse

from courses.services.course_rail import course_rail
from courses.services.module_homework import embedded_homework_enabled, module_homework_path
from courses.services.module_numbering import module_display_title, module_number

register = template.Library()


@register.simple_tag(takes_context=True)
def course_rail_outline(context, module):
    """Every module of the course with the reader's progress (see ``course_rail``)."""

    rail = context.get("rail")
    if rail is not None and rail.modules:
        return rail
    request = context.get("request")
    return course_rail(getattr(request, "user", None), module)


@register.filter
def minutes_label(minutes):
    """``42 min`` / ``1 h 5 min`` / ``2 h`` for a whole number of minutes."""

    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return ""
    if minutes <= 0:
        return ""
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


@register.simple_tag(takes_context=True)
def rail_homework_and_cohort(context):
    """The rail's homework row: ``homework``, ``cohort``, ``self_paced``, ``homework_url``.

    The module, lesson and module homework views pass ``rail_homework``,
    ``rail_cohort`` and ``rail_self_paced`` (a cohort-free page while no
    cohort is running: the homework is content, with no status, deadline or
    attempts).  A cohort's own homework and project pages pass their
    ``terminal_homework``/``delivery_cohort`` and are never self-paced.

    The row opens the module's own homework page on the self-paced page and
    on a course whose running cohort answers there (``embedded_homework``);
    otherwise the cohort's homework page.
    """

    homework = context.get("rail_homework") or context.get("terminal_homework")
    cohort = context.get("rail_cohort") or context.get("delivery_cohort")
    self_paced = bool(context.get("rail_self_paced"))
    course = context.get("course_family")
    module = context.get("module")
    url = ""
    if homework is not None and course is not None and module is not None:
        if self_paced or embedded_homework_enabled(course):
            url = module_homework_path(course, module)
        elif cohort is not None:
            url = reverse("cohort_homework", args=[course.slug, cohort.identifier, homework.slug])
    return {"homework": homework, "cohort": cohort, "self_paced": self_paced, "homework_url": url}


@register.filter(name="module_number")
def module_number_filter(slug, fallback=None):
    """``{{ module.slug|module_number }}``: the course's own module number.

    The slug prefix (``08-deep-learning`` -> 8), else ``fallback``; the same
    rule as ``SharedModule.number`` and the rail (see
    ``courses.services.module_numbering``), for templates that hold only a
    slug.
    """

    return module_number(str(slug or ""), fallback)


@register.filter(name="module_title")
def module_title_filter(title):
    """``{{ module.title|module_title }}``: the title without "Module N:"."""

    return module_display_title(title)
