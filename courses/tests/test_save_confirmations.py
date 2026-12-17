"""A save says so on the page the learner lands on (audit 2026-12-17, bug 10).

The leaderboard profile switch, a leaderboard flag report and the course
profile save each redirect; the page they redirect to draws the flash message
through the shared ``core/_messages.html`` partial, so it no longer surfaces on
some later page.
"""

from django.urls import reverse

from courses.models import LeaderboardComplaint
from courses.tests.course_leaderboard_base import (
    CourseLeaderboardViewTestBase,
    credentials,
)
from test_support.learner_profile import give_confirmed_learner_profile

STATUS_CALLOUT = '<div class="callout callout-info flash-message" role="status">'


class LeaderboardConfirmationTests(CourseLeaderboardViewTestBase):
    def toggle_url(self):
        return reverse(
            "cohort_leaderboard_toggle_public_profile",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )

    def test_profile_switch_from_the_leaderboard_confirms_on_the_leaderboard(self):
        self.client.login(**credentials)

        response = self.client.post(
            self.toggle_url(),
            {"display_public_profile": "true", "next": self.leaderboard_url()},
            follow=True,
        )

        self.assertEqual(response.redirect_chain[-1][0], self.leaderboard_url())
        self.assertContains(response, STATUS_CALLOUT)
        self.assertContains(response, "Your account profile is now shown on the leaderboard.")
        # Shown once: the next page does not repeat it.
        again = self.client.get(self.leaderboard_url())
        self.assertNotContains(again, "Your account profile is now shown on the leaderboard.")

    def test_profile_switch_from_the_record_confirms_on_the_record(self):
        self.client.login(**credentials)

        response = self.client.post(
            self.toggle_url(), {"display_public_profile": "false"}, follow=True
        )

        self.assertEqual(
            response.redirect_chain[-1][0], self.leaderboard_score_breakdown_url()
        )
        self.assertContains(response, STATUS_CALLOUT)
        self.assertContains(response, "Your leaderboard record is back to anonymous.")

    def test_flag_report_confirms_on_the_flagged_record(self):
        target = self.create_leaderboard_enrollment("e1", 100, 1)
        self.client.login(**credentials)

        response = self.client.post(
            self.leaderboard_complaint_url(target),
            {
                "issue_type": LeaderboardComplaint.IssueType.HOMEWORK,
                "description": "Homework score looks incorrect.",
            },
            follow=True,
        )

        self.assertEqual(
            response.redirect_chain[-1][0], self.leaderboard_score_breakdown_url(target)
        )
        self.assertContains(response, STATUS_CALLOUT)
        self.assertContains(
            response, "Thanks. The course team will review this leaderboard record."
        )

    def test_anonymous_leaderboard_pages_draw_no_message_markup(self):
        for url in (self.leaderboard_url(), self.leaderboard_score_breakdown_url()):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'flash-message"')


class CourseProfileSaveConfirmationTests(CourseLeaderboardViewTestBase):
    def enrollment_url(self):
        return reverse(
            "cohort_enrollment",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )

    def payload(self):
        return {"display_name": "New Leaderboard Name", "certificate_name": "Cert Name"}

    def test_saving_an_existing_course_profile_returns_to_the_form_and_confirms(self):
        self.client.login(**credentials)

        response = self.client.post(self.enrollment_url(), self.payload(), follow=True)

        self.assertEqual(response.redirect_chain[-1][0], self.enrollment_url())
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.display_name, "New Leaderboard Name")
        self.assertContains(response, STATUS_CALLOUT)
        self.assertContains(response, "Your course profile is saved.")

    def test_first_save_that_joins_the_cohort_still_lands_on_the_cohort_page(self):
        self.enrollment.delete()
        give_confirmed_learner_profile(self.user)
        self.client.login(**credentials)

        response = self.client.post(self.enrollment_url(), self.payload())

        self.assertRedirects(
            response,
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.course.course.slug,
                    "cohort_identifier": self.course.identifier,
                },
            ),
            fetch_redirect_response=False,
        )

    def test_page_does_not_send_the_certificate_name_to_account_settings(self):
        """The certificate name is an editable field on this page (audit bug 11)."""
        self.client.login(**credentials)

        response = self.client.get(self.enrollment_url())

        self.assertContains(response, 'name="certificate_name"')
        self.assertNotContains(response, "Certificate name is managed in account settings")
