"""A full admin's device credential must fit the credential scope limit."""

from django.test import SimpleTestCase

from management_auth import device_login


class DeviceLoginScopeBudgetTests(SimpleTestCase):
    def test_largest_possible_device_credential_fits_64_scopes(self) -> None:
        # Everything one approver can be entitled to at once: the device scope
        # list, the course-operations compatibility scope and Slack review.
        largest = (
            set(device_login.DEVICE_LOGIN_SCOPES)
            | {device_login.COMPATIBILITY_COURSE_OPERATIONS_SCOPE}
            | set(device_login._SLACK_REVIEW_SCOPES)
        )
        self.assertLessEqual(len(largest), 64, sorted(largest))
