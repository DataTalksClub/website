"""Single source of truth for DataTalks.Club community numbers and public newsletter links.

Exposed to every template as ``site_stats`` via ``core.context_processors.site_context``
so updating a figure here updates the homepage, ``/newsletter``, social images, and
any other template that cites it.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Current newsletter subscriber count (Dec 2026 audience reconciliation: 157,252).
NEWSLETTER_SUBSCRIBERS = "155,000+"

#: Current Slack community member count.
SLACK_MEMBERS = "100,000+"
SLACK_MEMBERS_SHORT = "100k+"

#: Public Mailchimp campaign archive of past DataTalks.Club Weekly issues.
NEWSLETTER_ARCHIVE_URL = (
    "https://us19.campaign-archive.com/home/?u=0d7822ab98152f5afc118c176&id=97178021aa"
)

#: Public web view of DataTalks.Club Weekly #301 (Nov 2, 2026), shown in the /newsletter preview.
NEWSLETTER_SAMPLE_ISSUE_URL = (
    "https://us19.campaign-archive.com/?u=0d7822ab98152f5afc118c176&id=8b5dd5ed79"
)


@dataclass(frozen=True)
class SiteStats:
    newsletter_subscribers: str = NEWSLETTER_SUBSCRIBERS
    slack_members: str = SLACK_MEMBERS
    slack_members_short: str = SLACK_MEMBERS_SHORT
    newsletter_archive_url: str = NEWSLETTER_ARCHIVE_URL
    newsletter_sample_issue_url: str = NEWSLETTER_SAMPLE_ISSUE_URL


SITE_STATS = SiteStats()
