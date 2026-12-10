"""The registered onboarding actions (issue #670): Slack, newsletter, events, courses, downloads."""

from __future__ import annotations

from ..registry import register
from .course import CourseHandler
from .download import DownloadHandler
from .event import EventHandler
from .newsletter import NewsletterHandler
from .series import SeriesHandler
from .slack import SlackHandler


def register_builtin_handlers() -> None:
    for handler in (
        SLACK_HANDLER,
        NEWSLETTER_HANDLER,
        EVENT_HANDLER,
        SERIES_HANDLER,
        COURSE_HANDLER,
        DOWNLOAD_HANDLER,
    ):
        register(handler)


SLACK_HANDLER = SlackHandler()
NEWSLETTER_HANDLER = NewsletterHandler()
EVENT_HANDLER = EventHandler()
SERIES_HANDLER = SeriesHandler()
COURSE_HANDLER = CourseHandler()
DOWNLOAD_HANDLER = DownloadHandler()
