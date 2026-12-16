"""The code-first join's pending intent: a code entered before the account step.

``/community/slack/join/code/`` opens its code form to everyone. Someone
without a session enters a code (and ticks the community rules); the validated
code travels as its digest -- in this browser's session, and, once an account
exists, as one :class:`~slack_access.models.SlackPendingCodeJoin` row keyed to
it -- so the code is entered exactly once and never appears in a URL, a log or
a template. The session carries the same digest, never the code itself, and
the database session row therefore holds no secret either.

What happens next, one account step at a time:

* an existing account signs in and, verified with the rules settled, the join
  completes on return -- no re-entry, no second submit;
* a new account signs up -- the ``user_signed_up`` receiver below persists the
  session intent for it, marked :attr:`~slack_access.models
  .SlackPendingCodeJoin.profile_required` -- saves the one shared community
  profile (asked on the signup form itself, or the ``/accounts/welcome/``
  step for a social signup) and verifies the emailed address -- from any
  browser: the ``email_confirmed`` receiver completes the join on the server,
  so the invitation goes out even when the confirmation link is opened
  somewhere the intent session does not exist;
* an unverified signed-in submitter is sent to confirm the address instead,
  with the same automatic completion once it is.

The invitation waits for *both* gates on a new account -- the verified
address and the saved profile -- and no completion ever rides the login
signal of a signup itself: a signup that does not continue the code-first
join explicitly (the account step's own ``next`` back to the join-code page,
plus the valid session intent) binds nothing, so an ordinary signup after an
abandoned Slack gate is exactly the ordinary signup it meant to be.

Until the completing call nothing is reserved: the pending row and the session
hold no seat and no approval, and :func:`complete` revalidates the code's
window, the seat cap and the account's standing in the same approval
transaction every other route uses. The row is deleted when the join completes
or definitively fails; only an account that never verifies its address (or
never saves its profile) leaves one behind.
"""

from __future__ import annotations

import logging
from typing import TypedDict
from urllib.parse import urlsplit

from allauth.account.signals import email_confirmed, user_signed_up
from django.contrib.auth.signals import user_logged_in
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.dispatch import receiver
from django.urls import reverse

from . import services
from .join_code_approval import join_with_code_digest
from .join_codes import JoinCodeUnavailable
from .models import SlackPendingCodeJoin

logger = logging.getLogger(__name__)


class JoinIntent(TypedDict):
    """What the session carry holds: the code's digest and the rules answer."""

    digest: str
    rules: bool


#: The session key for the code-first intent: ``{"digest": str, "rules": bool}``.
SESSION_KEY = "slack_join_code_pending"


def remember(request, *, code_row, rules_accepted: bool) -> None:
    """Carry a validated code's digest (never the code) in this browser's session."""

    request.session[SESSION_KEY] = {
        "digest": code_row.digest,
        "rules": bool(rules_accepted),
    }


def carried(request) -> JoinIntent | None:
    """The session intent, when its shape is the one this module wrote."""

    raw = request.session.get(SESSION_KEY)
    if not isinstance(raw, dict):
        return None
    digest, rules = raw.get("digest"), raw.get("rules")
    if not isinstance(digest, str) or not digest or not isinstance(rules, bool):
        return None
    return {"digest": digest, "rules": rules}


def forget(request) -> None:
    if request.session.get(SESSION_KEY) is not None:
        del request.session[SESSION_KEY]


def pending_row(user) -> SlackPendingCodeJoin | None:
    """The account's uncompleted pending join, if one exists."""
    return SlackPendingCodeJoin.objects.filter(user=user).first()


def persist_for_user(
    user, *, digest: str, rules_accepted: bool, profile_required: bool | None = None
) -> SlackPendingCodeJoin:
    """Keep the intent across browsers: one row per account, replaced on re-entry.

    ``profile_required`` never lowers an existing row's flag: it is raised
    when a signup persists the intent for a newly created account, and an
    existing account re-entering a code cannot clear it by the re-entry.
    """

    row = SlackPendingCodeJoin.objects.filter(user=user).first()
    if row is None:
        return SlackPendingCodeJoin.objects.create(
            user=user,
            digest=digest,
            rules_accepted=bool(rules_accepted),
            profile_required=bool(profile_required),
        )
    row.digest = digest
    row.rules_accepted = bool(rules_accepted)
    if profile_required:
        row.profile_required = True
    row.save(update_fields=["digest", "rules_accepted", "profile_required", "updated_at"])
    return row


def complete(user, *, digest: str, rules_accepted: bool):
    """Complete the join through a stored digest; every refusal propagates.

    The approval transaction revalidates the code's window and revocation, the
    seat cap and the account's standing (verified, unbanned, not a member
    already) before anything is written; a success returns the approved (or
    renewed) request.
    """
    return join_with_code_digest(user, digest=digest, accept_rules=rules_accepted)


def profile_ready(user) -> bool:
    """Whether the account's shared community profile is saved (the site's bio rule)."""

    from .shared_links import profile_is_complete

    return profile_is_complete(user)


def profile_waited(row) -> bool:
    """Whether this pending row's account still owes the shared profile."""

    return bool(row.profile_required) and not profile_ready(row.user)


@receiver(user_signed_up)
def persist_signup_intent(sender, request, user, **kwargs) -> None:
    """A signup continuing the code-first join keeps its intent for the account.

    The gate is the explicit continuation -- the account step's own ``next``
    naming the join-code page plus the valid session intent
    (``accounts.services.code_signup_profile.is_code_join_signup``) -- so a
    signup that is not that continuation binds nothing: an ordinary signup
    made after an abandoned Slack gate stays exactly that, with no pending
    row and nothing completing on its verification.

    A social signup (an OAuth auto-signup carries no POST body to hold a
    ``next``) is governed by the explicit continuation: the allauth
    ``sociallogin.get_redirect_url(request)`` must be exactly the local
    join-code page (with any carried intent query) and the session intent
    must be valid. Any other destination -- or a missing one -- binds
    nothing. The account is new either way, so the persisted row is always
    marked ``profile_required``: the invitation waits for the saved shared
    profile as well as the verified address, and no completion rides the
    login signal of the signup itself.
    """

    from accounts.services.code_signup_profile import is_code_join_signup

    intent = carried(request)
    if intent is None:
        return
    sociallogin = kwargs.get("sociallogin")
    if sociallogin is not None:
        redirect_url = sociallogin.get_redirect_url(request)
        if redirect_url != reverse("slack-access:join-code"):
            return
    elif not is_code_join_signup(request):
        return
    try:
        persist_for_user(
            user,
            digest=intent["digest"],
            rules_accepted=bool(intent["rules"]),
            profile_required=True,
        )
    except DatabaseError:
        # The signup itself must not fail; the session intent still completes
        # the join if this browser returns to the page after verifying.
        logger.warning("slack_code_join: persisting the signup intent failed")


#: The session flag set when a sign-in itself completed the join, so the page
#: the sign-in returns to greets it with the invitation instead of the form.
DONE_KEY = "slack_join_code_done"


def mark_done(request) -> None:
    request.session[DONE_KEY] = True


def pop_done(request) -> bool:
    done = request.session.get(DONE_KEY) is True
    if done:
        del request.session[DONE_KEY]
    return done


@receiver(user_logged_in)
def resume_on_sign_in(sender, request, user, **kwargs) -> None:
    """Auto-resume on the explicit code route: the sign-in returning to this page.

    Only a sign-in whose own redirect target is the join-code page -- the
    route this page's account step sends people on -- consumes the intent in
    the sign-in POST itself; any other visit renders the page's one-click
    confirm, and no GET ever completes a join. Nothing here may break the
    sign-in.
    """
    try:
        intent = carried(request)
        if intent is None:
            return
        back = request.POST.get("next") or request.GET.get("next") or ""
        if urlsplit(back).path != reverse("slack-access:join-code"):
            return
        _consume_on_sign_in(request, user, intent)
    except Exception:
        logger.exception("slack_code_join: resuming on sign-in failed; the page still offers it")


def _consume_on_sign_in(request, user, intent) -> None:
    row = pending_row(user)
    if row is not None and profile_waited(row):
        # A new account still owes its shared profile: the sign-in completes
        # nothing (no bypass through the login signal of a signup), the row
        # keeps the freshest intent, and the profile step is what waits.
        persist_for_user(user, digest=intent["digest"], rules_accepted=bool(intent["rules"]))
        return
    try:
        complete(user, digest=intent["digest"], rules_accepted=bool(intent["rules"]))
    except services.UnverifiedAccountEmail:
        # The address waits; the page's own resume keeps the one-click confirm.
        persist_for_user(user, digest=intent["digest"], rules_accepted=bool(intent["rules"]))
        return
    except (JoinCodeUnavailable, PermissionDenied, DatabaseError):
        # A code that died, or a refused account: the intent ends here (the
        # pending row joins it); the page explains on the person's next visit.
        forget(request)
        SlackPendingCodeJoin.objects.filter(user=user).delete()
        return
    forget(request)
    SlackPendingCodeJoin.objects.filter(user=user).delete()
    mark_done(request)


@receiver(email_confirmed)
def complete_after_verification(sender, request, email_address, **kwargs) -> None:
    """The verified address is the last gate: complete the join from any browser.

    The invitation goes out here without the confirming browser holding any
    state: the pending row alone drives it. Nothing this receiver does may
    break the confirmation itself.
    """

    user = email_address.user
    if user is None or user.pk is None:
        return
    if email_address.__dict__.pop("_dtc_no_pending_code_join", False):
        return
    row = pending_row(user)
    if row is None:
        return
    if profile_waited(row):
        # The address is confirmed, but the account still owes its shared
        # profile: no invitation before both gates. The row stays for the
        # completion that follows the profile step (``complete_after_profile_save``).
        return
    try:
        complete(user, digest=row.digest, rules_accepted=row.rules_accepted)
    except JoinCodeUnavailable:
        # The code lapsed (expired, revoked, full, gone) while the address
        # waited: nothing owed, nothing kept.
        SlackPendingCodeJoin.objects.filter(user=user).delete()
    except services.UnverifiedAccountEmail:
        # Not this address's turn: the account's own address may still be
        # unverified, and a later confirmation of it must complete the join.
        return
    except DatabaseError:
        logger.warning("slack_code_join: completing after verification failed; kept the row")
        return
    except PermissionDenied:
        # A refusal about the account (banned, declined, already a member)
        # ends the intent; the request page explains it.
        SlackPendingCodeJoin.objects.filter(user=user).delete()
    except Exception:
        # The completion itself misbehaved: keep the row (it will retry on the
        # next confirmation or page visit) and never break the confirmation.
        logger.exception("slack_code_join: completion failed unexpectedly; kept the row")
        return
    SlackPendingCodeJoin.objects.filter(user=user).delete()


def complete_after_profile_save(request) -> bool:
    """Complete a profile-required join once the profile step saved the profile.

    The shared profile editor (``/accounts/welcome/``) calls this after its
    save: a pending row that waited for the profile completes here when its
    address is already verified (otherwise ``email_confirmed`` completes it
    when the address confirms, from any browser). Nothing here may break the
    profile save; the saving browser is greeted with the ready invitation on
    its next look at the join-code page.
    """

    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    row = pending_row(user)
    if row is None or not row.profile_required or not profile_ready(user):
        # Nothing that waited on the profile, or the profile is not saved yet.
        return False
    try:
        complete(user, digest=row.digest, rules_accepted=row.rules_accepted)
    except services.UnverifiedAccountEmail:
        # The address still waits: verification (any browser) completes it.
        return False
    except (JoinCodeUnavailable, PermissionDenied):
        # A code that died, or a refused account: the intent ends here.
        forget(request)
        SlackPendingCodeJoin.objects.filter(user=user).delete()
        return False
    except DatabaseError:
        logger.warning("slack_code_join: completing after the profile step failed; kept the row")
        return False
    except Exception:
        logger.exception("slack_code_join: completion after the profile step failed; kept the row")
        return False
    forget(request)
    SlackPendingCodeJoin.objects.filter(user=user).delete()
    mark_done(request)
    return True
