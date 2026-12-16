"""Resume an explicit certificate request after standard account verification."""

from functools import partial

from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import respondents, services
from .models import Survey, SurveyVersion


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
    # New verified signups complete the name step in the survey continuation.
    if (
        raw
        or created
        or not instance.verified
        or (update_fields is not None and "verified" not in update_fields)
    ):
        return
    transaction.on_commit(
        partial(
            respondents.queue_pending_certificates,
            instance.user_id,
            verified_address=instance,
        ),
        using=using,
        robust=True,
    )


@receiver(post_save, sender=Survey)
def drop_take_cache_for_survey(sender, instance, **kwargs):
    """Any survey write retires the cached take payload for its slug.

    The service layer already invalidates on publish()/close()/reopen(); the
    signal also covers direct writers (one-off historic imports, the test
    suite's rolled-back rows) so a take never serves a payload the database
    no longer holds.
    """
    services.invalidate_take_cache(instance.slug)


@receiver(post_delete, sender=Survey)
def drop_take_cache_for_deleted_survey(sender, instance, **kwargs):
    services.invalidate_take_cache(instance.slug)


@receiver(post_save, sender=SurveyVersion)
def drop_caches_for_version(sender, instance, **kwargs):
    """A version write retires its questions fragment and the survey payload.

    Versions are append-only, so in production this fires only for a brand-new
    version (whose keys are not cached yet); in the test suite it clears the
    keys a rolled-back row with a reused id left behind.
    """
    cache.delete(services.take_questions_cache_key(instance.pk))
    services.invalidate_take_cache(instance.survey.slug)
