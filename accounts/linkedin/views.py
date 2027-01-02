"""LinkedIn code exchange and OpenID Connect validation."""

import re
from typing import Any

import requests
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.internal import jwtkit
from allauth.socialaccount.providers.oauth2.client import OAuth2Error
from allauth.socialaccount.providers.oauth2.views import (
    OAuth2Adapter,
    OAuth2CallbackView,
    OAuth2LoginView,
)

from deploy.development_target import development_hostname

# The live discovery document at /oauth/.well-known/openid-configuration.
ISSUER = "https://www.linkedin.com/oauth"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"

STATUS_FIELD = re.compile(
    r"(?:status|verified|verification|verifications|verificationtype|verificationcategor(?:y|ies))$"
)
STATUS_VALUES = frozenset(
    {
        "approved",
        "complete",
        "completed",
        "denied",
        "email",
        "expired",
        "false",
        "identity",
        "in_progress",
        "not_verified",
        "pending",
        "rejected",
        "true",
        "unknown",
        "unverified",
        "verified",
        "workplace",
    }
)


def _describe_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: _describe_value(key, value) for key, value in payload.items()}


def _describe_value(field: str, value: Any) -> Any:
    if isinstance(value, dict):
        return _describe_fields(value)
    if isinstance(value, list):
        return [_describe_value(field, item) for item in value]
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, str):
        normalized_field = field.lower().replace("_", "").replace("-", "")
        if STATUS_FIELD.search(normalized_field) and value.lower() in STATUS_VALUES:
            return {"type": "string", "value": value}
        return {"type": "string"}
    if isinstance(value, (int, float)):
        shape = {"type": "number"}
        if field.lower().endswith("status") and type(value) is int and 0 <= value <= 599:
            return {**shape, "value": value}
        return shape
    return {"type": "null"}


class LinkedInOIDCAdapter(OAuth2Adapter):
    provider_id = "linkedin"
    authorize_url = f"{ISSUER}/v2/authorization"
    access_token_url = f"{ISSUER}/v2/accessToken"

    def get_access_token_data(self, request, app, client, pkce_code_verifier=None):
        try:
            token_data = super().get_access_token_data(request, app, client, pkce_code_verifier)
        except (OAuth2Error, requests.RequestException, ValueError, KeyError):
            # allauth includes the upstream response body in exchange errors.
            raise OAuth2Error("LinkedIn token exchange failed.") from None
        if not isinstance(token_data.get("access_token"), str) or not token_data["access_token"]:
            raise OAuth2Error("LinkedIn returned an invalid access token.")
        return token_data

    def complete_login(self, request, app, token, **kwargs):
        id_token = kwargs["response"].get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OAuth2Error("LinkedIn did not return an ID token.")
        try:
            identity = jwtkit.verify_and_decode(
                credential=id_token,
                keys_url=f"{ISSUER}/openid/jwks",
                issuer=ISSUER,
                audience=app.client_id,
                lookup_kid=jwtkit.lookup_kid_jwk,
            )
        except (OAuth2Error, requests.RequestException, ValueError, KeyError):
            raise OAuth2Error("LinkedIn ID token validation failed.") from None
        if type(identity.get("exp")) is not int or type(identity.get("iat")) is not int:
            raise OAuth2Error("LinkedIn ID token is missing required timestamps.")

        provider = self.get_provider()
        headers = {"Authorization": f"Bearer {token.token}", "Accept": "application/json"}
        with get_adapter().get_requests_session() as session:
            try:
                response = session.get(USERINFO_URL, headers=headers, allow_redirects=False)
                response.raise_for_status()
                profile = response.json()
            except (requests.RequestException, ValueError):
                raise OAuth2Error("LinkedIn UserInfo request failed.") from None

            if (
                response.status_code != 200
                or not isinstance(profile, dict)
                or provider.extract_uid(profile) != identity.get("sub")
            ):
                raise OAuth2Error("LinkedIn UserInfo subject did not match the ID token.")

        login = provider.sociallogin_from_response(request, profile)
        if (
            app.settings.get("capture_oidc_profile_shape") is True
            and request.is_secure()
            and request.get_host() == development_hostname()
        ):
            login.account.extra_data["oidc_profile_shape"] = {
                "id_token": _describe_fields(identity),
                "userinfo": _describe_fields(profile),
            }
        return login


oauth2_login = OAuth2LoginView.adapter_view(LinkedInOIDCAdapter)
oauth2_callback = OAuth2CallbackView.adapter_view(LinkedInOIDCAdapter)
