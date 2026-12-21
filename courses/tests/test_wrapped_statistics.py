"""Characterization tests for calculate_wrapped_statistics.

These pin the current behaviour so the function can be refactored safely. The
numbers below are derived by hand from the fixture data created in setUp.
"""

from courses.models import (
    CourseRegistration,
    ProjectSubmission,
    RegistrationCampaign,
    Submission,
    UserWrappedStatistics,
)
from courses.wrapped_statistics.calculator import calculate_wrapped_statistics
from courses.wrapped_statistics.persistence import count_wrapped_course_registrations

from .wrapped_statistics_base import WrappedStatisticsTestBase, in_2025


class WrappedPlatformStatisticsTest(WrappedStatisticsTestBase):
    def test_registration_count_uses_signup_date_including_awaiting_cohort(self):
        campaign = RegistrationCampaign.objects.create(slug="waitlist", title="Waitlist")
        for year in (2025, 2026, 2027):
            entry = CourseRegistration.objects.create(
                campaign=campaign, email=f"learner-{year}@example.invalid", name="Learner"
            )
            CourseRegistration.objects.filter(pk=entry.pk).update(
                created_at=in_2025().replace(year=year)
            )

        self.assertEqual(
            count_wrapped_course_registrations(2026, before=in_2025().replace(year=2027)), 1
        )

    def test_community_hours_use_documented_median_times_all_submissions_from_2026(self):
        date = in_2025().replace(year=2026)
        Submission.objects.filter(student=self.alice).update(submitted_at=date)
        Submission.objects.filter(student=self.bob).update(
            submitted_at=date, time_spent_lectures=None, time_spent_homework=None
        )
        ProjectSubmission.objects.filter(student=self.alice).update(
            submitted_at=date, time_spent=15.0
        )
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.bob,
            enrollment=self.bob_enrollment,
            submitted_at=date,
            time_spent=200.0,
        )

        snapshot = calculate_wrapped_statistics(year=2026)

        # The median of 5, 15, and 100 capped hours is 15. Apply it to all
        # four submissions, including the homework with no duration.
        self.assertEqual(snapshot.total_hours, 60.0)
        self.assertEqual(
            UserWrappedStatistics.objects.get(wrapped=snapshot, user=self.alice).total_hours,
            20.0,
        )

    def test_platform_statistics(self):
        self.assertEqual(self.stats.total_participants, 2)
        self.assertEqual(self.stats.total_enrollments, 2)
        # Alice 2+3+5 = 10, Bob 1+1 = 2 -> 12 hours total
        self.assertEqual(self.stats.total_hours, 12.0)
        self.assertEqual(self.stats.total_certificates, 1)
        self.assertEqual(self.stats.total_points, 150)
        expected_course_stats = [
            {
                "title": "Wrapped Course",
                "slug": "wrapped-course",
                "course_slug": "wrapped-course",
                "cohort_year": "2026",
                "enrollment_count": 2,
            }
        ]
        self.assertEqual(self.stats.course_stats, expected_course_stats)

    def test_leaderboard(self):
        leaderboard = self.stats.leaderboard
        leaderboard_count = len(leaderboard)
        self.assertEqual(leaderboard_count, 2)
        self.assertEqual(leaderboard[0]["display_name"], "Alice")
        self.assertEqual(leaderboard[0]["rank"], 1)
        self.assertEqual(leaderboard[0]["total_score"], 100)
        self.assertEqual(leaderboard[1]["display_name"], "Bob")
        self.assertEqual(leaderboard[1]["rank"], 2)
