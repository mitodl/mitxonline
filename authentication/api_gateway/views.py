"""Authentication views"""

import logging
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth import get_user_model, logout
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic.base import RedirectView
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import (
    api_view,
    permission_classes,
    renderer_classes,
    versioning_class,
)
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from main.utils import (
    keycloak_realm_url,
)
from main.versioning import NoVersioning
from openedx.api import create_user

User = get_user_model()

log = logging.getLogger()


def get_redirect_url(request, default="/dashboard"):
    """
    Get the redirect URL from the request.

    Args:
        request: Django request object
        default: Where to send the user when no usable `next` was supplied

    Returns:
        str: Redirect URL
    """
    next_url = request.GET.get("next") or request.COOKIES.get("next")
    return (
        next_url
        if next_url
        and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts=settings.ALLOWED_REDIRECT_HOSTS
        )
        else default
    )


class GatewayLoginView(View):
    """
    Redirect the user to the appropriate url after login
    """

    def get(
        self,
        request,
        *args,  # noqa: ARG002
        **kwargs,  # noqa: ARG002
    ):
        """
        GET endpoint for logging a user in.
        """
        user = request.user
        if user.is_authenticated and not user.openedx_user_exists:
            # Signing in to Open edX from here needs an account there. One is
            # otherwise only created at the first enrollment or basket.
            try:
                create_user(user)
            except Exception:
                log.exception("Failed to create edX user for user: %s", user.id)
        return redirect(get_redirect_url(request))


class SwitchSessionView(RedirectView):
    """
    Discard whatever session this browser arrived with, then continue to `next`.

    Entry point for hand-offs from MIT Learn (hq#12763).  Learn and MITx Online
    sit behind separate APISIX gateway sessions on separate parent domains, so a
    browser that switched users on Learn can still be carrying the *previous*
    user's MITx Online session -- and the gateway will happily assert that
    identity to us for as long as its cached access token has left to run.

    The APISIX route for this path carries no ``openid-connect`` plugin and
    instead expires the gateway session cookie on the way out, so the redirect
    below lands on a route that has to authenticate from scratch and comes back
    as whoever currently holds the Keycloak SSO session.  Django's own session
    is dropped here for the same reason: on its own it would keep naming the
    previous user.

    Deliberately not a logout: Keycloak is never contacted, because ending the
    SSO session would log the user out of Learn as well -- the opposite of what
    a hand-off from Learn wants.
    """

    permanent = False

    def get(self, request, *args, **kwargs):
        """Drop Django's session, then redirect."""
        if request.user.is_authenticated:
            logout(request)
        return super().get(request, *args, **kwargs)

    def head(self, request, *args, **kwargs):
        """Answer with the redirect alone, so a prefetch or link check does not
        end the session.  ``RedirectView.head`` would call ``self.get`` above.
        """
        return super().get(request, *args, **kwargs)

    def get_redirect_url(self, *args, **kwargs):  # noqa: ARG002
        """Return the URL to continue to once the session has been dropped."""
        target = get_redirect_url(self.request, default="/cart/")

        # Carry any other query parameters through to the destination -- notably
        # `ecom-service`, which Learn sets to suppress MITx Online's own chrome.
        passthrough = {
            key: value for key, value in self.request.GET.items() if key != "next"
        }
        if not passthrough:
            return target

        scheme, netloc, path, query, fragment = urlsplit(target)
        merged = urlencode(
            {**dict(parse_qsl(query)), **passthrough},
        )
        return urlunsplit((scheme, netloc, path, merged, fragment))


class OpenedxAndApiGatewayLogoutView(RedirectView):
    """
    Custom view to support logout under APISIX

    The logical flow is:
    - http://mitxonline/logout
      - if `?no_redirect=1` is not passed:
        - redirect to http://openedx/logout?redirect_url=http://mitxonline/
          - this page makes iframe requests to http://mitxonline/logout?no_redirect=1
      - if `?no_redirect=1` is passed:
        - redirect to http://mitxonline/logout/oidc
    """

    def get_redirect_url(self, *args, **kwargs):  # noqa: ARG002
        no_redirect = self.request.GET.get("no_redirect")

        if no_redirect and no_redirect[0] == "1":
            # This is openedx's /logout interstitial page calling us in an iframe
            # so we redirect into the API gatewat logout but ONLY if the user is authenticated
            if self.request.user.is_authenticated:
                return urljoin(settings.SITE_BASE_URL, "/logout/oidc")
            return settings.SITE_BASE_URL
        else:
            # Otherwise we need to send them to openedx first
            params = {"redirect_url": settings.SITE_BASE_URL}
            return f"{settings.LOGOUT_REDIRECT_URL}?{urlencode(params)}"


@extend_schema(exclude=True)
@api_view(["GET"])
@renderer_classes([JSONRenderer])
@permission_classes([])
@versioning_class(NoVersioning)
def logout_complete(request):  # noqa: ARG001
    """Simple response for openedx logout being complete"""
    return Response({"message": "Logout complete"}, content_type="application/json")


class AccountActionStartView(RedirectView):
    """View that redirect the user to keycloak based on the requested action"""

    ACTION_MAPPING: dict[str, str] = {
        "update-email": "UPDATE_EMAIL",
        "update-password": "UPDATE_PASSWORD",
    }

    def get_redirect_url(self, *args, **kwargs):  # noqa: ARG002
        """Get the redirect url"""

        action = kwargs["action"]

        if action not in self.ACTION_MAPPING:
            log.error("Received unexpected account action: %s", action)
            redirect_url = self.request.headers.get("referer", settings.SITE_BASE_URL)
            return (
                redirect_url
                if url_has_allowed_host_and_scheme(
                    redirect_url, allowed_hosts=settings.ALLOWED_REDIRECT_HOSTS
                )
                else settings.SITE_BASE_URL
            )

        next_url = get_redirect_url(self.request)

        callback_qs = {
            "next": next_url,
        }
        callback_url = f"{settings.SITE_BASE_URL.removesuffix('/')}{reverse('account-action-complete')}?{urlencode(callback_qs)}"

        qs = {
            "client_id": settings.KEYCLOAK_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": callback_url,
            "scope": "openid",
            "kc_action": self.ACTION_MAPPING[action],
        }

        return f"{keycloak_realm_url()}/protocol/openid-connect/auth?{urlencode(qs)}"


class AccountActionCallbackView(RedirectView):
    """Callback for the account action flow"""

    def get_redirect_url(self, *args, **kwargs):  # noqa: ARG002
        """Get the redirect url"""
        return get_redirect_url(self.request)
