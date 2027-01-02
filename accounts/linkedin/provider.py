"""Sign In with LinkedIn using OpenID Connect."""

from allauth.account.models import EmailAddress
from allauth.socialaccount.providers.base import ProviderException
from allauth.socialaccount.providers.oauth2.provider import OAuth2Provider

from accounts.linkedin.views import LinkedInOIDCAdapter


class LinkedInProvider(OAuth2Provider):
    id = "linkedin"
    name = "LinkedIn"
    oauth2_adapter_class = LinkedInOIDCAdapter

    def get_default_scope(self):
        return ["openid", "profile", "email"]

    def get_scope_from_request(self, request):
        return self.get_scope()

    def get_auth_params_from_request(self, request, action):
        return self.get_auth_params()

    def extract_uid(self, data):
        subject = data.get("sub")
        if not isinstance(subject, str) or not subject or len(subject) > 191:
            raise ProviderException("LinkedIn returned an invalid subject.")
        return subject

    def extract_common_fields(self, data):
        return {
            "first_name": data.get("given_name"),
            "last_name": data.get("family_name"),
        }

    def extract_extra_data(self, data):
        fields = ("sub", "name", "given_name", "family_name", "email", "email_verified")
        return {field: data[field] for field in fields if field in data}

    def extract_email_addresses(self, data):
        email = data.get("email")
        if isinstance(email, str) and email and data.get("email_verified") is True:
            return [EmailAddress(email=email, verified=True, primary=True)]
        return []


provider_classes = [LinkedInProvider]
