from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from courses.tests.homework_submission_validation_base import (
    HomeworkSubmissionValidationBase,
)

# One state notice per state, in the learner's own voice.  A signed-in student
# is told what still works; a signed-out visitor is told why to log in.  Neither
# repeats the retired "The deadline has passed, but this homework is still open"
# heading that used to sit beside a second callout saying the same thing.
SIGNED_IN_NOTICE = "Still accepting late submissions."
SIGNED_OUT_NOTICE = "Log in to submit — late submissions are still accepted."
RETIRED_NOTICE = "The deadline has passed, but this homework is still open"
HELPER_BEFORE = "You can save partial answers and update them until the deadline"
HELPER_AFTER = "You can still save and update your answers until this homework is closed"


class HomeworkDeadlinePassedNoticeTests(HomeworkSubmissionValidationBase):
    def pass_deadline(self):
        self.homework.due_date = timezone.now() - timezone.timedelta(days=2)
        self.homework.save(update_fields=["due_date"])

    def test_open_homework_past_deadline_shows_notice(self):
        self.pass_deadline()
        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertContains(response, SIGNED_IN_NOTICE)
        self.assertContains(
            response,
            "Your latest saved version will be scored when the homework closes.",
        )
        self.assertNotContains(response, RETIRED_NOTICE)
        # The hero's live countdown already says the deadline passed.
        self.assertNotContains(response, "The deadline has passed")

    def test_managed_homework_shows_the_grace_cutoff_and_the_closed_time(self):
        due = datetime(2026, 12, 21, 23, 59, tzinfo=UTC)
        closing = due + timedelta(hours=12)
        self.homework.due_date = due
        self.homework.save(update_fields=["due_date"])
        page_path = f"{self.homework_url()}?homework_view=classic"
        with override_settings(
            COMMUNITY_BASE={
                **settings.COMMUNITY_BASE,
                "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
            }
        ):
            with patch("django.utils.timezone.now", return_value=closing - timedelta(minutes=1)):
                anonymous = self.client.get(page_path)
                self.assertContains(anonymous, "Late submissions are accepted until <time")
                self.assertContains(anonymous, ">Tue 22 Dec 2026, 11:59 GMT+00:00</time>")
                self.client.login(**self.credentials())
                signed_in = self.client.get(page_path)
                self.assertContains(signed_in, "Late submissions are accepted until <time")

            with patch("django.utils.timezone.now", return_value=closing):
                response = self.client.get(page_path)
                self.assertContains(response, "Closed <time")
                self.assertContains(response, ">Tue 22 Dec 2026, 11:59 GMT+00:00</time>")
                self.assertNotContains(response, "Late submissions are accepted until")

    def test_open_homework_before_deadline_hides_notice(self):
        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertNotContains(response, SIGNED_IN_NOTICE)
        self.assertNotContains(response, SIGNED_OUT_NOTICE)
        self.assertNotContains(response, RETIRED_NOTICE)

    def test_signed_in_open_homework_before_deadline_states_nothing(self):
        """The ordinary path is quiet: an enabled form needs no announcement."""

        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertContains(response, '<div class="homework-state-notices">')
        self.assertNotContains(response, 'class="callout callout-')

    def test_closed_homework_past_deadline_hides_notice(self):
        self.pass_deadline()
        self.close_homework()
        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertNotContains(response, SIGNED_IN_NOTICE)
        self.assertNotContains(response, SIGNED_OUT_NOTICE)
        self.assertNotContains(response, RETIRED_NOTICE)

    def test_notice_shown_to_anonymous_visitor(self):
        self.pass_deadline()

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertContains(response, SIGNED_OUT_NOTICE)
        self.assertContains(response, "Log in to submit")
        self.assertNotContains(response, RETIRED_NOTICE)

    def test_helper_text_past_deadline_does_not_mention_the_deadline(self):
        self.pass_deadline()
        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertContains(response, HELPER_AFTER)
        self.assertNotContains(response, HELPER_BEFORE)

    def test_helper_text_before_deadline_mentions_the_deadline(self):
        self.client.login(**self.credentials())

        response = self.client.get(f"{self.homework_url()}?homework_view=classic")

        self.assertContains(response, HELPER_BEFORE)
        self.assertNotContains(response, HELPER_AFTER)

    def credentials(self):
        return dict(username="test@test.com", password="12345")

    def test_anonymous_login_link_returns_to_the_homework(self):
        from urllib.parse import quote

        from django.urls import reverse

        self.pass_deadline()
        page_path = f"{self.homework_url()}?homework_view=classic"

        response = self.client.get(page_path)

        self.assertContains(
            response, f'href="{reverse("login")}?next={quote(page_path, safe="/")}"'
        )
