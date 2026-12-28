from urllib.parse import urlencode

import pytest
from django.urls import reverse
from pytest_lazy_fixtures import lf
from rest_framework import status

from openedx.models import OpenEdxUser
from users.factories import UserFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.urls("authentication.api_gateway.pytest_urls"),
]


AUTHORIZE_URL = "/oauth2/authorize/?client_id=abc&response_type=code"


def _user_without_edx_account(openedx_user=None):
    """Create a user with no Open edX account, or one that is incomplete"""
    user = UserFactory.create()
    user.openedx_users.all().delete()
    if openedx_user:
        OpenEdxUser.objects.create(
            user=user,
            edx_username=None if openedx_user == "no_username" else "a-username",
            has_been_synced=False,
        )
    return user


@pytest.mark.parametrize(
    "next_url",
    ["/dashboard", "http://openedx.odl.local/courses/abc", AUTHORIZE_URL],
)
@pytest.mark.parametrize("query", ["", "&skip_onboarding=0", "&skip_onboarding=1"])
def test_custom_login_view_redirects_to_next(mocker, settings, client, next_url, query):
    """
    GatewayLoginView sends every signed-in user straight to `next`, and leaves
    Open edX alone for a user who already has an account there
    """
    mock_create = mocker.patch("authentication.api_gateway.views.create_edx_user")
    settings.ALLOWED_REDIRECT_HOSTS.append("openedx.odl.local")
    client.force_login(UserFactory.create())

    response = client.get(
        f"{reverse('gateway-login')}?{urlencode({'next': next_url})}{query}"
    )

    assert response.status_code == 302
    assert response.url == next_url
    mock_create.assert_not_called()


@pytest.mark.parametrize("openedx_user", [None, "no_username", "not_synced"])
@pytest.mark.parametrize("edx_fails", [True, False])
def test_custom_login_view_creates_missing_edx_user(
    mocker, client, openedx_user, edx_fails
):
    """
    A user who is signing in to Open edX and has no account there gets one
    before the redirect. A failure to create it does not block the login.
    """
    mock_create = mocker.patch(
        "authentication.api_gateway.views.create_edx_user",
        side_effect=Exception("edX is down") if edx_fails else None,
    )
    user = _user_without_edx_account(openedx_user)
    client.force_login(user)

    response = client.get(
        f"{reverse('gateway-login')}?{urlencode({'next': AUTHORIZE_URL})}"
    )

    mock_create.assert_called_once_with(user)
    assert response.status_code == 302
    assert response.url == AUTHORIZE_URL


@pytest.mark.parametrize(
    ("method", "signed_in", "next_url"),
    [
        # Any login that is not an Open edX sign-in must not wait on Open edX
        ("get", True, "/dashboard"),
        ("get", True, "/cms/"),
        ("get", True, "/dashboard?next=/oauth2/authorize/"),
        # A prefetch or link check
        ("head", True, AUTHORIZE_URL),
        ("get", False, AUTHORIZE_URL),
    ],
)
def test_custom_login_view_leaves_edx_alone(
    mocker, client, method, signed_in, next_url
):
    """Only a GET by a signed-in user on the way to Open edX creates an account"""
    mock_create = mocker.patch("authentication.api_gateway.views.create_edx_user")
    if signed_in:
        client.force_login(_user_without_edx_account())

    response = getattr(client, method)(
        f"{reverse('gateway-login')}?{urlencode({'next': next_url})}"
    )

    mock_create.assert_not_called()
    assert response.status_code == 302
    assert response.url == next_url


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
