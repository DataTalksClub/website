"""Studio: the kickoff event and event series a cohort's signups join.

One form per cohort (``event_registrants.CohortSignupEvents``) and a read-only
list of the events a signup made now would be registered for.  Saving changes
future signups only.
"""

from __future__ import annotations

from community_base.events.models import Event, EventSeries
from django import forms
from django.contrib import messages
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from courses.models import Cohort
from event_registrants.signup_events import (
    SignupEventsConflict,
    cohort_link,
    linked_events,
    set_cohort_signup_events,
    upcoming_linked_events,
)
from events.lifecycle import DRAFT, UPCOMING, is_published, status_q

from .helpers import staff_required

_SELECT = forms.Select(attrs={"class": "form-control"})


class _EventChoice(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        when = timezone.localtime(obj.start_datetime).strftime("%-d %b %Y")
        state = "" if is_published(obj) else f" ({obj.get_status_display().lower()})"
        return f"#{obj.public_id} · {when} · {obj.title}{state}"


class _SeriesChoice(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.name


class SignupEventsForm(forms.Form):
    kickoff_event = _EventChoice(
        queryset=Event.objects.none(),
        required=False,
        empty_label="No kickoff event",
        widget=_SELECT,
        label="Kickoff event",
        help_text="The cohort's launch event. Only events that have not started are listed.",
    )
    event_series = _SeriesChoice(
        queryset=EventSeries.objects.none(),
        required=False,
        empty_label="No event series",
        widget=_SELECT,
        label="Event series",
        help_text="Optional. Signups join every future published event in the series.",
    )

    def __init__(self, *args, link=None, **kwargs):
        super().__init__(*args, **kwargs)
        current = Q(pk=link.kickoff_event_id) if link and link.kickoff_event_id else Q(pk__in=[])
        kickoff = self.fields["kickoff_event"]
        series = self.fields["event_series"]
        assert isinstance(kickoff, forms.ModelChoiceField)
        assert isinstance(series, forms.ModelChoiceField)
        kickoff.queryset = Event.objects.filter(
            (Q(status=DRAFT) | status_q(UPCOMING)) & Q(start_datetime__gt=timezone.now()) | current
        ).order_by("start_datetime", "pk")
        series.queryset = EventSeries.objects.order_by("name", "pk")


def _context(cohort, link, form):
    now = timezone.now()
    upcoming = upcoming_linked_events(link, now=now)
    total = len(linked_events(link))
    kickoff_id = link.kickoff_event_id if link else None
    return {
        "course": cohort,
        "link": link,
        "form": form,
        "rows": [
            {
                "event": event,
                "path": f"/events/{event.public_id}/{event.slug}" if event.public_id else "",
                "is_kickoff": event.pk == kickoff_id,
            }
            for event in upcoming
        ],
        "skipped_count": total - len(upcoming),
    }


@staff_required
def signup_events(request, course_slug):
    cohort = get_object_or_404(Cohort.objects.select_related("course"), slug=course_slug)
    link = cohort_link(cohort.pk)
    if request.method == "POST":
        form = SignupEventsForm(request.POST, link=link)
        if form.is_valid():
            try:
                set_cohort_signup_events(
                    cohort,
                    kickoff_event=form.cleaned_data["kickoff_event"],
                    event_series=form.cleaned_data["event_series"],
                    user=request.user,
                )
            except SignupEventsConflict as exc:
                form.add_error("kickoff_event", str(exc))
            else:
                messages.success(request, "Signup events saved. They apply to new signups.")
                return redirect("studio_courses_signup_events", course_slug=cohort.slug)
    else:
        initial = {}
        if link is not None:
            initial = {"kickoff_event": link.kickoff_event, "event_series": link.event_series}
        form = SignupEventsForm(initial=initial, link=link)
    return render(request, "studio_courses/signup_events.html", _context(cohort, link, form))
