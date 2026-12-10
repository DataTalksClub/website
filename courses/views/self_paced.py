"""The self-paced learner's controls (``courses.services.self_paced``).

* ``self_paced_stay_view`` -- the rollover email's "Stay self-paced" link.  A
  GET only shows the page (mail scanners follow links); the button does it.
* ``self_paced_rollover_view`` -- the "Your courses" toggle: keep or drop the
  move into the next cohort, or leave the cohort the rollover put you in.
* ``continue_self_paced_view`` -- the finished card's one-click "Continue
  self-paced and join the next cohort".
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from courses.models.cohort import Cohort, CourseRegistration
from courses.services import self_paced
from courses.services.viewer_state import viewer_registrations


def _next_url(request: HttpRequest, default: str = "/") -> str:
    target = request.POST.get("next") or ""
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return default


def self_paced_stay_view(request: HttpRequest, token: str) -> HttpResponse:
    registration = self_paced.registration_for_opt_out(token)
    if registration is None:
        return render(request, "courses/self_paced_stay.html", {"outcome": "invalid"}, status=404)
    family = self_paced.campaign_family(registration.campaign)
    context = {
        "registration": registration,
        "course_title": family.title if family is not None else registration.campaign.title,
        "cohort": registration.course,
    }
    if registration.course_id is None and not registration.rollover:
        return render(request, "courses/self_paced_stay.html", {**context, "outcome": "done"})
    if request.method != "POST":
        return render(request, "courses/self_paced_stay.html", {**context, "outcome": "ready"})
    try:
        self_paced.stay_self_paced(registration)
    except self_paced.StaySelfPacedRefused:
        return render(request, "courses/self_paced_stay.html", {**context, "outcome": "has_work"})
    return render(request, "courses/self_paced_stay.html", {**context, "outcome": "done"})


def _own_registration(request: HttpRequest, registration_id: int) -> CourseRegistration:
    for row in viewer_registrations(request.user):
        if row.pk == registration_id:
            return row
    raise Http404


@login_required
@require_POST
def self_paced_rollover_view(request: HttpRequest, registration_id: int) -> HttpResponse:
    registration = _own_registration(request, registration_id)
    action = request.POST.get("action", "")
    if action == "stay":
        try:
            self_paced.stay_self_paced(registration)
        except self_paced.StaySelfPacedRefused:
            pass
    elif action in {"on", "off"}:
        self_paced.set_rollover(registration, action == "on")
    return redirect(_next_url(request))


@login_required
@require_POST
def continue_self_paced_view(request: HttpRequest, cohort_id: int) -> HttpResponse:
    cohort = get_object_or_404(Cohort.objects.select_related("course"), pk=cohort_id)
    registration = self_paced.continue_self_paced(request.user, cohort)
    if registration is None:
        return redirect(_next_url(request))
    enrollment = self_paced.self_paced_enrollment(registration)
    start = (
        self_paced.first_module_url(enrollment.course.course, enrollment.course)
        if enrollment is not None
        else ""
    )
    return redirect(start or _next_url(request))
