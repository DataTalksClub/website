from django import template

from courses.views.site_project_gallery import gallery_path

register = template.Library()


@register.simple_tag
def cohort_projects_url(cohort) -> str:
    """The course gallery filtered to one cohort: /courses/<course>/projects?year=<id>."""

    return gallery_path(cohort=cohort)


@register.simple_tag
def family_projects_url(family) -> str:
    """The course's canonical gallery path, /courses/<course>/projects."""

    return gallery_path(family)
