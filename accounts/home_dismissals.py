"""The allowlisted keys ``User.home_dismissals`` may hold.

Owned by ``accounts`` because ``home_dismissals`` is an accounts field and the
dismiss endpoint (``accounts/views/home_dismissals.py``) must validate against
this list without importing the courses app.  ``courses/services/member_home.py``
imports these constants (``courses`` already depends on ``accounts`` elsewhere,
e.g. ``courses/models/cohort.py``), rather than the reverse, per
``_docs/architecture/app-boundaries.md``.
"""

from __future__ import annotations

CHECKLIST_SKIP_COURSE = "getting_started_skip_course"
CHECKLIST_SKIP_SLACK = "getting_started_skip_slack"
CHECKLIST_SKIP_PROFILE = "getting_started_skip_profile"
CHECKLIST_DISMISSED = "getting_started_checklist"
# Slack has no "done" key: it is done when the member is in Slack or has asked
# to join (courses.views.cohort_setup.has_joined_or_requested_slack), never on
# the click of a link (owner 2026-12-09).  An old "getting_started_slack_done"
# value left on an account is ignored.
# The cohort page's "Your first steps" list (courses/views/cohort_setup.py).  Its
# Slack "Mark done" writes the checklist's skip key, so it counts on both surfaces.
COURSE_SETUP_YOUTUBE_DONE = "course_setup_youtube_done"
COURSE_SETUP_SHARE_DONE = "course_setup_share_done"
COURSE_SETUP_DISMISSED = "course_setup_dismissed"

# The allowlist is the list of dismissals the product can actually make, not a
# wish list: every key here has a control behind it.  Spec §9's `profile_nudge`
# is deliberately absent — the nudge belongs to internal event sign-up, which
# does not exist yet (`events/current_registration.py` imports counts from
# external providers), and an endpoint that accepts a key no surface writes and
# no template reads is a dismissal nobody can make.  It comes back with the
# nudge that owns it.
HOME_DISMISSAL_KEYS = frozenset(
    {
        CHECKLIST_SKIP_COURSE,
        CHECKLIST_SKIP_SLACK,
        CHECKLIST_SKIP_PROFILE,
        CHECKLIST_DISMISSED,
        COURSE_SETUP_YOUTUBE_DONE,
        COURSE_SETUP_SHARE_DONE,
        COURSE_SETUP_DISMISSED,
    }
)
