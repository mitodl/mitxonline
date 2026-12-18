"""API tests"""

from urllib.parse import parse_qs, urlparse

import pytest
from django.conf import settings as django_settings
from django.urls import reverse
from oauth2_provider.models import Application

from authentication import api

pytestmark = pytest.mark.django_db


def test_create_user_session(user):
    """Test that we get a session cookie out of create_user_session"""
    session = api.create_user_session(user)
    assert session is not None
    assert session.session_key is not None


def test_server_session_backend_is_enabled():
    """Django drops a session whose backend isn't in AUTHENTICATION_BACKENDS"""
    assert api.SERVER_SESSION_BACKEND in django_settings.AUTHENTICATION_BACKENDS


@pytest.mark.zeal_allow("oauth2_provider.Application", "get()")
def test_user_session_authorizes_without_gateway_header(settings, client, user):
    """
    The session logs the user in to Open edX with the gateway middleware on.

    Open edX account creation sends this session to /oauth2/authorize with no
    gateway session, so no userinfo header. If the middleware ended it, Open edX
    would be sent to the login page and wouldn't create the account.
    """
    settings.MITOL_APIGATEWAY_DISABLE_MIDDLEWARE = False
    redirect_uri = "http://openedx.odl.local/auth/complete/ol-oauth2/"
    application = Application.objects.create(
        name="edx",
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=redirect_uri,
        skip_authorization=True,
    )
    client.cookies[settings.SESSION_COOKIE_NAME] = api.create_user_session(
        user
    ).session_key

    response = client.get(
        reverse("oauth2_provider:authorize"),
        {
            "response_type": "code",
            "client_id": application.client_id,
            "redirect_uri": redirect_uri,
            "scope": "user:read",
        },
    )

    assert response.status_code == 302
    assert response.url.startswith(redirect_uri)
    assert "code" in parse_qs(urlparse(response.url).query)
