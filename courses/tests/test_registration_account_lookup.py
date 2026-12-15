from django.test import TestCase

from accounts.models import User
from accounts_ext.models import IdentityState
from courses.models.learner_profile import LearnerProfile
from courses.services.registration_flow import _account_for_email


class AccountForEmailTests(TestCase):
    def _make_user(self, username, email):
        user = User.objects.create(username=username, email=email)
        IdentityState.objects.filter(user=user).update(normalized_email=email.lower())
        return user

    def test_missing_email_two_queries_and_union_all(self):
        with self.assertNumQueries(2) as captured:
            result = _account_for_email("missing@example.invalid")
        self.assertIsNone(result)
        self.assertIn("UNION ALL", captured[1]["sql"].upper())

    def test_precedence_email_address_wins(self):
        from allauth.account.models import EmailAddress

        self._make_user("owner", "owner@example.invalid")
        other = self._make_user("other", "other@example.invalid")
        EmailAddress.objects.create(
            user=other, email="Owner@Example.invalid", primary=True, verified=True
        )
        found = _account_for_email("owner@example.invalid")
        self.assertEqual(found.pk, other.pk)

    def test_identity_only_competing_match_lowest_pk(self):
        first = self._make_user("first", "first@example.invalid")
        second = self._make_user("second", "second@example.invalid")
        IdentityState.objects.filter(user=first).update(normalized_email=second.email)
        found = _account_for_email(second.email)
        self.assertEqual(found.pk, first.pk)

    def test_mixed_case_email(self):
        user = self._make_user("mixed", "MiXeD@Example.invalid")
        IdentityState.objects.filter(user=user).update(normalized_email=None)
        found = _account_for_email("mixed@EXAMPLE.invalid")
        self.assertEqual(found.pk, user.pk)

    def test_eager_profile_loaded(self):
        user = self._make_user("eager", "eager@example.invalid")
        LearnerProfile.objects.get_or_create(user=user)
        found = _account_for_email("eager@example.invalid")
        with self.assertNumQueries(0):
            profile = found.learner_profile
        self.assertIsNotNone(profile.pk)
