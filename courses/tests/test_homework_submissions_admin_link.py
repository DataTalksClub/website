from courses.tests.homework_submissions_base import (
    HomeworkSubmissionsViewTestBase,
    credentials,
)


class HomeworkSubmissionsAdminLinkTest(HomeworkSubmissionsViewTestBase):
    def test_admin_link_visible_to_staff(self):
        self.login_admin()
        url = self.homework_url()

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        # The operator's corner pill (`core/_studio_corner_link.html`).
        admin_url = self.studio_courses_homework_submissions_url()
        self.assertIn(
            f'<a class="studio-corner-link interactive-lift" href="{admin_url}" '
            "data-studio-corner-link>",
            content,
        )
        self.assertIn("<span>Open in Studio</span>", content)

    def test_admin_link_not_visible_to_regular_users(self):
        self.client.login(**credentials)
        url = self.homework_url()

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertNotIn("data-studio-corner-link", content)
        self.assertNotIn("Open in Studio", content)
