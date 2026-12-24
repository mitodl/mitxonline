from urllib.parse import parse_qs, quote, urlencode, urlparse

import pytest
from django.urls import reverse
from pytest_lazy_fixtures import lf
from rest_framework import status

from authentication.api_gateway.views import AccountActionStartView
from openedx.models import OpenEdxUser
from users.factories import UserFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.urls("authentication.api_gateway.pytest_urls"),
]


@pytest.mark.parametrize(
    "next_url", ["/dashboard", "http://openedx.odl.local/courses/abc"]
)
@pytest.mark.parametrize("query", ["", "&skip_onboarding=0", "&skip_onboarding=1"])
def test_custom_login_view_redirects_to_next(mocker, settings, client, next_url, query):
    """
    GatewayLoginView sends every signed-in user straight to `next`, including
    one who never saw the removed onboarding pages and has no enrollments
    """
    mock_create_user = mocker.patch("authentication.api_gateway.views.create_user")
    settings.ALLOWED_REDIRECT_HOSTS.append("openedx.odl.local")
    client.force_login(UserFactory.create())

    response = client.get(
        f"{reverse('gateway-login')}?{urlencode({'next': next_url})}{query}"
    )

    assert response.status_code == 302
    assert response.url == next_url
    # The user already has an Open edX account
    mock_create_user.assert_not_called()


@pytest.mark.parametrize("openedx_user", [None, "no_username", "not_synced"])
@pytest.mark.parametrize("edx_fails", [True, False])
def test_custom_login_view_creates_missing_edx_user(
    mocker, client, openedx_user, edx_fails
):
    """
    A user with no Open edX account gets one before the redirect, so that
    signing in to Open edX from here works. A failure to create it does not
    block the login.
    """
    mock_create_user = mocker.patch(
        "authentication.api_gateway.views.create_user",
        side_effect=Exception("edX is down") if edx_fails else None,
    )
    user = UserFactory.create()
    user.openedx_users.all().delete()
    if openedx_user:
        OpenEdxUser.objects.create(
            user=user,
            edx_username=None if openedx_user == "no_username" else "a-username",
            has_been_synced=False,
        )
    client.force_login(user)

    response = client.get(f"{reverse('gateway-login')}?{urlencode({'next': '/a'})}")

    mock_create_user.assert_called_once_with(user)
    assert response.status_code == 302
    assert response.url == "/a"


def test_custom_login_view_anonymous(mocker, client):
    """An anonymous request is redirected without touching Open edX"""
    mock_create_user = mocker.patch("authentication.api_gateway.views.create_user")

    response = client.get(f"{reverse('gateway-login')}?{urlencode({'next': '/a'})}")

    mock_create_user.assert_not_called()
    assert response.status_code == 302
    assert response.url == "/a"


@pytest.mark.parametrize(
    ("auth_user", "url", "expected_redirect_url"),
    [
        (
            lf("user"),
            "/logout?no_redirect=1",
            "http://mitxonline.odl.local/logout/oidc",
        ),
        (None, "/logout?no_redirect=1", "http://mitxonline.odl.local"),
        (
            lf("user"),
            "/logout",
            "https://openedx.odl.local/logout?redirect_url=http%3A%2F%2Fmitxonline.odl.local",
        ),
        (
            None,
            "/logout",
            "https://openedx.odl.local/logout?redirect_url=http%3A%2F%2Fmitxonline.odl.local",
        ),
    ],
)
def test_gateway_logout(client, auth_user, url, expected_redirect_url):
    """Test that the api gateway logout works"""
    if auth_user is not None:
        client.force_login(auth_user)

    resp = client.get(url)

    assert resp.status_code == status.HTTP_302_FOUND
    assert resp.headers["Location"] == expected_redirect_url


def test_logout_complete(client):
    """Test that logout complete works"""
    resp = client.get("/logout/complete")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == {"message": "Logout complete"}


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(action, id=f"/account/action/start/{action[0]}")
        for action in AccountActionStartView.ACTION_MAPPING.items()
    ],
)
def test_account_action_start(settings, client, action):
    url_action, kc_action = action

    resp = client.get(
        f"{reverse('account-action-start', kwargs={'action': url_action})}?next={quote('/dashboard')}"
    )

    assert resp.status_code == status.HTTP_302_FOUND
    parsed = urlparse(resp.headers["Location"])

    assert parsed.scheme == "http"
    assert parsed.netloc == "keycloak"
    assert parsed.path == "/realms/ol-test/protocol/openid-connect/auth"

    assert parse_qs(parsed.query) == {
        "kc_action": [kc_action],
        "scope": ["openid"],
        "response_type": ["code"],
        "client_id": ["mitxonline"],
        "redirect_uri": [
            f"{settings.SITE_BASE_URL}/account/action/complete?{urlencode({'next': '/dashboard'})}"
        ],
    }


def test_account_action_callback(client):
    resp = client.get(f"{reverse('account-action-complete')}?{quote('/dashboard')}")
    assert resp.status_code == status.HTTP_302_FOUND
    assert resp.headers["Location"] == "/dashboard"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # The hand-off Learn actually sends.
        ({"next": "/cart/", "ecom-service": "true"}, "/cart/?ecom-service=true"),
        # `next` alone.
        ({"next": "/cart/"}, "/cart/"),
        # No `next` at all falls back to the cart rather than the dashboard.
        ({}, "/cart/"),
        # An off-site `next` is rejected by ALLOWED_REDIRECT_HOSTS, not followed.
        ({"next": "https://evil.example/steal"}, "/cart/"),
        # Protocol-relative URLs are the open-redirect shape a gateway-side
        # regex rewrite would have allowed through.
        ({"next": "//evil.example/steal"}, "/cart/"),
    ],
)
def test_switch_session_redirect_target(client, query, expected):
    """switch-session forwards to a safe `next`, carrying other params along."""
    url = reverse("switch-session")
    if query:
        url = f"{url}?{urlencode(query)}"

    resp = client.get(url)

    assert resp.status_code == status.HTTP_302_FOUND
    assert resp.url == expected


def test_switch_session_drops_django_session(client, user):
    """switch-session ends the Django session the browser arrived with."""
    client.force_login(user)
    assert "_auth_user_id" in client.session

    resp = client.get(reverse("switch-session"))

    assert resp.status_code == status.HTTP_302_FOUND
    assert "_auth_user_id" not in client.session


def test_switch_session_head_keeps_django_session(client, user):
    """A HEAD (prefetcher, link checker) gets the redirect but no logout."""
    client.force_login(user)

    resp = client.head(f"{reverse('switch-session')}?next=/cart/")

    assert resp.status_code == status.HTTP_302_FOUND
    assert resp.url == "/cart/"
    assert "_auth_user_id" in client.session
