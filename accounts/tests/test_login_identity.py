from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.db import IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase

from accounts import auth
from accounts.models import LoginIdentity, User
from accounts.tests.test_imported_account_social_matching import ImportedAccountSignInTestCase
from accounts_ext.models import AccountIdentityAlias, IdentityState


class LoginKeysTests(ImportedAccountSignInTestCase):
    def test_normalization_and_divergent_claims(self):
        first = self.imported_user(email="first@example.invalid")
        other = self.imported_user(email="other@example.invalid")
        addr = "strasse@example.invalid"
        EmailAddress.objects.create(user=first, email=" Straße@EXAMPLE.invalid ", verified=True)
        self.assertEqual(LoginIdentity.objects.get(normalized_email=addr).user_id, first.pk)
        IdentityState.objects.filter(user=other).update(normalized_email=addr)
        self.assertIsNone(LoginIdentity.objects.get(normalized_email=addr).user_id)
        IdentityState.objects.filter(user=other).update(normalized_email=other.email)
        self.assertEqual(LoginIdentity.objects.get(normalized_email=addr).user_id, first.pk)
        EmailAddress.objects.filter(user=first, primary=False).delete()
        self.assertFalse(LoginIdentity.objects.filter(normalized_email=addr).exists())

    def test_provider_reassignment_and_disconnect(self):
        first = self.imported_user(email="first@example.invalid")
        other = self.imported_user(email="other@example.invalid")
        social = SocialAccount.objects.create(user=first, provider="google", uid="subject")
        SocialAccount.objects.filter(pk=social.pk).update(user=other)
        with self.assertNumQueries(1):
            account = auth.lookup_socialaccount("google", "subject")
            assert account is not None
            self.assertEqual(account.user.pk, other.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SocialAccount.objects.create(user=other, provider="google", uid="different")
        social.delete()
        self.assertIsNone(auth.lookup_socialaccount("google", "subject"))

    def test_absorbed_owner_cannot_bypass_survivor_provider_constraint(self):
        first = self.imported_user(email="first@example.invalid")
        other = self.imported_user(email="other@example.invalid")
        SocialAccount.objects.create(user=first, provider="google", uid="old")
        SocialAccount.objects.create(user=other, provider="google", uid="current")
        IdentityState.objects.filter(user=first).update(
            identity_state=IdentityState.States.ABSORBED
        )
        AccountIdentityAlias.objects.create(
            source_user_id=first.pk,
            survivor=other,
            source_snapshot_id="a" * 64,
            mapping_checksum="b" * 64,
            review_reference="test",
        )
        client, response = self.sign_in(
            provider="google", routes=self.google_routes(uid="old", email=first.email)
        )
        self.assertEqual(response.status_code, 409)
        self.assert_not_signed_in(client)

    def test_dispute_after_lookup_blocks_first_link(self):
        self._dispute(rowless=False)

    def test_dispute_does_not_create_missing_state(self):
        self._dispute(rowless=True)

    def _dispute(self, *, rowless):
        user = self.imported_user(email="first@example.invalid")
        if rowless:
            IdentityState.objects.filter(user=user).delete()
        original = auth._first_link_owner

        def race(*args):
            owner = original(*args)
            User.objects.create(username="competing", email=user.email)
            return owner

        with patch.object(auth, "_first_link_owner", side_effect=race):
            client, response = self.sign_in(
                provider="google", routes=self.google_routes(uid="new", email=user.email)
            )
        self.assertEqual(response.status_code, 409)
        self.assert_not_signed_in(client)
        self.assertFalse(SocialAccount.objects.exists())
        states = list(
            IdentityState.objects.filter(user=user).values_list("identity_state", flat=True)
        )
        self.assertEqual(states, [] if rowless else [IdentityState.States.LEGACY])


class ConcurrentKeyTests(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL transactions")
    def test_simultaneous_email_claims_have_no_winner(self):
        def create_claim(name):
            try:
                with transaction.atomic():
                    barrier.wait(timeout=10)
                    User.objects.bulk_create([User(username=name, email="shared@example.invalid")])
            finally:
                connections.close_all()

        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(create_claim, ["member-1", "member-2"]))
        key = LoginIdentity.objects.get(normalized_email="shared@example.invalid")
        self.assertIsNone(key.user_id)
