from django.test import SimpleTestCase

from courses.templatetags.leaderboard_rows import leaderboard_rows


class LeaderboardRowsTests(SimpleTestCase):
    def test_escaped_rows_and_viewer_marker(self):
        rows = [
            {
                "id": 13,
                "position_on_leaderboard": 1234,
                "display_name": "<script>alert(1)</script>",
                "total_score": 23,
                "breakdown_url": "/a?b=1&c=2",
                "passed_projects": [{"title": 'a" <b>', "star_class": "leaderboard-passed-2"}],
            }
        ]
        own = leaderboard_rows(rows, 13, None)
        self.assertIn("1,234", own)
        self.assertIn("leaderboard-row-you", own)
        self.assertIn('href="/a?b=1&amp;c=2"', own)
        self.assertIn("&lt;script&gt;", own)
        self.assertIn('title="Passed a&quot; &lt;b&gt;"', own)
        self.assertNotIn("<script>", own)
        self.assertNotIn("leaderboard-row-you", leaderboard_rows(rows, None, None))
