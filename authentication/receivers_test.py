"""Tests for the API gateway login and its signal receivers."""

import pytest
from django.contrib.auth import SESSION_KEY
from django.core.cache import caches
from django.test import RequestFactory

from authentication.gateway_test_utils import b64json, userinfo, userinfo_header
from authentication.receivers import decode_id_token_header, get_session_auth_time
from b2b.factories import OrganizationPageFactory
from main.constants import B2B_USER_ORG_MEMBERSHIP_CACHE
from users.factories import UserFactory
from users.models import User

pytestmark = [pytest.mark.django_db]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        # APISIX format: base64-encoded JSON claims
        (b64json({"auth_time": 100, "iat": 200}), {"auth_time": 100, "iat": 200}),
        # Raw JWT, unpadded URL-safe payload
        (
            f"{b64json({'alg': 'none'}, urlsafe=True).rstrip('=')}."
            f"{b64json({'iat': 200}, urlsafe=True).rstrip('=')}.sig",
            {"iat": 200},
        ),
        ("not base64 at all!", None),
        (b64json(["not", "a", "dict"]), None),
        (None, None),
    ],
)
def test_decode_id_token_header(header, expected):
    """Test that we can read the claims out of the X-ID-Token header."""

    headers = {"HTTP_X_ID_TOKEN": header} if header is not None else {}
    request = RequestFactory().get("/", **headers)

    assert decode_id_token_header(request) == expected


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"auth_time": 100, "iat": 200}, 100),
        ({"iat": 200}, 200),
        ({"sid": "abc"}, None),
        ({"auth_time": "garbage"}, None),
    ],
)
def test_get_session_auth_time(claims, expected):
    """Test that we prefer auth_time and fall back to iat."""

    request = RequestFactory().get("/", HTTP_X_ID_TOKEN=b64json(claims))

    assert get_session_auth_time(request) == expected


CURRENT_USER_URL = "/api/v0/users/current_user/"
ORG_ID = "6c1a3d9e-2b55-4c4e-9f0a-2d7c2f5a1b11"


@pytest.fixture
def mocked_reconcile(mocker):
    """Mock the org reconciliation."""

    return mocker.patch("authentication.receivers.reconcile_user_orgs")


@pytest.mark.parametrize("has_id_token", [True, False])
@pytest.mark.parametrize(
    ("claims", "expected_orgs"),
    [
        ({"organization": {"Some Org": {"id": ORG_ID}}}, [ORG_ID]),
        ({"organization": {}}, []),
        ({}, []),
    ],
)
def test_login_reconciles_orgs(  # noqa: PLR0913
    mocked_reconcile,
    gateway_client,
    django_capture_on_commit_callbacks,
    claims,
    expected_orgs,
    has_id_token,
):
    """Test that a gateway login passes the orgs and session auth time along."""

    user = UserFactory.create()
    headers = {"HTTP_X_USERINFO": b64json({**userinfo(user), **claims})}
    if has_id_token:
        headers["HTTP_X_ID_TOKEN"] = b64json({"auth_time": 12345, "iat": 23456})

    with django_capture_on_commit_callbacks(execute=True):
        gateway_client.get(CURRENT_USER_URL, **headers)

    mocked_reconcile.assert_called_once_with(
        user, expected_orgs, session_auth_time=12345 if has_id_token else None
    )


def test_login_syncs_org_membership(gateway_client, django_capture_on_commit_callbacks):
    """Test that the userinfo's orgs are added, and removed once it drops them."""

    org = OrganizationPageFactory.create(sso_organization_id=ORG_ID)
    user = UserFactory.create()

    for organization, expected in [({org.name: {"id": ORG_ID}}, [org]), ({}, [])]:
        claims = {**userinfo(user), "organization": organization}
        with django_capture_on_commit_callbacks(execute=True):
            gateway_client.get(CURRENT_USER_URL, HTTP_X_USERINFO=b64json(claims))

        assert list(user.b2b_organizations.all()) == expected


def test_failed_reconcile_does_not_block_login(
    mocked_reconcile, gateway_client, django_capture_on_commit_callbacks
):
    """Test that the user is still logged in if their orgs can't be reconciled."""

    mocked_reconcile.side_effect = ValueError("boom")
    user = UserFactory.create()

    with django_capture_on_commit_callbacks(execute=True):
        response = gateway_client.get(
            CURRENT_USER_URL, HTTP_X_USERINFO=userinfo_header(user)
        )

    mocked_reconcile.assert_called_once()
    assert response.json()["id"] == user.id


def test_failed_org_add_does_not_keep_removed_org(
    mocker, gateway_client, django_capture_on_commit_callbacks
):
    """Test that a user loses a removed org even if adding another one fails."""

    old_org = OrganizationPageFactory.create()
    new_org = OrganizationPageFactory.create(sso_organization_id=ORG_ID)
    user = UserFactory.create()
    user.b2b_organizations.add(old_org)
    caches["redis"].set(
        B2B_USER_ORG_MEMBERSHIP_CACHE.format(user.global_id),
        [(str(old_org.sso_organization_id), True)],
    )
    mocker.patch(
        "b2b.models.OrganizationPage.add_user_contracts", side_effect=ValueError("boom")
    )
    claims = {**userinfo(user), "organization": {new_org.name: {"id": ORG_ID}}}

    with django_capture_on_commit_callbacks(execute=True):
        gateway_client.get(CURRENT_USER_URL, HTTP_X_USERINFO=b64json(claims))

    assert list(user.b2b_organizations.all()) == []
    cache_key = B2B_USER_ORG_MEMBERSHIP_CACHE.format(user.global_id)
    assert caches["redis"].get(cache_key) is None


def test_unknown_user_is_created(
    mocked_reconcile, gateway_client, django_capture_on_commit_callbacks
):
    """Test that an unknown user gets an account with a profile and address."""

    new_user = UserFactory.build()

    with django_capture_on_commit_callbacks(execute=True):
        gateway_client.get(CURRENT_USER_URL, HTTP_X_USERINFO=userinfo_header(new_user))

    user = User.objects.get(global_id=new_user.global_id)
    assert (user.username, user.email) == (new_user.username, new_user.email)
    assert user.user_profile.completed_onboarding is False
    assert user.legal_address is not None
    mocked_reconcile.assert_called_once()


def test_missing_header_ends_gateway_session(mocked_reconcile, gateway_client):
    """Test that the Django session ends with the gateway session."""

    gateway_client.get(
        CURRENT_USER_URL, HTTP_X_USERINFO=userinfo_header(UserFactory.create())
    )
    assert SESSION_KEY in gateway_client.session

    gateway_client.get(CURRENT_USER_URL)

    assert SESSION_KEY not in gateway_client.session


def test_gateway_keeps_session_for_same_user(
    settings, mocked_reconcile, gateway_client, django_capture_on_commit_callbacks
):
    """
    Test that repeat requests from the same gateway user keep the session.

    USERNAME_FIELD is username while the gateway matches on global_id, so
    without the library's same-user check every request would log the user
    out and back in, flushing the session and rewriting last_login.
    """

    user = UserFactory.create()
    headers = {"HTTP_X_USERINFO": userinfo_header(user)}

    first = gateway_client.get(CURRENT_USER_URL, **headers)
    assert first.json()["id"] == user.id
    session_cookie = gateway_client.cookies[settings.SESSION_COOKIE_NAME].value
    user.refresh_from_db()
    last_login = user.last_login

    with django_capture_on_commit_callbacks(execute=True):
        second = gateway_client.get(CURRENT_USER_URL, **headers)

    assert second.json()["id"] == user.id
    assert settings.SESSION_COOKIE_NAME not in second.cookies
    assert gateway_client.cookies[settings.SESSION_COOKIE_NAME].value == session_cookie
    user.refresh_from_db()
    assert user.last_login == last_login
    # The signal is still sent mid-session, so org membership keeps syncing
    mocked_reconcile.assert_called_once()


def test_gateway_replaces_session_for_different_user(mocked_reconcile, gateway_client):
    """Test that a different gateway user replaces the existing session."""

    first_user, second_user = UserFactory.create_batch(2)

    gateway_client.get(CURRENT_USER_URL, HTTP_X_USERINFO=userinfo_header(first_user))
    assert gateway_client.session[SESSION_KEY] == str(first_user.pk)

    response = gateway_client.get(
        CURRENT_USER_URL, HTTP_X_USERINFO=userinfo_header(second_user)
    )

    assert response.json()["id"] == second_user.id
    assert gateway_client.session[SESSION_KEY] == str(second_user.pk)
