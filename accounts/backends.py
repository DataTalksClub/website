from __future__ import annotations

from contextvars import ContextVar

from allauth.account.auth_backends import AuthenticationBackend
from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Upper

from accounts import signin_phases
from accounts.development_owner import is_exact_development_owner
from accounts.identity_values import normalize_account_email
from accounts.models import User
from accounts_ext.models import IdentityState

# Bound only while Django resolves the session user for an onboarding action POST.
action_post_member_scope: ContextVar[tuple[str, bool, bool] | None] = ContextVar(
    "action_post_member_scope", default=None
)


# Only during Django's lazy auth lookup for this request. Never cross-request.
session_member_candidate: ContextVar[User | None] = ContextVar(
    "session_member_candidate", default=None
)


class DurableAccountBackend(AuthenticationBackend):
    """Email-first authentication with fail-closed legacy compatibility."""

    def get_user(self, user_id):
        """The session's user with the one-to-one rows every signed-in page reads.

        ``DurableAccountSessionMiddleware`` reads the identity state and the
        ``export_settings`` context processor reads the learner profile (dark
        mode) on every signed-in request; joining them here saves those two
        round trips to the primary.  A missing row reads as ``None`` exactly
        as a separate lookup would.
        """

        candidate = session_member_candidate.get()
        if candidate is not None and candidate.pk == user_id:
            return candidate if self.user_can_authenticate(candidate) else None

        scope = action_post_member_scope.get()
        users = User._default_manager.select_related("identity", "learner_profile")
        if scope is not None:
            from onboarding.services import action_post_user_queryset

            campaign, newsletter_offer, verify_mail = scope
            users = action_post_user_queryset(
                users, campaign=campaign, newsletter_offer=newsletter_offer, verify_mail=verify_mail
            )
        try:
            user = users.get(pk=user_id)
        except User.DoesNotExist:
            return None
        if not self.user_can_authenticate(user):
            return None
        if scope is not None:
            from onboarding.services import remember_action_post_member

            campaign, newsletter_offer, _ = scope
            remember_action_post_member(user, campaign=campaign, newsletter_offer=newsletter_offer)
        return user

    def _authenticate(self, request, **credentials):
        password = credentials.get("password") or ""
        login = credentials.get("email") or credentials.get("username")
        if not isinstance(login, str) or not login:
            return None
        email_candidates = self._email_candidates(login)
        if email_candidates:
            if len(email_candidates) != 1:
                return None
            return self._checked_candidate(email_candidates[0], password, request=request)
        return self._authenticate_by_username(login, password, request=request)

    def _eligible(self):
        # A missing identity row (bulk-created accounts) reads as the old
        # column default: state ``legacy``, which may hold or acquire access.
        return (
            User.objects.select_related("identity")
            .filter(
                is_active=True,
            )
            .filter(
                Q(
                    identity__identity_state__in=(
                        IdentityState.States.LEGACY,
                        IdentityState.States.ACTIVE,
                    )
                )
                | Q(identity__isnull=True)
            )
        )

    #: One matching account authenticates; two is enough to see the address
    #: is ambiguous and deny. The lookup never materializes more.
    _MAX_EMAIL_CANDIDATES = 2

    def _email_candidates(self, email):
        """Match against the indexed ``normalized_email`` column.

        Every attempt used to normalize and compare every eligible account in
        Python (audit BE-09); the database now does the matching against the
        indexed key with a bounded result set.  Rows without a normalized key
        yet are the only population a Python-side comparison may still scan,
        and only that population -- it shrinks to empty as backfill covers
        them.
        """

        normalized = normalize_account_email(email)
        if normalized is None:
            return ()
        candidates = tuple(
            self._eligible()
            .filter(identity__normalized_email=normalized)
            .order_by("pk")[: self._MAX_EMAIL_CANDIDATES]
        )
        if candidates:
            return candidates
        matches = []
        for user in self._unkeyed_candidates(normalized):
            if normalize_account_email(user.email) == normalized:
                matches.append(user)
                if len(matches) >= self._MAX_EMAIL_CANDIDATES:
                    break
        return tuple(matches)

    def _unkeyed_candidates(self, normalized):
        """Accounts without a normalized key, each set read through an index.

        One ``identity__normalized_email`` OR ``identity__isnull`` filter over
        the LEFT JOIN cannot use any index: on PostgreSQL it was a sequential
        scan of every account and identity row (36k rows, 100-250 ms in prod)
        on every username sign-in and every unknown address.  The two
        populations are read separately instead:

        - identity rows with an empty or NULL key, by the ``normalized_email``
          index (8 rows in prod);
        - accounts with no identity row at all (0 in prod; only a bulk insert
          that bypasses ``post_save`` makes one), by the
          ``accounts_user_email_upper_idx`` UPPER equality.  That is the same
          comparison the email-collision check in ``accounts.auth`` uses for
          row-less accounts.  ``normalize`` is strip + casefold; UPPER agrees
          with it for ASCII addresses without surrounding whitespace, so a
          row-less account stored with padding or a non-ASCII casefold form
          (``ß``) is no longer found -- accepted because no runtime path
          creates a row-less account and its next ORM save writes the row.

        The caller still compares ``normalize_account_email`` in Python.
        """

        keyless = self._eligible().filter(
            pk__in=IdentityState.objects.filter(
                Q(normalized_email="") | Q(normalized_email__isnull=True)
            ).values("user_id")
        )
        rowless = (
            self._eligible()
            .alias(email_upper=Upper("email"))
            .filter(email_upper=normalized.upper())
            .filter(~Exists(IdentityState.objects.filter(user_id=OuterRef("pk"))))
        )
        yield from keyless.order_by("pk")
        yield from rowless.order_by("pk")

    def _authenticate_by_username(self, username, password, *, request):
        # ``username__iexact`` is an ILIKE sequential scan; the UPPER equality
        # rides ``accounts_user_uname_upper_idx`` (same fix as the email
        # collision check in accounts.auth).
        candidates = tuple(
            self._eligible()
            .annotate(username_upper=Upper("username"))
            .filter(username_upper=username.upper())
            .order_by("pk")[:2]
        )
        if len(candidates) != 1:
            return None
        return self._checked_candidate(candidates[0], password, request=request)

    def _checked_candidate(self, user, password, *, request):
        programmatic_test_fixture = bool(
            request is None and settings.TEST_PROGRAMMATIC_STAFF_PASSWORD_AUTHENTICATION
        )
        route = request.resolver_match if request is not None else None
        django_admin_login = route is not None and route.view_name == "admin:login"
        with signin_phases.timed("hash"):
            if (
                user.is_staff
                and not programmatic_test_fixture
                and not (
                    settings.DEVELOPMENT_OWNER_LOGIN_ENABLED
                    and (django_admin_login or is_exact_development_owner(user))
                )
            ):
                # Check the password without upgrading the hash until the staff
                # account is eligible for development-owner sign-in.
                check_password(password, user.password)
                return None
            return self._check_password(user, password)
