"""The profile's X link follows the existing public-profile setting (intake 2955fb98)."""

from courses.models import Enrollment
from courses.models.learner_profile import LearnerProfile
from courses.tests.course_leaderboard_base import CourseLeaderboardViewTestBase

X_URL = "https://x.com/synthetic_lb"


class PublicProfileXLinkTests(CourseLeaderboardViewTestBase):
    def _target(self, *, public):
        target = self.create_leaderboard_enrollment("synthetic-x", 100, 1)
        LearnerProfile.objects.update_or_create(
            user=target.student,
            defaults={"about_me": "Synthetic public bio", "x_url": X_URL},
        )
        Enrollment.objects.filter(pk=target.pk).update(display_public_profile=public)
        target.refresh_from_db()
        return target

    def test_public_profile_shows_the_x_link(self):
        response = self.client.get(self.leaderboard_score_breakdown_url(self._target(public=True)))
        self.assertContains(response, f'href="{X_URL}"')
        self.assertContains(response, "Synthetic public bio")

    def test_private_profile_hides_the_x_link(self):
        response = self.client.get(self.leaderboard_score_breakdown_url(self._target(public=False)))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, X_URL)
        self.assertNotContains(response, "Synthetic public bio")
