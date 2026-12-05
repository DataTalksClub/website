from django.core.cache import cache

from courses.leaderboard import update_leaderboard
from courses.tests.leaderboard_base import LeaderboardTestBase


class LeaderboardScoringTestCase(LeaderboardTestBase):
    def test_leaderboard(self):
        enrollments = self.create_leaderboard_fixture()

        update_leaderboard(self.course)

        self.assert_leaderboard_scores(enrollments)

    def test_leaderboard_cache_invalidation(self):
        enrollment1 = self.create_student("student1")
        enrollment2 = self.create_student("student2")
        homework = self.create_homework(1)
        self.submit_homework(homework, enrollment1, score=100)
        self.submit_homework(homework, enrollment2, score=50)

        update_leaderboard(self.course)

        cache_key = f"leaderboard:{self.course.id}"
        cache.set(cache_key, "test_value", 3600)
        cached_value = cache.get(cache_key)
        self.assertEqual(cached_value, "test_value")

        update_leaderboard(self.course)

        invalidated_value = cache.get(cache_key)
        self.assertIsNone(invalidated_value)

    def test_update_leaderboard_preserves_bonus_points(self):
        enrollment1 = self.create_student("student1")
        enrollment1.bonus_points = 8
        enrollment1.save(update_fields=["bonus_points"])
        enrollment2 = self.create_student("student2")
        enrollment2.bonus_points = 1
        enrollment2.save(update_fields=["bonus_points"])
        homework = self.create_homework(1)
        self.submit_homework(homework, enrollment1, score=7)

        update_leaderboard(self.course)

        enrollment1.refresh_from_db()
        enrollment2.refresh_from_db()
        self.assertEqual(enrollment1.total_score, 15)
        self.assertEqual(enrollment1.position_on_leaderboard, 1)
        self.assertEqual(enrollment2.total_score, 1)
        self.assertEqual(enrollment2.position_on_leaderboard, 2)
