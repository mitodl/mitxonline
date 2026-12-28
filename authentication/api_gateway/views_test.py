from urllib.parse import parse_qs, quote, urlencode, urlparse

import pytest
from django.contrib.auth import SESSION_KEY
from django.urls import reverse
from pytest_lazy_fixtures import lf
from rest_framework import status

from authentication.api_gateway.views import AccountActionStartView
from authentication.gateway_test_utils import userinfo_header
from courses.factories import CourseRunEnrollmentFactory
from users.api import User
from users.factories import UserFactory
from users.models import MALE, UserProfile

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.urls("authentication.api_gateway.pytest_urls"),
]


def test_post_user_profile_detail(mocker, valid_address_dict, client, user):
    """Test that user can save profile details"""
    client.force_login(user)
    data = {
        "name": "John Doe",
        "username": "johndoe",
        "legal_address": valid_address_dict,
        "user_profile": {},
    }
    mock_create_edx_user = mocker.patch("openedx.api.create_edx_user")
    mock_create_edx_auth_token = mocker.patch("openedx.api.create_edx_auth_token")
    resp = client.post(
        reverse("profile-details-api"), data, content_type="application/json"
    )

    assert resp.status_code == status.HTTP_200_OK
    # Checks that user's name in database is also updated
    assert User.objects.get(pk=user.pk).name == data["name"]
    assert mock_create_edx_user.called is True
    assert mock_create_edx_auth_token.called is True

    data = {
        "name": "John Doe",
        "user_profile": {},
    }
    resp = client.post(
        reverse("profile-details-api"), data, content_type="application/json"
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


def test_post_user_extra_detail(client, user):
    """Test that user can save profile extra details"""
    client.force_login(user)
    data = {
        "gender": MALE,
        "birth_year": "1990",
        "company": "TechCorp",
        "job_title": "Engineer",
        "industry": "Technology",
        "job_function": "Development",
        "years_experience": "5",
        "company_size": 999,
        "leadership_level": "Mid-level",
        "highest_education": "Bachelor's degree",
    }
    resp = client.post(
        reverse("profile-extra-api"), data, content_type="application/json"
    )

    assert resp.status_code == status.HTTP_200_OK
    user_profile = UserProfile.objects.get(user=user)
    assert user_profile.company == "TechCorp"
    assert user_profile.job_title == "Engineer"

    data = {
        "gender": "",
        "birth_year": "not-a-year",
        "company": "",
    }
    resp = client.post(
        reverse("profile-extra-api"), data, content_type="application/json"
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


def test_custom_login_view_authenticated_user_with_onboarding(settings, client):
    """Test GatewayLoginView for an authenticated user with incomplete onboarding"""
    settings.MITOL_APIGATEWAY_NEW_USER_LOGIN_URL = "/create-profile"

    user = UserFactory.create()

    client.force_login(user)

    qs = {"next": "/dashboard"}
    response = client.get(f"{reverse('gateway-login')}?{urlencode(qs)}")

    user.refresh_from_db()

    assert response.status_code == 302
    assert response.url == "/create-profile?next=%2Fdashboard"
    assert user.user_profile.completed_onboarding is True


def test_custom_login_view_with_no_user_profile(settings, client):
    """A user with no UserProfile row at all (e.g. one created by the
    historical migrate_edx_data bulk_create bug) must not crash logging in -
    the view must create the missing UserProfile rather than accessing
    user.user_profile directly
    """
    settings.MITOL_APIGATEWAY_NEW_USER_LOGIN_URL = "/create-profile"

    user = UserFactory.create()
    UserProfile.objects.filter(user=user).delete()

    client.force_login(user)

    qs = {"next": "/dashboard"}
    response = client.get(f"{reverse('gateway-login')}?{urlencode(qs)}")

    assert response.status_code == 302
    assert response.url == "/create-profile?next=%2Fdashboard"
    assert UserProfile.objects.get(user=user).completed_onboarding is True


@pytest.mark.parametrize(
    "next_url", ["/dashboard", "http://openedx.odl.local/courses/abc"]
)
def test_custom_login_view_authenticated_user_with_enrollments(
    settings, client, next_url
):
    """Test GatewayLoginView for an authenticated user with incomplete onboarding"""
    settings.MITOL_APIGATEWAY_NEW_USER_LOGIN_URL = "/create-profile"
    settings.MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS = ["openedx.odl.local"]

    user = UserFactory.create()
    CourseRunEnrollmentFactory.create(user=user)

    client.force_login(user)

    assert user.user_profile.completed_onboarding is False

    qs = {"next": next_url}
    response = client.get(f"{reverse('gateway-login')}?{urlencode(qs)}")

    assert response.status_code == 302
    assert response.url == next_url
    assert user.user_profile.completed_onboarding is False


def test_custom_login_view_authenticated_user_with_completed_onboarding(client):
    """Test that user who has completed onboarding is redirected to next url"""

    client.force_login(UserFactory.create(user_profile__completed_onboarding=True))

    qs = {"next": "/dashboard"}
    response = client.get(f"{reverse('gateway-login')}?{urlencode(qs)}")

    assert response.status_code == 302
    assert response.url == "/dashboard"


@pytest.mark.parametrize(
    ("auth_user", "url", "expected_redirect_url"),
    [
        (
            lf("user"),
            "/logout?no_redirect=1",
            "http://mitxonline.odl.local/logout/oidc",
        ),
        (None, "/logout?no_redirect=1", "http://mitxonline.odl.local/"),
        *(
            (
                auth_user,
                f"/logout{query}",
                f"https://openedx.odl.local/logout?{urlencode({'redirect_url': target})}",
            )
            for auth_user in (lf("user"), None)
            for query, target in (
                ("", "http://mitxonline.odl.local/"),
                ("?next=/cart/", "http://mitxonline.odl.local/cart/"),
                ("?next=https://learn.odl.local/x", "https://learn.odl.local/x"),
                ("?next=https://evil.example/x", "http://mitxonline.odl.local/"),
            )
        ),
    ],
)
def test_gateway_logout(settings, client, auth_user, url, expected_redirect_url):
    """Logout ends the Django session, then goes to Open edX or the gateway"""
    settings.MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS = ["learn.odl.local"]
    headers = {}
    if auth_user is not None:
        client.force_login(auth_user)
        headers["HTTP_X_USERINFO"] = "present"

    resp = client.get(url, **headers)

    assert SESSION_KEY not in client.session

    assert resp.status_code == status.HTTP_302_FOUND
    assert resp.headers["Location"] == expected_redirect_url


def test_gateway_login(gateway_client):
    """Test that a user the gateway logged in is onboarded once, then sent on"""
    user = UserFactory.create(user_profile__completed_onboarding=False)
    url = f"{reverse('gateway-login')}?{urlencode({'next': '/cart/'})}"
    headers = {"HTTP_X_USERINFO": userinfo_header(user)}

    first = gateway_client.get(url, **headers)
    second = gateway_client.get(url, **headers)

    assert "create-profile" in first.url
    assert parse_qs(urlparse(first.url).query)["next"] == ["/cart/"]
    assert second.url == "/cart/"


def test_gateway_logout_round_trip(settings, gateway_client, user):
    """
    Test each leg of a logout as the gateway sends it

    Open edX frames the second leg while the gateway session is still open, so
    the middleware logs the user back in before the view runs.
    """
    headers = {
        "HTTP_X_USERINFO": userinfo_header(user),
        "HTTP_X_FORWARDED_PROTO": "https",
    }
    next_cookie = settings.MITOL_APIGATEWAY_LOGOUT_NEXT_COOKIE_NAME

    to_openedx = gateway_client.get("/logout?next=/cart/", **headers)
    assert to_openedx.url.startswith(settings.LOGOUT_REDIRECT_URL)
    assert SESSION_KEY not in gateway_client.session

    to_gateway = gateway_client.get("/logout?no_redirect=1", **headers)
    assert to_gateway.url == settings.MITOL_APIGATEWAY_LOGOUT_URL
    assert to_gateway.cookies[next_cookie]["secure"]
    assert SESSION_KEY not in gateway_client.session

    # The gateway session is gone once Keycloak sends the browser back.
    returned = gateway_client.get("/logout?no_redirect=1")
    assert returned.url == "http://mitxonline.odl.local/"
    assert returned.cookies[next_cookie].value == ""


def test_next_must_be_https_behind_the_gateway(settings, client, user):
    """Test that the gateway's X-Forwarded-Proto header marks a request secure"""
    settings.MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS = ["learn.odl.local"]
    user.user_profile.completed_onboarding = True
    user.user_profile.save()
    client.force_login(user)
    url = f"{reverse('gateway-login')}?next=http://learn.odl.local/x"

    assert client.get(url).url == "http://learn.odl.local/x"
    assert client.get(url, HTTP_X_FORWARDED_PROTO="https").url == "/dashboard"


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
        # An off-site `next` is rejected, not followed.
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
