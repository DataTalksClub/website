"""Bearer JSON adapters for operator invite recovery."""

from django.views.decorators.csrf import csrf_exempt

from management_api.dispatch import admin_capability
from management_api.json_input import parse_json_object

from .admin_api import _invoke, _query


@admin_capability("slack.invite_recovery.preview")
def preview(request):
    return _invoke(request, "slack.invite_recovery.preview", _query(request))


@admin_capability("slack.invite_recovery.apply")
def apply(request):
    return _invoke(request, "slack.invite_recovery.apply", parse_json_object(request))


@csrf_exempt
def collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return preview(request, *args, **kwargs)
    return apply(request, *args, **kwargs)


collection.management_capability_keys = (  # type: ignore[attr-defined]
    "slack.invite_recovery.preview",
    "slack.invite_recovery.apply",
)
collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": preview,
    "POST": apply,
}
