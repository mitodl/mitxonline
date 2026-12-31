"""Authentication views"""

import logging
from urllib.parse import urljoin

from django.conf import settings
from django.shortcuts import reverse
from oauth2_provider.views import AuthorizationView
from rest_framework.decorators import api_view, permission_classes, renderer_classes
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from openedx.api import create_edx_user
from openedx.constants import OPENEDX_SIGN_IN_REGISTRATION_TIMEOUT_SECONDS

log = logging.getLogger(__name__)


class OpenedxAuthorizationView(AuthorizationView):
    """
    OAuth authorize view that gives the user an Open edX account if they have none

    Open edX signs users in through here, then reads /api/v0/userinfo/, which
    answers 409 for a user with no Open edX username. Otherwise the account is
    created at the first enrollment or basket, or by the periodic repair task, so
    a new user can get here without one. Other OAuth clients, such as the staff
    dashboard, need no Open edX account.
    """

    def create_authorization_response(self, request, scopes, credentials, allow):
        """Create a missing Open edX account before the client gets its code"""
        user = request.user
        if (
            allow
            # Django routes HEAD to get() too; a prefetch must not create accounts
            and request.method != "HEAD"
            and credentials["redirect_uri"].startswith(
                settings.OPENEDX_BASE_REDIRECT_URL
            )
            and not user.openedx_user_exists
        ):
            warning = "No Open edX account for user %s; their sign-in there may fail"
            try:
                create_edx_user(
                    user, timeout=OPENEDX_SIGN_IN_REGISTRATION_TIMEOUT_SECONDS
                )
            except Exception:  # noqa: BLE001
                log.warning(warning, user.id, exc_info=True)
            else:
                # A rejected registration returns instead of raising
                if not user.openedx_user_exists:
                    log.warning(warning, user.id)
        return super().create_authorization_response(
            request, scopes, credentials, allow
        )


@api_view(["GET"])
@renderer_classes([JSONRenderer])
@permission_classes([])
def well_known_openid_configuration(request):  # noqa: ARG001
    """View for openid configuration"""
    # See: https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderConfig
    # NOTE: this is intentionally incomplete because we don't fully support OpenID
    #       this was implemented solely for digital credentials
    return Response(
        {
            "issuer": settings.SITE_BASE_URL,
            "authorization_endpoint": urljoin(
                settings.SITE_BASE_URL, reverse("oauth2_provider:authorize")
            ),
            "token_endpoint": urljoin(
                settings.MITXONLINE_DOCKER_BASE_URL or settings.SITE_BASE_URL,
                reverse("oauth2_provider:token"),
            ),
            "userinfo_endpoint": urljoin(
                settings.MITXONLINE_DOCKER_BASE_URL or settings.SITE_BASE_URL,
                reverse("userinfo_api"),
            ),
        },
        content_type="application/json",
    )
