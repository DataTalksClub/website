"""The cohort page's "Your first steps" list for a learner in the cohort.

The setup steps a registrant used to see once, on the registration done
state, live where the learner comes back to: the cohort page (owner feedback
2026-12-06).  Three steps -- join Slack, subscribe on YouTube, tell people --
drawn with the member home's Getting started checklist rows.  A step is done
once the learner is a Slack member, or once they mark it;
the list hides itself when every step is done or when it is dismissed.  The
marks are the account's ``home_dismissals`` keys, so Slack done on the member
home is Slack done here.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from accounts.home_dismissals import (
    CHECKLIST_SKIP_SLACK,
    CHECKLIST_SLACK_DONE,
    COURSE_SETUP_DISMISSED,
    COURSE_SETUP_SHARE_DONE,
    COURSE_SETUP_YOUTUBE_DONE,
)
from courses.share_links import X_SHARE_LABEL, course_share_text, x_share_url

YOUTUBE_CHANNEL_URL = "https://www.youtube.com/c/DataTalksClub"


def is_slack_member(user) -> bool:
    """Whether the account is a present, unbanned Slack workspace member.

    Read through the account's ``slack_membership`` relation, so ``courses``
    keeps no import of the ``slack_access`` app.
    """

    membership = getattr(user, "slack_membership", None)
    return bool(membership and membership.present and membership.banned_at is None)


@dataclass(frozen=True)
class SetupStep:
    key: str
    title: str
    description: str
    action_label: str
    action_url: str
    complete: bool
    done_key: str
    external: bool = True


def cohort_course_url(cohort) -> str:
    """The cohort page's public, canonical URL: the link a share post carries."""

    path = reverse("cohort", args=[cohort.course.slug, cohort.identifier])
    return f"{settings.CANONICAL_ORIGIN}{path}"


def cohort_setup_steps(user, cohort, *, share_url: str = "") -> list[SetupStep]:
    """The three steps for ``user`` in ``cohort``; ``share_url`` defaults to the cohort page."""

    dismissals = user.home_dismissals or {}
    slack_done = bool(
        dismissals.get(CHECKLIST_SLACK_DONE)
        or dismissals.get(CHECKLIST_SKIP_SLACK)
        or is_slack_member(user)
    )
    share_text = course_share_text(
        course_title=cohort.course.title if cohort.course_id else cohort.title,
        course_url=share_url or cohort_course_url(cohort),
        start_date=cohort.start_date,
        today=timezone.localdate(),
    )
    return [
        SetupStep(
            key="slack",
            title="Join the DataTalks.Club Slack",
            description="Where course questions get asked and answered.",
            action_label="Join Slack",
            action_url=reverse("slack"),
            complete=slack_done,
            done_key=CHECKLIST_SLACK_DONE,
            external=False,
        ),
        SetupStep(
            key="youtube",
            title="Subscribe on YouTube",
            description="Course videos and live streams land there first.",
            action_label="Subscribe",
            action_url=YOUTUBE_CHANNEL_URL,
            complete=bool(dismissals.get(COURSE_SETUP_YOUTUBE_DONE)),
            done_key=COURSE_SETUP_YOUTUBE_DONE,
        ),
        SetupStep(
            key="share",
            title="Tell people you're in",
            description="Learning in public keeps you going, and brings friends along.",
            action_label=X_SHARE_LABEL,
            action_url=x_share_url(share_text),
            complete=bool(dismissals.get(COURSE_SETUP_SHARE_DONE)),
            done_key=COURSE_SETUP_SHARE_DONE,
        ),
    ]


def cohort_setup_context(user, cohort, *, is_learner: bool, invite_link=None) -> dict:
    """``cohort_setup`` for the template: the steps, or nothing to draw.

    Only a signed-in learner in the cohort (enrolled or registered) gets the
    list; it is gone once dismissed or once every step is done.
    """

    if not getattr(user, "is_authenticated", False) or not is_learner:
        return {"cohort_setup": None}
    if (user.home_dismissals or {}).get(COURSE_SETUP_DISMISSED):
        return {"cohort_setup": None}
    share_url = invite_link.url if invite_link is not None else ""
    steps = cohort_setup_steps(user, cohort, share_url=share_url)
    if all(step.complete for step in steps):
        return {"cohort_setup": None}
    done_count = sum(1 for step in steps if step.complete)
    return {
        "cohort_setup": {
            "steps": steps,
            "done_count": done_count,
            "total": len(steps),
            "done_percent": round(100 * done_count / len(steps)),
            "dismiss_key": COURSE_SETUP_DISMISSED,
        }
    }
