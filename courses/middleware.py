"""Remember the cohort a signed-in learner is browsing on a path-only family.

For a family in the cohort-param pilot (``settings.COHORT_PATH_ONLY_COURSES``)
the cohort lives only in the URL path.  Any ``/courses/<family>/<cohort>/...``
visit records that cohort as the learner's session cohort, so the cohort-free
module and lesson pages they open next resolve the same delivery without a
``?cohort=`` query (see ``courses.services.course_context``).
"""

from __future__ import annotations

from courses.views.shared_course import remember_path_cohort


class CohortPathContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        course_slug = view_kwargs.get("course_slug")
        identifier = view_kwargs.get("cohort_identifier")
        if isinstance(course_slug, str) and isinstance(identifier, str):
            remember_path_cohort(request, course_slug, identifier)
        return None
