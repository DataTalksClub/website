from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from accounts.auth import token_required
from api.safety import require_staff_token
from api.utils import parse_json_object, require_methods
from api.views.registration_campaign_mutations import (
    apply_campaign_patch,
    clean_campaign_payload,
    created_campaign,
)
from api.views.registration_campaign_registrations import (
    move_registrations_to_waitlist,
    registration_campaign_registrations_payload,
    registration_export_payload,
)
from api.views.registration_campaign_serializers import campaign_to_dict
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from courses.models.cohort import RegistrationCampaign


def _actor_ref(request):
    return f"user:{request.user.pk}"


def campaigns_list_response():
    campaigns = RegistrationCampaign.objects.select_related(
        "current_course"
    ).order_by("title", "slug")
    campaign_records = []
    for campaign in campaigns:
        campaign_record = campaign_to_dict(campaign)
        campaign_records.append(campaign_record)

    payload = {"registration_campaigns": campaign_records}
    response = JsonResponse(payload)
    return response


def campaign_create_response(request):
    data, err = clean_campaign_payload(request, action="set")
    if err:
        return err

    campaign, error = created_campaign(
        data,
        actor_ref=_actor_ref(request),
        actor_id=request.user.pk,
    )
    if error:
        return error

    campaign_data = campaign_to_dict(campaign)
    response = JsonResponse(campaign_data, status=201)
    return response


@token_required
@csrf_exempt
@require_methods("GET", "POST")
def registration_campaigns_view(request):
    if request.method == "GET":
        return campaigns_list_response()

    staff_error = require_staff_token(request)
    if staff_error:
        return staff_error

    return campaign_create_response(request)


def campaign_patch_response(request, campaign):
    data, err = clean_campaign_payload(request, action="update")
    if err:
        return err

    err = apply_campaign_patch(
        campaign,
        data,
        actor_ref=_actor_ref(request),
        actor_id=request.user.pk,
    )
    if err:
        return err

    campaign_data = campaign_to_dict(campaign)
    response = JsonResponse(campaign_data)
    return response


@token_required
@csrf_exempt
@require_methods("GET", "PATCH")
def registration_campaign_detail_view(request, campaign_slug):
    campaigns = RegistrationCampaign.objects.select_related("current_course")
    campaign = get_object_or_404(
        campaigns,
        slug=campaign_slug,
    )

    if request.method == "PATCH":
        staff_error = require_staff_token(request)
        if staff_error:
            return staff_error

        return campaign_patch_response(request, campaign)

    campaign_data = campaign_to_dict(campaign)
    response = JsonResponse(campaign_data)
    return response


@token_required
@require_methods("GET")
@never_cache
def registration_campaign_registrations_view(request, campaign_slug):
    staff_error = require_staff_token(request)
    if staff_error:
        return staff_error

    campaign = get_object_or_404(RegistrationCampaign, slug=campaign_slug)
    view = request.GET.get("view")
    payload_for_view = (
        registration_export_payload
        if view in {"export", "export-counts"}
        else registration_campaign_registrations_payload
    )
    payload, err = payload_for_view(campaign, request.GET)
    if err:
        return err
    if view == "export":
        principal = request.management_identity.principal
        record_audit_event(
            action="courses.registration_campaign.exported",
            target_type="courses.registration_campaign",
            target_label=campaign.slug,
            outcome=AuditEvent.Outcome.SUCCEEDED,
            context=AuditWriteContext(
                actor_id=principal.user_id,
                api_principal_id=principal.pk,
                actor_ref=f"api_principal:{principal.pk}",
            ),
            changes={},
            metadata={
                "count": payload["count"],
                "consented_only": request.GET.get("consented_only") == "true",
                "partner_ready": request.GET.get("partner_ready") == "true",
            },
        )
    response = JsonResponse(payload)
    return response


@token_required
@csrf_exempt
@require_methods("POST")
def registration_campaign_move_to_waitlist_view(request, campaign_slug):
    staff_error = require_staff_token(request)
    if staff_error:
        return staff_error

    campaign = get_object_or_404(
        RegistrationCampaign.objects.select_related("current_course"),
        slug=campaign_slug,
    )
    data, err = parse_json_object(request)
    if err:
        return err

    payload, err = move_registrations_to_waitlist(
        campaign,
        data,
        actor_ref=_actor_ref(request),
        actor_id=request.user.pk,
    )
    if err:
        return err
    return JsonResponse(payload)
