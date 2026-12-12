"""Resume an explicit certificate request after standard account verification."""

from functools import partial

from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from . import respondents


@receiver(user_signed_up)
def attach_survey_response_at_signup(sender, request, user, sociallogin=None, **kwargs):
    # A provider callback restores its next URL from allauth's OAuth state.
    target = sociallogin.state.get("next", "") if sociallogin is not None else None
    response = respondents.certificate_claim_response(request, target)
    if response is not None:
        respondents.attach_guest_response(response.pk, user, certificate=True)


@receiver(post_save, sender=EmailAddress)
def issue_survey_certificate_for_verified_address(
    sender, instance, created=False, update_fields=None, raw=False, using=None, **kwargs
):
    # New verified signups can issue the certificate when their response is attached.
    if (
        raw
        or created
        or not instance.verified
        or (update_fields is not None and "verified" not in update_fields)
    ):
        return
    transaction.on_commit(
        partial(respondents.queue_pending_certificates, instance.user_id),
        using=using,
        robust=True,
    )
