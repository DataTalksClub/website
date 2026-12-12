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

    def test_dual_role_approver_has_no_scope_headroom_on_an_ordinary_device(self) -> None:
        # Exactly the limit: the ordinary device of an approver who holds every
        # device permission and also reviews Slack applications cannot take one
        # more scope (``normalize_scopes`` refuses a 65th). Give a new capability
        # its own device label, as Slack review and invite recovery do, instead
        # of adding to the merged set.
        largest = (
            set(device_login.DEVICE_LOGIN_SCOPES)
            | {device_login.COMPATIBILITY_COURSE_OPERATIONS_SCOPE}
            | set(device_login._SLACK_REVIEW_SCOPES)
        )
        self.assertEqual(len(largest), 64)

    def test_labelled_devices_stay_far_below_the_limit(self) -> None:
        for scopes in (
            device_login._SLACK_REVIEW_SCOPES,
            device_login._SLACK_INVITE_RECOVERY_SCOPES,
        ):
            self.assertLessEqual(len(set(scopes)), 8, sorted(scopes))
