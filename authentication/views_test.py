"""Tests for authentication views"""

from urllib.parse import parse_qs, urlparse

import pytest
import requests
import responses
from django.urls import reverse
from oauth2_provider.models import Application

from openedx.constants import OPENEDX_SIGN_IN_REGISTRATION_TIMEOUT_SECONDS
from users.factories import UserFactory

OPENEDX_URL = "https://openedx.odl.local"
REDIRECT_URI = f"{OPENEDX_URL}/auth/complete/ol-oauth2/"


@pytest.mark.django_db
def test_well_known_openid_configuration(client, settings):
    """Test that .well-known/openid-configuration returns the right data"""
    settings.SITE_BASE_URL = "http://mitx-online.local"
    resp = client.get("/.well-known/openid-configuration")
    assert resp.json() == {
        "issuer": "http://mitx-online.local",
        "authorization_endpoint": "http://mitx-online.local/oauth2/authorize/",
        "token_endpoint": "http://mitx-online.local/oauth2/token/",
        "userinfo_endpoint": "http://mitx-online.local/api/v0/userinfo/",
    }


@pytest.fixture
def openedx_application(settings):
    """The OAuth client Open edX signs users in with"""
    settings.OPENEDX_BASE_REDIRECT_URL = OPENEDX_URL
    # created by the openedx app's first migration
    application = Application.objects.get(name=settings.OPENEDX_OAUTH_APP_NAME)
    application.redirect_uris = REDIRECT_URI
    application.save()
    return application


def _authorize_params(application, **overrides):
    """Build the parameters Open edX sends to the authorize endpoint"""
    return {
        "client_id": application.client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "user:read",
        "state": "abc",
        **overrides,
    }


def _assert_code_issued(response):
    """Assert that the client was sent an authorization code"""
    assert response.status_code == 302
    assert response.url.startswith(REDIRECT_URI)
    assert parse_qs(urlparse(response.url).query)["code"]


# django-oauth-toolkit looks the Application up more than once per request.
@pytest.mark.skip_nplusone_check
@pytest.mark.django_db
class TestOpenedxAuthorizationView:
    """Tests for OpenedxAuthorizationView"""

    @pytest.fixture(autouse=True)
    def mock_create(self, mocker):
        """Mock the Open edX account creation"""
        return mocker.patch("authentication.views.create_edx_user")

    @pytest.mark.parametrize(
        "openedx_user",
        [
            {"openedx_user": None},
            {
                "openedx_user__edx_username": None,
                "openedx_user__has_been_synced": False,
            },
            {"openedx_user__has_been_synced": False},
        ],
    )
    @pytest.mark.parametrize("edx_error", [None, Exception("edX is down")])
    def test_creates_missing_edx_user(
        self, client, openedx_application, mock_create, openedx_user, edx_error
    ):
        """
        A signed-in user with no Open edX account gets one before the code is
        issued. A failure to create it does not block the sign-in.
        """
        mock_create.side_effect = edx_error
        user = UserFactory.create(**openedx_user)
        client.force_login(user)

        response = client.get(
            reverse("oauth2_provider:authorize"), _authorize_params(openedx_application)
        )

        mock_create.assert_called_once_with(
            user, timeout=OPENEDX_SIGN_IN_REGISTRATION_TIMEOUT_SECONDS
        )
        _assert_code_issued(response)

    @pytest.mark.parametrize("allow", [True, False])
    def test_approval_form(self, client, openedx_application, mock_create, allow):
        """With an approval step, the account is created only once the user approves"""
        openedx_application.skip_authorization = False
        openedx_application.save()
        client.force_login(UserFactory.create(openedx_user=None))
        params = _authorize_params(openedx_application)
        url = reverse("oauth2_provider:authorize")

        assert client.get(url, params).status_code == 200
        mock_create.assert_not_called()

        client.post(url, {**params, **({"allow": "Authorize"} if allow else {})})
        assert mock_create.called is allow

    def test_existing_edx_user(self, client, openedx_application, mock_create):
        """A user who already has an Open edX account does not wait on Open edX"""
        client.force_login(UserFactory.create())

        response = client.get(
            reverse("oauth2_provider:authorize"), _authorize_params(openedx_application)
        )

        mock_create.assert_not_called()
        _assert_code_issued(response)

    def test_other_client(self, client, openedx_application, mock_create):
        """A user signing in to another OAuth client is not given an Open edX account"""
        redirect_uri = "https://mitxonline.odl.local/staff-dashboard/oauth2/login/"
        openedx_application.redirect_uris = redirect_uri
        openedx_application.save()
        client.force_login(UserFactory.create(openedx_user=None))

        response = client.get(
            reverse("oauth2_provider:authorize"),
            _authorize_params(openedx_application, redirect_uri=redirect_uri),
        )

        mock_create.assert_not_called()
        assert "code=" in response.url

    @pytest.mark.parametrize(
        ("method", "signed_in", "overrides"),
        [
            # A prefetch or link check
            ("head", True, {}),
            ("get", False, {}),
            ("get", True, {"client_id": "unknown"}),
            ("get", True, {"redirect_uri": "https://evil.example/"}),
        ],
    )
    def test_leaves_edx_alone(  # noqa: PLR0913
        self, client, openedx_application, mock_create, method, signed_in, overrides
    ):
        """No account is created unless a valid client is about to get a code"""
        if signed_in:
            client.force_login(UserFactory.create(openedx_user=None))

        getattr(client, method)(
            reverse("oauth2_provider:authorize"),
            _authorize_params(openedx_application, **overrides),
        )

        mock_create.assert_not_called()


@pytest.mark.skip_nplusone_check
@pytest.mark.django_db
@responses.activate
@pytest.mark.parametrize(
    "registration_response",
    [
        {"body": requests.exceptions.ReadTimeout()},
        {"json": {"error_code": "duplicate-email-username"}, "status": 409},
    ],
)
def test_authorize_continues_when_edx_registration_fails(
    client, settings, caplog, openedx_application, registration_response
):
    """An Open edX registration that hangs or is rejected is logged and does not block the sign-in"""
    registration = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        **registration_response,
    )
    client.force_login(UserFactory.create(openedx_user=None))

    response = client.get(
        reverse("oauth2_provider:authorize"), _authorize_params(openedx_application)
    )

    assert registration.call_count == 1
    assert (
        registration.calls[0].request.req_kwargs["timeout"]
        == OPENEDX_SIGN_IN_REGISTRATION_TIMEOUT_SECONDS
    )
    _assert_code_issued(response)
    assert "their sign-in there may fail" in caplog.text
