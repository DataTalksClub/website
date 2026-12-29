"""Both parts of a full operator's device grant must fit the credential scope limit."""

from django.test import SimpleTestCase

from management_auth import device_login
from management_auth.constants import MAX_CREDENTIAL_SCOPES, SLACK_STAFF_APPROVAL_SCOPE


class DeviceLoginScopeBudgetTests(SimpleTestCase):
    def test_full_operator_needs_a_second_credential_in_the_same_grant(self) -> None:
        ordinary = {
            *device_login.DEVICE_LOGIN_SCOPES,
            device_login.COMPATIBILITY_COURSE_OPERATIONS_SCOPE,
            "studio.home.read",
        }
        slack = {*device_login.SLACK_OPERATOR_SCOPES, SLACK_STAFF_APPROVAL_SCOPE}

        self.assertLessEqual(len(ordinary), MAX_CREDENTIAL_SCOPES)
        self.assertLessEqual(len(slack), MAX_CREDENTIAL_SCOPES)
        self.assertGreater(len(ordinary | slack), MAX_CREDENTIAL_SCOPES)
