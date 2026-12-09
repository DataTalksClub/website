from django import template

from courses.views.site_project_gallery import gallery_path

register = template.Library()


@register.simple_tag
def cohort_projects_url(cohort) -> str:
    """The gallery filtered to one cohort: /courses/projects?course=<course>&cohort=<id>."""

    return gallery_path(cohort=cohort)


@register.simple_tag
def family_projects_url(family) -> str:
    """The gallery filtered to one course: /courses/projects?course=<course>."""

    return gallery_path(family)
