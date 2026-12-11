"""Authenticated admin API views for podcast episodes (read-only artwork)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from community_base.kernel.services import ServiceContext
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from content.picture_services import EpisodePictureError, download_episode_picture
from events.picture_services import download_draft_episode_picture
from management_api.authentication import authenticate, authorize, mark_used
from management_api.dispatch import _classify_unhandled_error
from management_api.errors import APIError, error_response, strip_cors
from management_auth.models import APIRateAdmission
from management_auth.rate_limits import (
    RateLimitExceeded,
    RateLimitUnavailable,
    admit_management,
)
from management_registry import CAPABILITY_REGISTRY

logger = logging.getLogger(__name__)

#: The one scope that may download an episode picture: the event-read profile
#: (``events.manage.detail`` and ``view_event_admin``), the same narrow grant that
#: downloads an event's picture.  It grants no write: the picture is rendered from
#: the published episode and returned, and nothing is stored.
EPISODE_PICTURE_CAPABILITY = "events.manage.detail"


def _read_only_picture(
    request: Any,
    name: str,
    download: Callable[[ServiceContext], dict[str, Any]],
) -> HttpResponse:
    """Authorize, admit and answer one read-only episode picture download."""

    try:
        identity = authenticate(request)
        authorize(identity, CAPABILITY_REGISTRY.require(EPISODE_PICTURE_CAPABILITY))
        if request.method != "GET":
            raise APIError(
                405,
                "method_not_allowed",
                "The request method is not allowed.",
                headers={"Allow": "GET"},
            )
        # A download renders a picture, so it is admitted like the event picture
        # downloads (one unit of the write budget).
        try:
            admit_management(
                cost_class=APIRateAdmission.CostClass.WRITE,
                cost=1,
                principal=identity.principal,
            )
        except (RateLimitExceeded, RateLimitUnavailable) as error:
            retry_after = error.retry_after if isinstance(error, RateLimitExceeded) else 60
            raise APIError(
                429,
                "rate_limited",
                "The management API rate limit was reached.",
                headers={"Retry-After": str(retry_after)},
            ) from error
        context = ServiceContext.from_current(
            actor_ref=f"api_principal:{identity.principal.pk}",
        )
        try:
            result = download(context)
        except EpisodePictureError as exc:
            raise APIError(exc.status, exc.code, str(exc)) from exc
        response = JsonResponse(result, status=200)
        mark_used(identity)
        strip_cors(response)
        return response
    except APIError as error:
        return error_response(request, error)
    except Exception as exc:
        logger.exception(
            "Unhandled exception in %s request_id=%s",
            name,
            getattr(request, "request_id", ""),
        )
        return error_response(request, _classify_unhandled_error(exc, EPISODE_PICTURE_CAPABILITY))


@csrf_exempt
def episode_picture_download(request: Any, slug: str) -> HttpResponse:
    """Read-only published episode artwork download authorized by ``events.manage.detail``."""

    return _read_only_picture(
        request,
        "episode_picture_download",
        lambda context: download_episode_picture(
            slug, platform=request.GET.get("format", ""), context=context
        ),
    )


episode_picture_download.management_api_exempt = True  # type: ignore[attr-defined]


@csrf_exempt
def episode_draft_picture_download(request: Any, slug: str) -> HttpResponse:
    """Read-only artwork of a recorded, unpublished episode, from its recording event.

    Same scope, budget and template as the published download; the episode's
    title and guests come from the podcast event named by ``?event=``.
    """

    return _read_only_picture(
        request,
        "episode_draft_picture_download",
        lambda context: download_draft_episode_picture(
            slug,
            event=request.GET.get("event", ""),
            platform=request.GET.get("format", ""),
            context=context,
        ),
    )


episode_draft_picture_download.management_api_exempt = True  # type: ignore[attr-defined]
