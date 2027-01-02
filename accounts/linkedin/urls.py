from allauth.socialaccount.providers.oauth2.urls import default_urlpatterns

from accounts.linkedin.provider import LinkedInProvider

urlpatterns = default_urlpatterns(LinkedInProvider)
