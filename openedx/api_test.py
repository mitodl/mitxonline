"""Courseware API tests"""

# pylint: disable=redefined-outer-name
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, call, patch
from urllib.parse import parse_qsl

import factory
import pytest
import requests
import responses
from django.contrib.auth import get_user_model
from django.core.cache import cache, caches
from django.core.exceptions import ImproperlyConfigured
from edx_api.course_detail.models import CourseMode
from edx_api.course_runs.exceptions import CourseRunAPIError
from edx_api.enrollments import CourseEnrollmentsV2
from edx_api.enrollments.models import Enrollments
from freezegun import freeze_time
from mitol.common.utils.datetime import now_in_utc
from mitol.common.utils.user import _reformat_for_username, usernameify
from oauth2_provider.models import AccessToken, Application
from oauthlib.common import generate_token
from requests.exceptions import HTTPError
from rest_framework import status

from courses.factories import (
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    EnrollmentModeFactory,
)
from main.test_utils import MockHttpError, MockResponse
from openedx.api import (
    ACCESS_TOKEN_HEADER_NAME,
    OPENEDX_AUTH_DEFAULT_TTL_IN_SECONDS,
    OPENEDX_NOTIFICATION_PREFERENCES_PATH,
    OPENEDX_OAUTH2_ACCESS_TOKEN_PATH,
    _is_permanent_enrollment_failure,
    bulk_retire_edx_users,
    create_edx_auth_token,
    create_edx_user,
    create_user,
    enroll_in_edx_course_runs,
    existing_edx_enrollment,
    generate_unique_username,
    get_edx_api_client,
    get_edx_api_course_list_client,
    get_edx_api_enrollments_client,
    get_edx_course_outline,
    get_edx_retirement_service_client,
    get_notification_preferences,
    get_valid_edx_api_auth,
    process_course_run_clone,
    push_edx_modes_from_run,
    reconcile_edx_username,
    repair_all_faulty_openedx_users,
    repair_faulty_edx_user,
    repair_faulty_openedx_users,
    retry_failed_edx_enrollments,
    subscribe_to_edx_course_emails,
    sync_courserun_upgrade_deadline_to_edx,
    sync_enrollments_with_edx,
    unenroll_edx_course_run,
    unsubscribe_from_edx_course_emails,
    update_edx_user_email,
    update_edx_user_name,
    update_edx_user_profile,
    update_notification_preference,
)
from openedx.constants import (
    EDX_DEFAULT_ENROLLMENT_MODE,
    EDX_ENROLLMENT_AUDIT_MODE,
    EDX_ENROLLMENT_VERIFIED_MODE,
    OPENEDX_CREATE_USER_LOCK_WAIT_SECONDS,
    OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES,
    OPENEDX_JWT_EXPIRY_MARGIN_SECONDS,
    OPENEDX_REPAIR_GRACE_PERIOD_MINS,
    OPENEDX_USERNAME_MAX_LEN,
    PLATFORM_EDX,
    UpgradeDeadlineSyncResult,
)
from openedx.exceptions import (
    EdxApiCourseOutlineError,
    EdxApiEmailSettingsErrorException,
    EdxApiEnrollErrorException,
    EdxApiNotificationPreferencesError,
    EdxApiUserUpdateError,
    EdxEnrollmentsJwtError,
    NoEdxApiAuthError,
    OpenEdXOAuth2Error,
    OpenEdxUserMissingError,
    UnknownEdxApiEmailSettingsException,
    UnknownEdxApiEnrollException,
    UserNameUpdateFailedException,
)
from openedx.factories import OpenEdxApiAuthFactory, OpenEdxUserFactory
from openedx.models import CourseRunClone, OpenEdxApiAuth, OpenEdxUser
from openedx.utils import SyncResult
from users.factories import UserFactory

User = get_user_model()
pytestmark = [pytest.mark.django_db]


@pytest.fixture
def application(settings):
    """Test data and settings needed for create_edx_user tests"""
    settings.OPENEDX_OAUTH_APP_NAME = "test_app_name"
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_OAUTH_PROVIDER = "test_provider"
    settings.MITX_ONLINE_REGISTRATION_ACCESS_TOKEN = "access_token"  # noqa: S105
    return Application.objects.create(
        name=settings.OPENEDX_OAUTH_APP_NAME,
        user=None,
        client_type="confidential",
        authorization_grant_type="authorization-code",
        skip_authorization=True,
    )


def test_create_user(user, mocker):
    """Test that create_user calls the correct APIs"""
    mock_create_edx_user = mocker.patch("openedx.api.create_edx_user")
    mock_create_edx_auth_token = mocker.patch("openedx.api.create_edx_auth_token")
    create_user(user)
    mock_create_edx_user.assert_called_with(user, None)
    mock_create_edx_auth_token.assert_called_with(user)


@pytest.mark.parametrize(
    ("flag_enabled", "create_edx_user_raises", "create_auth_token_raises"),
    [
        (True, True, False),  # Flag enabled, create_edx_user fails -> no error
        (True, False, True),  # Flag enabled, create_auth_token fails -> no error
        (True, True, True),  # Flag enabled, both fail -> no error
        (False, False, False),  # Flag disabled, nothing fails -> no error
        (True, False, False),  # Flag enabled, nothing fails -> no error
    ],
)
def test_create_user_ignore_edx_failures_flag(  # noqa: PLR0913
    user,
    mocker,
    settings,
    flag_enabled,
    create_edx_user_raises,
    create_auth_token_raises,
):
    """
    Test that create_user respects the IGNORE_EDX_FAILURES feature flag
    when edX API calls fail.
    """
    from main import features  # noqa: PLC0415

    # Mock the FEATURES dict for IGNORE_EDX_FAILURES
    mocker.patch.dict(
        settings.FEATURES,
        {features.IGNORE_EDX_FAILURES: flag_enabled},
    )

    mock_create_edx_user = mocker.patch("openedx.api.create_edx_user")
    mock_create_edx_auth_token = mocker.patch("openedx.api.create_edx_auth_token")
    mocker.patch("openedx.api.log.exception")

    if create_edx_user_raises:
        mock_create_edx_user.side_effect = Exception("edX user creation failed")

    if create_auth_token_raises:
        mock_create_edx_auth_token.side_effect = Exception("Auth token creation failed")

    # When flag is enabled, should not raise even if APIs fail
    create_user(user)

    mock_create_edx_user.assert_called_with(user, None)
    # create_edx_auth_token should only be called if create_edx_user didn't raise
    # or if we caught the exception
    if not create_edx_user_raises or flag_enabled:
        mock_create_edx_auth_token.assert_called_with(user)


def test_create_user_ignore_edx_failures_flag_disabled_raises(user, mocker, settings):
    """
    Test that create_user raises exception when IGNORE_EDX_FAILURES is disabled
    and edX API calls fail.
    """
    from main import features  # noqa: PLC0415

    # Mock the FEATURES dict with IGNORE_EDX_FAILURES disabled
    mocker.patch.dict(
        settings.FEATURES,
        {features.IGNORE_EDX_FAILURES: False},
    )

    mock_create_edx_user = mocker.patch("openedx.api.create_edx_user")
    mock_create_edx_user.side_effect = Exception("edX user creation failed")

    with pytest.raises(Exception, match="edX user creation failed"):
        create_user(user)


@responses.activate
@pytest.mark.parametrize(
    "has_been_synced",
    [pytest.param(True, id="synced:true"), pytest.param(False, id="synced:false")],
)
@pytest.mark.parametrize("access_token_count", [0, 1, 3])
@pytest.mark.parametrize(
    "provided_username",
    ["test_username", None],
)
@pytest.mark.parametrize(
    "missing_username",
    [
        pytest.param(True, id="missing_username:true"),
        pytest.param(False, id="missing_username:false"),
    ],
)
def test_create_edx_user(  # noqa: PLR0913
    settings,
    application,
    has_been_synced,
    access_token_count,
    provided_username,
    missing_username,
):
    """Test that create_edx_user makes a request to create an edX user"""
    if has_been_synced and missing_username:
        pytest.skip("Invalidation combination")

    user = UserFactory.create(openedx_user__has_been_synced=has_been_synced)
    openedx_user = user.openedx_users.first()
    if missing_username:
        openedx_user.edx_username = None
        openedx_user.save()

    original_username = user.edx_username
    resp1 = responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/mobile/v0.5/my_user_info",
        json={},
        status=status.HTTP_200_OK,
    )
    resp2 = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )

    for _ in range(access_token_count):
        AccessToken.objects.create(
            user=user,
            application=application,
            token=generate_token(),
            expires=now_in_utc() + timedelta(hours=1),
        )

    if provided_username:
        create_edx_user(user, provided_username)
    else:
        create_edx_user(user)

    # An AccessToken should be created during execution
    created_access_token = AccessToken.objects.filter(application=application).last()

    assert resp1.call_count == (1 if has_been_synced else 0)

    if not has_been_synced:
        assert resp2.call_count == 1

        assert (
            resp2.calls[0].request.headers[ACCESS_TOKEN_HEADER_NAME]
            == settings.MITX_ONLINE_REGISTRATION_ACCESS_TOKEN
        )
        expected_request_body = {
            "email": user.email,
            "name": user.name,
            "provider": settings.OPENEDX_OAUTH_PROVIDER,
            "access_token": created_access_token.token,
            "country": user.legal_address.country if user.legal_address else None,
            "year_of_birth": (
                str(user.user_profile.year_of_birth) if user.user_profile else None
            ),
            "gender": user.user_profile.gender if user.user_profile else None,
            "honor_code": "True",
        }
        if not missing_username:
            expected_request_body["username"] = original_username
        elif provided_username:
            expected_request_body["username"] = provided_username
        else:
            expected_request_body["username"] = usernameify(
                user.name, user.email, OPENEDX_USERNAME_MAX_LEN
            )
        assert dict(parse_qsl(resp2.calls[0].request.body)) == expected_request_body
    else:
        assert resp2.call_count == 0

    assert OpenEdxUser.objects.filter(
        user=user, platform=PLATFORM_EDX, has_been_synced=True
    ).exists()

    if provided_username and missing_username:
        assert user.openedx_users.first().edx_username == provided_username
    elif provided_username and not missing_username:
        assert user.openedx_users.first().edx_username == original_username


@pytest.mark.usefixtures("application")
@responses.activate
def test_create_edx_user_without_address_or_profile(settings):
    """A user with no LegalAddress or UserProfile row still gets an edX user"""
    user = UserFactory.create(
        legal_address=None, user_profile=None, openedx_user__has_been_synced=False
    )
    registration = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )

    assert create_edx_user(user) is True

    body = dict(parse_qsl(registration.calls[0].request.body))
    assert body["email"] == user.email
    assert "country" not in body
    assert "year_of_birth" not in body
    assert (
        registration.calls[0].request.req_kwargs["timeout"]
        == settings.EDX_API_CLIENT_TIMEOUT
    )


@pytest.mark.usefixtures("application")
@responses.activate
def test_create_edx_user_timeout_covers_duplicate_email_fix(settings):
    """The caller's timeout applies to registration and to the duplicate email fix"""
    user = UserFactory.create(openedx_user__has_been_synced=False)
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json={"error_code": "duplicate-email"},
        status=status.HTTP_409_CONFLICT,
    )
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/api/lti-user-fix/",
        status=status.HTTP_400_BAD_REQUEST,
    )

    assert create_edx_user(user, timeout=7) is False

    assert [c.request.req_kwargs["timeout"] for c in responses.calls] == [7, 7]


@pytest.mark.usefixtures("application")
@responses.activate
def test_create_edx_user_releases_lock_when_already_synced(mocker):
    """The lock is released when another process synced the user while we waited for it"""
    user = UserFactory.create(openedx_user__has_been_synced=False)
    lock = mocker.patch("openedx.api.get_redis_lock").return_value

    def sync_elsewhere(**_):
        user.openedx_users.update(has_been_synced=True)
        return True

    lock.acquire.side_effect = sync_elsewhere

    assert create_edx_user(user) is True

    lock.release.assert_called_once_with()
    assert len(responses.calls) == 0


@pytest.mark.usefixtures("application")
@responses.activate
def test_create_edx_user_logs_failed_existence_check(mocker, settings):
    """A failed edX user lookup is logged instead of swallowed"""
    patched_log_warning = mocker.patch("openedx.api.log.warning")
    user = UserFactory.create(openedx_user__has_been_synced=True)
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/mobile/v0.5/my_user_info",
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )
    registration = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )

    assert create_edx_user(user) is True

    patched_log_warning.assert_called_once_with(
        "_edx_user_exists: could not verify edX user for: %s", user.id, exc_info=True
    )
    assert registration.call_count == 0


@responses.activate
@pytest.mark.usefixtures("application")
@pytest.mark.parametrize(
    "error_data",
    [
        {"error_code": "duplicate-email"},
        {
            "error_code": "duplicate-email-username",
            "username_suggestions": [],
        },
    ],
)
@pytest.mark.parametrize(
    "lti_fix_response_status",
    [
        status.HTTP_200_OK,
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
    ],
)
def test_create_edx_user_409_errors(settings, error_data, lti_fix_response_status):
    """Test that create_edx_user handles a 409 response from the edX API
    1. If the error is duplicate-email, it should call the LTI fix endpoint
    2. If the LTI fix endpoint returns 200, the user should be marked as synced
    3. If the LTI fix endpoint returns non-200, the user should be marked as having a sync error
    """
    user = UserFactory.create(
        openedx_user__has_been_synced=False,
    )

    resp1 = responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/mobile/v0.5/my_user_info",
        json={},
        status=status.HTTP_200_OK,
    )
    resp2 = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=error_data,
        status=status.HTTP_409_CONFLICT,
    )
    resp3 = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/api/lti-user-fix/",
        json={},
        status=lti_fix_response_status,
    )

    create_edx_user(user)

    is_duplicate_email = error_data.get("error_code") == "duplicate-email"

    assert resp1.call_count == 0
    if is_duplicate_email:
        assert (
            resp2.call_count == 2
            if lti_fix_response_status == status.HTTP_200_OK
            else 1
        )
        assert resp3.call_count == 1
    else:
        assert resp2.call_count == 1
        assert resp3.call_count == 0

    user.refresh_from_db()

    edx_user = user.openedx_users.first()

    assert edx_user.has_been_synced is False
    assert edx_user.has_sync_error is True
    assert edx_user.sync_error_data == error_data


@responses.activate
@pytest.mark.usefixtures("application")
@pytest.mark.parametrize(
    (
        "username_suggestions",
        "base_username",
        "expected_username_pattern",
        "test_description",
        "edx_username_conflicts",
    ),
    [
        (
            ["openedx-generated-username"],
            "testuser",
            lambda username: username == "openedx-generated-username",
            "with OpenEdX suggestions",
            False,
        ),
        (
            [],
            "José",
            lambda username: (
                username.startswith("José_") and len(username) > len("José")
            ),
            "with empty suggestions (non-ASCII fallback)",
            False,
        ),
        (
            [],
            "José",
            lambda username: (
                username.startswith("José_") and len(username) > len("José")
            ),
            "with empty suggestions (non-ASCII fallback)",
            True,
        ),
    ],
)
def test_create_edx_user_conflict(  # noqa: PLR0913
    settings,
    username_suggestions,
    base_username,
    expected_username_pattern,
    test_description,
    edx_username_conflicts,
):
    """Test that create_edx_user handles a 409 response from the edX API"""
    user = UserFactory.create(
        openedx_user__has_been_synced=False,
        openedx_user__desired_edx_username=base_username,
    )
    if edx_username_conflicts:
        UserFactory.create(
            openedx_user__edx_username=base_username,
        )

    resp1 = responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/mobile/v0.5/my_user_info",
        json={},
        status=status.HTTP_200_OK,
    )
    resp2 = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json={
            "error_code": "duplicate-username",
            "username_suggestions": username_suggestions,
        },
        status=status.HTTP_409_CONFLICT,
    )

    resp3 = responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )
    cached_username = user.edx_username

    create_edx_user(user)

    assert resp1.call_count == 0
    assert resp2.call_count == 1
    assert resp3.call_count == 1

    edx_user = user.openedx_users.first()

    assert edx_user.has_been_synced is True
    assert expected_username_pattern(edx_user.edx_username), (
        f"Username {edx_user.edx_username} doesn't match expected pattern for {test_description}"
    )
    assert user.edx_username != cached_username
    assert user.edx_username == edx_user.edx_username


@responses.activate
@pytest.mark.usefixtures("application")
def test_create_edx_user_conflict_suggested_username_taken_locally(settings):
    """
    When edX suggests a username that is already taken locally
    in MITx Online (e.g., jeff_8 exists in OpenEdxUser), the app must not blindly
    use it (which would cause a UniqueViolation). Instead it should skip that
    suggestion and fall back to generating a locally unique username.
    """
    user = UserFactory.create(
        openedx_user__has_been_synced=False,
        openedx_user__desired_edx_username="jeff",
    )
    # Simulate jeff_8 already existing locally in MITx Online
    UserFactory.create(openedx_user__edx_username="jeff_8")

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/mobile/v0.5/my_user_info",
        json={},
        status=status.HTTP_200_OK,
    )
    # edX returns a 409 with its only suggestion being jeff_8, which is already taken locally
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json={
            "error_code": "duplicate-username",
            "username_suggestions": ["jeff_8"],
        },
        status=status.HTTP_409_CONFLICT,
    )
    # Second registration attempt with the locally-generated username succeeds
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )

    create_edx_user(user)

    user.refresh_from_db()
    edx_user = user.openedx_users.first()

    assert edx_user.has_been_synced is True
    # Must not have used the locally-conflicting suggestion
    assert edx_user.edx_username != "jeff_8"
    # Should have generated a username based on the base username
    assert edx_user.edx_username.startswith("jeff_")


@pytest.mark.parametrize(
    ("base_username", "expected_prefix"),
    [
        ("testuser", "testuser_"),
        ("José", "José_"),
        ("user123", "user123_"),
    ],
)
def test_generate_unique_username(base_username, expected_prefix):
    """Test that generate_unique_username generates unique usernames"""

    username = generate_unique_username(base_username)
    assert username.startswith(expected_prefix)
    assert len(username) > len(base_username)


@responses.activate
@pytest.mark.parametrize(
    "open_edx_user_record_exists,open_edx_user_record_has_been_synced",  # noqa: PT006
    list(itertools.product([True, False], [True, False])),
)
def test_create_edx_user_for_user_not_synced_with_edx(
    mocker,
    settings,
    user,
    open_edx_user_record_exists,
    open_edx_user_record_has_been_synced,
):
    """Test that create_edx_user validates the user record on Edx if an OpenEdxUser record already exists."""

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )
    user.openedx_users.update(has_been_synced=open_edx_user_record_has_been_synced)

    mock_client = mocker.MagicMock()
    mock_client.user_info.get_user_info = mocker.Mock(
        side_effect=Exception if not open_edx_user_record_exists else None,
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)

    user_created_in_edx = create_edx_user(user)

    assert OpenEdxUser.objects.get(user=user).has_been_synced is True
    assert user_created_in_edx is not (
        open_edx_user_record_exists and open_edx_user_record_has_been_synced
    )


@responses.activate
@freeze_time("2019-03-24 11:50:36")
def test_create_edx_auth_token(settings):
    """Tests create_edx_auth_token makes the expected incantations to create a OpenEdxApiAuth"""
    refresh_token = "abc123"  # noqa: S105
    access_token = "def456"  # noqa: S105
    code = "ghi789"

    user = UserFactory.create(no_openedx_api_auth=True)

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{settings.OPENEDX_SOCIAL_LOGIN_PATH}",
        status=status.HTTP_200_OK,
    )
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/authorize",
        headers={"Location": f"{settings.SITE_BASE_URL}/_/auth/complete?code={code}"},
        status=status.HTTP_302_FOUND,
    )
    responses.add(
        responses.GET,
        f"{settings.SITE_BASE_URL}/_/auth/complete",
        status=status.HTTP_200_OK,
    )
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json=dict(  # noqa: C408
            refresh_token=refresh_token, access_token=access_token, expires_in=3600
        ),
        status=status.HTTP_200_OK,
    )

    create_edx_auth_token(user)

    assert len(responses.calls) == 4
    assert dict(parse_qsl(responses.calls[3].request.body)) == dict(  # noqa: C408
        code=code,
        grant_type="authorization_code",
        client_id=settings.OPENEDX_API_CLIENT_ID,
        client_secret=settings.OPENEDX_API_CLIENT_SECRET,
        redirect_uri=f"{settings.SITE_BASE_URL}/_/auth/complete",
    )

    assert OpenEdxApiAuth.objects.filter(user=user).exists()

    auth = OpenEdxApiAuth.objects.get(user=user)

    assert auth.refresh_token == refresh_token
    assert auth.access_token == access_token
    assert auth.access_token_expires_on == now_in_utc() + timedelta(
        minutes=59, seconds=50
    )


@responses.activate
def test_update_edx_user_email(settings):
    """Tests update_edx_user_email makes the expected incantations to update the user"""
    user = UserFactory.create(openedx_user__has_been_synced=False)

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/user_api/v1/account/registration/",
        json=dict(success=True),  # noqa: C408
        status=status.HTTP_200_OK,
    )

    create_edx_user(user)

    openedx_user_qs = OpenEdxUser.objects.filter(user=user)
    assert openedx_user_qs.exists()
    assert openedx_user_qs.first().user.email != "abc@example.com"

    user.email = "abc@example.com"
    user.save()

    code = "ghi789"
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{settings.OPENEDX_SOCIAL_LOGIN_PATH}",
        status=status.HTTP_200_OK,
    )
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/authorize",
        headers={"Location": f"{settings.SITE_BASE_URL}/_/auth/complete?code={code}"},
        status=status.HTTP_302_FOUND,
    )
    responses.add(
        responses.GET,
        f"{settings.SITE_BASE_URL}/_/auth/complete",
        status=status.HTTP_200_OK,
    )

    update_edx_user_email(user)

    assert len(responses.calls) == 4
    assert OpenEdxUser.objects.get(user=user).user.email == "abc@example.com"


@responses.activate
@freeze_time("2019-03-24 11:50:36")
def test_get_valid_edx_api_auth_unexpired():
    """Tests get_valid_edx_api_auth returns the current record if it is valid long enough"""
    auth = OpenEdxApiAuthFactory.create()

    updated_auth = get_valid_edx_api_auth(auth.user)

    assert updated_auth is not None
    assert updated_auth.refresh_token == auth.refresh_token
    assert updated_auth.access_token == auth.access_token
    assert updated_auth.access_token_expires_on == auth.access_token_expires_on


@responses.activate
@freeze_time("2019-03-24 11:50:36")
def test_get_valid_edx_api_auth_expired(settings):
    """Tests get_valid_edx_api_auth fetches and updates the auth credentials if expired"""
    auth = OpenEdxApiAuthFactory.create(expired=True)
    refresh_token = "abc123"  # noqa: S105
    access_token = "def456"  # noqa: S105

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json=dict(  # noqa: C408
            refresh_token=refresh_token, access_token=access_token, expires_in=3600
        ),
        status=status.HTTP_200_OK,
    )

    updated_auth = get_valid_edx_api_auth(auth.user)

    assert updated_auth is not None
    assert len(responses.calls) == 1
    assert dict(parse_qsl(responses.calls[0].request.body)) == dict(  # noqa: C408
        refresh_token=auth.refresh_token,
        grant_type="refresh_token",
        client_id=settings.OPENEDX_API_CLIENT_ID,
        client_secret=settings.OPENEDX_API_CLIENT_SECRET,
    )

    assert updated_auth.refresh_token == refresh_token
    assert updated_auth.access_token == access_token
    # plus expires_in, minutes 10 seconds
    assert updated_auth.access_token_expires_on == now_in_utc() + timedelta(
        minutes=59, seconds=50
    )


@responses.activate
@freeze_time("2019-03-24 11:50:36")
def test_get_valid_edx_api_auth_invalid_grant_reauthorizes(mocker, settings, caplog):
    """Tests that a refresh token rejected as invalid_grant is replaced

    Such a token can never be refreshed again, so the only recovery is re-running the
    full authorization flow to obtain a new pair.
    """
    # openedx.api snapshots this setting into a module constant at import time, so the
    # constant is patched directly to keep the test independent of the local environment
    social_login_path = "/auth/login/mitxpro-oauth2/?auth_entry=login"
    mocker.patch("openedx.api.OPENEDX_SOCIAL_LOGIN_PATH", social_login_path)
    auth = OpenEdxApiAuthFactory.create(expired=True)
    stale_refresh_token = auth.refresh_token
    code = "ghi789"

    # the refresh attempt: edX has expired or revoked the stored refresh token
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json={"error": "invalid_grant"},
        status=status.HTTP_400_BAD_REQUEST,
    )
    # the full re-authorization flow that should follow
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{social_login_path}",
        status=status.HTTP_200_OK,
    )
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/authorize",
        headers={"Location": f"{settings.SITE_BASE_URL}/_/auth/complete?code={code}"},
        status=status.HTTP_302_FOUND,
    )
    responses.add(
        responses.GET,
        f"{settings.SITE_BASE_URL}/_/auth/complete",
        status=status.HTTP_200_OK,
    )
    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json=dict(  # noqa: C408
            refresh_token="new_refresh_token",  # noqa: S106
            access_token="new_access_token",  # noqa: S106
            expires_in=3600,
        ),
        status=status.HTTP_200_OK,
    )

    with caplog.at_level(logging.WARNING):
        updated_auth = get_valid_edx_api_auth(auth.user)

    assert updated_auth is not None
    assert updated_auth.refresh_token == "new_refresh_token"  # noqa: S105
    assert updated_auth.access_token == "new_access_token"  # noqa: S105
    # the failed refresh, then the 4 calls of the authorization_code flow
    assert len(responses.calls) == 5
    assert dict(parse_qsl(responses.calls[0].request.body)) == dict(  # noqa: C408
        refresh_token=stale_refresh_token,
        grant_type="refresh_token",
        client_id=settings.OPENEDX_API_CLIENT_ID,
        client_secret=settings.OPENEDX_API_CLIENT_SECRET,
    )
    assert (
        dict(parse_qsl(responses.calls[-1].request.body))["grant_type"]
        == "authorization_code"
    )
    assert OpenEdxApiAuth.objects.filter(user=auth.user).count() == 1
    assert "invalid_grant" in caplog.text


@pytest.mark.parametrize(
    ("body_kwargs", "response_status"),
    [
        # a 400 that is not invalid_grant: the OAuth application is misconfigured or we
        # built the request wrong, neither of which re-authorizing can fix
        ({"json": {"error": "unauthorized_client"}}, status.HTTP_400_BAD_REQUEST),
        ({"json": {"error": "invalid_request"}}, status.HTTP_400_BAD_REQUEST),
        # invalid_grant but not a 400, so the status is what rules it out -- our own
        # client credentials are wrong and every user would fail identically
        ({"json": {"error": "invalid_grant"}}, status.HTTP_401_UNAUTHORIZED),
        # bodies we cannot attribute to a dead token: not JSON at all, and JSON that is
        # not an object so there is no "error" to read
        (
            {"body": "<html><body>Bad Request</body></html>"},
            status.HTTP_400_BAD_REQUEST,
        ),
        ({"body": "invalid_grant"}, status.HTTP_400_BAD_REQUEST),
    ],
)
@responses.activate
def test_get_valid_edx_api_auth_unrecoverable_refresh_error_raises(
    settings, caplog, body_kwargs, response_status
):
    """Tests that only a 400 invalid_grant re-authorizes, and the rest surface"""
    auth = OpenEdxApiAuthFactory.create(expired=True)
    stale_refresh_token = auth.refresh_token

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        status=response_status,
        **body_kwargs,
    )

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPError):
        get_valid_edx_api_auth(auth.user)

    # no re-authorization was attempted and the credentials were left alone
    assert len(responses.calls) == 1
    auth.refresh_from_db()
    assert auth.refresh_token == stale_refresh_token
    # the response body is recorded, since the exception message carries only the status
    assert "failed unrecoverably" in caplog.text


@responses.activate
def test_get_valid_edx_api_auth_invalid_grant_unsynced_user_raises(settings):
    """Tests that a user with no synced Open edX account cannot be re-authorized

    create_edx_auth_token returns None for them, and a None auth must not leak out to
    callers that go straight on to read auth.access_token.
    """
    auth = OpenEdxApiAuthFactory.create(expired=True)
    auth.user.openedx_users.update(has_been_synced=False)

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json={"error": "invalid_grant"},
        status=status.HTTP_400_BAD_REQUEST,
    )

    with pytest.raises(NoEdxApiAuthError):
        get_valid_edx_api_auth(auth.user)


@responses.activate
def test_get_valid_edx_api_auth_keeps_tokens_when_reauthorization_fails(
    mocker, settings, caplog
):
    """Tests that a failed re-authorization leaves the user's existing auth record intact

    Re-authorizing is a multi-request flow against Open edX that does fail in practice,
    and the user must not be left with no credentials at all when it does.
    """
    social_login_path = "/auth/login/mitxpro-oauth2/?auth_entry=login"
    mocker.patch("openedx.api.OPENEDX_SOCIAL_LOGIN_PATH", social_login_path)
    auth = OpenEdxApiAuthFactory.create(expired=True)
    stale_refresh_token = auth.refresh_token

    responses.add(
        responses.POST,
        f"{settings.OPENEDX_API_BASE_URL}/oauth2/access_token",
        json={"error": "invalid_grant"},
        status=status.HTTP_400_BAD_REQUEST,
    )
    # the re-authorization flow falls over on its first leg
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{social_login_path}",
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )

    with caplog.at_level(logging.WARNING), pytest.raises(HTTPError):
        get_valid_edx_api_auth(auth.user)

    assert "Re-authorizing" in caplog.text
    # the clearing of the tokens was rolled back with the caller's transaction
    auth.refresh_from_db()
    assert auth.refresh_token == stale_refresh_token


def test_get_edx_api_client(mocker, settings, user):
    """Tests that get_edx_api_client returns an EdxApi client"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    auth = OpenEdxApiAuthFactory.build(user=user)
    mock_refresh = mocker.patch("openedx.api.get_valid_edx_api_auth", return_value=auth)
    client = get_edx_api_client(user)
    assert client.credentials["access_token"] == auth.access_token
    assert client.base_url == settings.OPENEDX_API_BASE_URL
    mock_refresh.assert_called_with(
        user, ttl_in_seconds=OPENEDX_AUTH_DEFAULT_TTL_IN_SECONDS
    )


@responses.activate
def test_get_edx_course_outline(settings):
    """Tests that get_edx_course_outline fetches and returns outline JSON."""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "outline_token"  # noqa: S105
    settings.OL_OPENEDX_COURSE_OUTLINE_URL = "/api/ol-course-outline/v0/{course_id}/"
    settings.EDX_API_CLIENT_TIMEOUT = 30

    course_id = "course-v1:OpenedX+DemoX+DemoCourse"
    encoded_course_id = "course-v1%3AOpenedX%2BDemoX%2BDemoCourse"
    expected_payload = {
        "course_id": course_id,
        "blocks": [{"id": "block-v1:demo+type@chapter+block@week1"}],
    }
    resp = responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/ol-course-outline/v0/{encoded_course_id}/",
        json=expected_payload,
        status=status.HTTP_200_OK,
    )

    result = get_edx_course_outline(course_id)

    assert result == expected_payload
    assert resp.call_count == 1
    assert (
        resp.calls[0].request.headers["Authorization"]
        == f"Bearer {settings.OPENEDX_SERVICE_WORKER_API_TOKEN}"
    )


@responses.activate
def test_get_edx_course_outline_http_error(settings):
    """Tests that get_edx_course_outline raises upstream error on failure response."""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "outline_token"  # noqa: S105
    settings.OL_OPENEDX_COURSE_OUTLINE_URL = "/api/ol-course-outline/v0/{course_id}/"

    course_id = "course-v1:OpenedX+DemoX+DemoCourse"
    encoded_course_id = "course-v1%3AOpenedX%2BDemoX%2BDemoCourse"
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/ol-course-outline/v0/{encoded_course_id}/",
        json={"detail": "Not found"},
        status=status.HTTP_404_NOT_FOUND,
    )

    with pytest.raises(EdxApiCourseOutlineError):
        get_edx_course_outline(course_id)


@responses.activate
def test_get_edx_course_outline_invalid_json(settings):
    """Tests that get_edx_course_outline raises invalid response for bad JSON."""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "outline_token"  # noqa: S105
    settings.OL_OPENEDX_COURSE_OUTLINE_URL = "/api/ol-course-outline/v0/{course_id}/"

    course_id = "course-v1:OpenedX+DemoX+DemoCourse"
    encoded_course_id = "course-v1%3AOpenedX%2BDemoX%2BDemoCourse"
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/ol-course-outline/v0/{encoded_course_id}/",
        body="not-json",
        content_type="text/plain",
        status=status.HTTP_200_OK,
    )

    with pytest.raises(EdxApiCourseOutlineError):
        get_edx_course_outline(course_id)


def test_get_edx_course_outline_missing_service_token(settings):
    """Tests that get_edx_course_outline requires OPENEDX_SERVICE_WORKER_API_TOKEN."""
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = None

    with pytest.raises(ImproperlyConfigured):
        get_edx_course_outline("course-v1:OpenedX+DemoX+DemoCourse")


def test_get_edx_api_client_not_synced_raises(mocker, user):
    """get_edx_api_client raises NoEdxApiAuthError when user is not synced and IGNORE_EDX_FAILURES is False"""
    mocker.patch("openedx.api.create_edx_auth_token", return_value=None)
    with pytest.raises(NoEdxApiAuthError):
        get_edx_api_client(user)


def test_get_edx_api_client_not_synced_ignore_failures(mocker, settings, user):
    """get_edx_api_client returns None when user is not synced and IGNORE_EDX_FAILURES is True"""
    settings.FEATURES = {"IGNORE_EDX_FAILURES": True}
    mocker.patch("openedx.api.create_edx_auth_token", return_value=None)
    assert get_edx_api_client(user) is None


def test_get_edx_retirement_service_client(mocker, settings):
    """Tests that get_edx_retirement_service_client returns an EdxApi client"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID = (
        "OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID"
    )
    settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET = (
        "OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET"  # noqa: S105
    )
    mock_resp = mocker.Mock()
    mock_resp.json.return_value = {"access_token": "an_access_token"}
    mock_resp.json.status_code = 200
    mock_resp.raise_for_status.side_effect = None
    mocker.patch("openedx.api.requests.post", return_value=mock_resp)
    client = get_edx_retirement_service_client()
    assert client.credentials["access_token"] == "an_access_token"  # noqa: S105
    assert client.base_url == settings.OPENEDX_API_BASE_URL


@pytest.mark.parametrize("has_client_credentials", [True, False])
def test_get_edx_api_course_list_client(mocker, settings, has_client_credentials):
    """
    get_edx_api_course_list_client uses a client-credentials JWT when the courses
    service worker is configured, and the static service worker token otherwise
    """
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "static_token"  # noqa: S105
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID = (
        "courses_client_id" if has_client_credentials else None
    )
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET = (
        "courses_client_secret" if has_client_credentials else None
    )
    mock_resp = mocker.Mock()
    mock_resp.json.return_value = {"access_token": "a_jwt"}
    mock_resp.raise_for_status.side_effect = None
    mock_post = mocker.patch("openedx.api.requests.post", return_value=mock_resp)

    course_list, using_jwt = get_edx_api_course_list_client()

    auth_header = course_list._requester.headers["Authorization"]  # noqa: SLF001
    assert using_jwt is has_client_credentials
    if has_client_credentials:
        assert auth_header == "jwt a_jwt"
        assert mock_post.call_args.kwargs["data"] == {
            "grant_type": "client_credentials",
            "client_id": "courses_client_id",
            "client_secret": "courses_client_secret",
            "token_type": "jwt",
        }
        assert mock_post.call_args.kwargs["timeout"] == settings.EDX_API_CLIENT_TIMEOUT
    else:
        assert auth_header == "Bearer static_token"
        mock_post.assert_not_called()


@pytest.fixture
def enrollments_v2_settings(settings):
    """Configure the enrollments service worker, which switches enrollments to v2"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID = "enrollments_client_id"
    settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET = (
        "enrollments_client_secret"  # noqa: S105
    )
    cache.clear()
    yield settings
    cache.clear()


def test_get_edx_api_enrollments_client_v1(mocker, settings):
    """Without the enrollments service worker, enrollments use v1 and the static token"""
    settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID = None
    settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET = None
    mock_post = mocker.patch("openedx.api.requests.post")
    mock_service_client = mocker.patch("openedx.api.get_edx_api_service_client")

    enrollments_client = get_edx_api_enrollments_client()

    assert enrollments_client == mock_service_client.return_value.enrollments
    mock_post.assert_not_called()


def test_get_edx_api_enrollments_client_v2(mocker, enrollments_v2_settings):
    """
    With the enrollments service worker, enrollments use v2 with a
    client-credentials JWT, which is reused until shortly before it expires
    """
    mock_resp = mocker.Mock()
    mock_resp.json.return_value = {"access_token": "a_jwt", "expires_in": 3600}
    mock_post = mocker.patch("openedx.api.requests.post", return_value=mock_resp)
    mock_cache_set = mocker.spy(cache, "set")

    clients = [get_edx_api_enrollments_client() for _ in range(2)]

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["data"] == {
        "grant_type": "client_credentials",
        "client_id": "enrollments_client_id",
        "client_secret": "enrollments_client_secret",
        "token_type": "jwt",
    }
    assert mock_cache_set.call_args.args[1:] == (
        "a_jwt",
        3600 - OPENEDX_JWT_EXPIRY_MARGIN_SECONDS,
    )
    for enrollments_client in clients:
        assert isinstance(enrollments_client, CourseEnrollmentsV2)
        assert enrollments_client.base_url == "http://example.com"
        assert enrollments_client.requester.headers["Authorization"] == "jwt a_jwt"


@pytest.mark.parametrize(
    ("method", "url", "body", "make_call"),
    [
        (
            responses.POST,
            CourseEnrollmentsV2.enrollment_url,
            {},
            lambda client: client.deactivate_enrollment(
                "course-v1:a+b+c", username="u"
            ),
        ),
        # A generator, so its request happens while the caller iterates
        (
            responses.GET,
            CourseEnrollmentsV2.enrollment_list_url,
            {"results": [], "next": None},
            lambda client: list(client.get_enrollments(usernames=["u"])),
        ),
    ],
)
@pytest.mark.parametrize(
    "second_attempt_status", [status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED]
)
@responses.activate
def test_get_edx_api_enrollments_client_v2_rejected_jwt(  # noqa: PLR0913
    enrollments_v2_settings, second_attempt_status, method, url, body, make_call
):
    """
    When edX rejects the cached JWT, the enrollments client drops it and retries
    the request once with a new one, which later requests reuse
    """
    token_url = f"http://example.com{OPENEDX_OAUTH2_ACCESS_TOKEN_PATH}"
    for access_token in ("rejected_jwt", "fresh_jwt"):
        responses.add(
            responses.POST,
            token_url,
            json={"access_token": access_token, "expires_in": 3600},
        )
    url = f"http://example.com{url}"
    for status_code in (
        status.HTTP_401_UNAUTHORIZED,
        second_attempt_status,
        status.HTTP_200_OK,
    ):
        responses.add(method, url, json=body, status=status_code)

    enrollments_client = get_edx_api_enrollments_client()
    if second_attempt_status == status.HTTP_401_UNAUTHORIZED:
        with pytest.raises(HTTPError):
            make_call(enrollments_client)
    else:
        make_call(enrollments_client)
        make_call(enrollments_client)

    assert [
        (
            api_call.request.url.split("?")[0],
            api_call.request.headers.get("Authorization"),
        )
        for api_call in responses.calls
    ] == [
        (token_url, None),
        (url, "jwt rejected_jwt"),
        (token_url, None),
        (url, "jwt fresh_jwt"),
        *(
            [(url, "jwt fresh_jwt")]
            if second_attempt_status == status.HTTP_200_OK
            else []
        ),
    ]
    assert cache.get("openedx_jwt:enrollments_client_id") == "fresh_jwt"


def test_enroll_in_edx_course_runs_v2(mocker, enrollments_v2_settings):
    """enroll_in_edx_course_runs uses one enrollments client for all the runs"""
    user = UserFactory.create()
    patched_enrollments_client = mocker.patch(
        "openedx.api.get_edx_api_enrollments_client"
    )
    enrollments_client = patched_enrollments_client.return_value
    enrollments_client.get_student_enrollments.return_value = Enrollments([])
    enrollments_client.create_student_enrollment.return_value = mocker.Mock(
        is_active=True
    )
    course_runs = CourseRunFactory.build_batch(2)

    enroll_in_edx_course_runs(user, course_runs)

    patched_enrollments_client.assert_called_once_with()
    assert enrollments_client.create_student_enrollment.call_args_list == [
        call(
            course_run.courseware_id,
            mode=EDX_DEFAULT_ENROLLMENT_MODE,
            username=user.edx_username,
            force_enrollment=True,
        )
        for course_run in course_runs
    ]


@pytest.mark.parametrize(
    "token_error",
    [
        requests.exceptions.ReadTimeout(),
        HTTPError(response=MockResponse("", status_code=status.HTTP_401_UNAUTHORIZED)),
        KeyError("access_token"),
    ],
)
def test_enroll_in_edx_course_runs_v2_token_failure(
    mocker, enrollments_v2_settings, token_error
):
    """
    A failed JWT request is raised as UnknownEdxApiEnrollException, which
    enrollment callers handle and which does not count against the retry cap
    """
    user = UserFactory.create()
    mocker.patch("openedx.api.get_edx_api_enrollments_client", side_effect=token_error)

    with pytest.raises(UnknownEdxApiEnrollException) as exc_info:
        enroll_in_edx_course_runs(user, CourseRunFactory.build_batch(2))

    assert exc_info.value.base_exc is token_error
    assert _is_permanent_enrollment_failure(exc_info.value) is False


def test_unenroll_edx_course_run_v2(mocker, enrollments_v2_settings):
    """unenroll_edx_course_run deactivates through the enrollments client"""
    run_enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
    patched_enrollments_client = mocker.patch(
        "openedx.api.get_edx_api_enrollments_client"
    )

    deactivated = unenroll_edx_course_run(run_enrollment)

    deactivate = patched_enrollments_client.return_value.deactivate_enrollment
    deactivate.assert_called_once_with(
        run_enrollment.run.courseware_id, username=run_enrollment.user.edx_username
    )
    assert deactivated == deactivate.return_value


@pytest.mark.parametrize(
    "token_error",
    [
        requests.exceptions.ReadTimeout(),
        HTTPError(response=MockResponse("", status_code=status.HTTP_401_UNAUTHORIZED)),
        KeyError("access_token"),
    ],
)
def test_unenroll_edx_course_run_v2_token_failure(
    mocker, enrollments_v2_settings, token_error
):
    """A failed JWT request is raised as UnknownEdxApiEnrollException, as when enrolling"""
    run_enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
    mocker.patch("openedx.api.get_edx_api_enrollments_client", side_effect=token_error)

    with pytest.raises(UnknownEdxApiEnrollException) as exc_info:
        unenroll_edx_course_run(run_enrollment)

    assert exc_info.value.base_exc is token_error


def _reject_jwt_and_fail_its_refresh(method, url, body):
    """
    Mock edX rejecting the first enrollments JWT, then refusing the request
    for a new one
    """
    token_url = f"http://example.com{OPENEDX_OAUTH2_ACCESS_TOKEN_PATH}"
    responses.add(
        responses.POST,
        token_url,
        json={"access_token": "rejected_jwt", "expires_in": 3600},
    )
    responses.add(responses.POST, token_url, status=status.HTTP_401_UNAUTHORIZED)
    responses.add(
        method,
        f"http://example.com{url}",
        json=body,
        status=status.HTTP_401_UNAUTHORIZED,
    )


@responses.activate
def test_unenroll_edx_course_run_v2_jwt_refresh_failure(enrollments_v2_settings):
    """
    A failed request for a new JWT after edX rejects the cached one is raised
    as UnknownEdxApiEnrollException, not as a 4xx from the enrollment call that
    would count against the enrollment's retries
    """
    run_enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
    _reject_jwt_and_fail_its_refresh(
        responses.POST, CourseEnrollmentsV2.enrollment_url, {}
    )

    with pytest.raises(UnknownEdxApiEnrollException) as exc_info:
        unenroll_edx_course_run(run_enrollment)

    assert isinstance(exc_info.value.base_exc, EdxEnrollmentsJwtError)
    assert _is_permanent_enrollment_failure(exc_info.value) is False


@pytest.mark.parametrize(
    ("failure", "expected_level"),
    [
        ("http_400", logging.ERROR),
        ("http_503", logging.WARNING),
        ("connection_error", logging.WARNING),
        ("timeout", logging.WARNING),
        ("missing_access_token", logging.ERROR),
        ("invalid_json", logging.ERROR),
    ],
)
def test_get_edx_api_course_list_client_falls_back_to_static_token(
    mocker, settings, caplog, failure, expected_level
):
    """
    If the client-credentials JWT can't be obtained, the course list client uses
    the static service worker token instead of failing. A 4xx from the token
    endpoint, or a response without a usable token, means the app is set up
    wrong, so it's logged as an error; other failures are logged as warnings. Neither log includes the client secret.
    """
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "static_token"  # noqa: S105
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID = "authorization_code_app"
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET = "a_client_secret"  # noqa: S105
    mock_resp = mocker.Mock()
    mock_resp.json.return_value = {"access_token": "a_jwt"}
    mock_post = mocker.patch("openedx.api.requests.post", return_value=mock_resp)
    if failure.startswith("http_"):
        mock_resp.raise_for_status.side_effect = HTTPError(
            response=mocker.Mock(status_code=int(failure.removeprefix("http_")))
        )
    elif failure == "connection_error":
        mock_post.side_effect = requests.ConnectionError
    elif failure == "timeout":
        mock_post.side_effect = requests.Timeout
    elif failure == "missing_access_token":
        mock_resp.json.return_value = {}
    else:
        mock_resp.json.side_effect = ValueError

    with caplog.at_level(logging.WARNING, logger="openedx.api"):
        course_list, using_jwt = get_edx_api_course_list_client()

    auth_header = course_list._requester.headers["Authorization"]  # noqa: SLF001
    assert auth_header == "Bearer static_token"
    assert using_jwt is False
    (record,) = caplog.records
    assert record.levelno == expected_level
    assert record.exc_info is None
    assert "a_client_secret" not in caplog.text


def test_get_edx_api_course_list_client_static_token_only(mocker, settings):
    """With use_jwt=False the course list client uses the static token without requesting a JWT"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "static_token"  # noqa: S105
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID = "courses_client_id"
    settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET = "courses_client_secret"  # noqa: S105
    mock_post = mocker.patch("openedx.api.requests.post")

    course_list, using_jwt = get_edx_api_course_list_client(use_jwt=False)

    assert using_jwt is False
    auth_header = course_list._requester.headers["Authorization"]  # noqa: SLF001
    assert auth_header == "Bearer static_token"
    mock_post.assert_not_called()


@pytest.mark.parametrize("has_edx_username", [True, False])
def test_enroll_in_edx_course_runs(settings, mocker, user, has_edx_username):
    """Tests that enroll_in_edx_course_runs uses the EdxApi client to enroll in course runs"""

    def mock_create_edx_user_request(open_edx_user, *_):
        """The call to _create_edx_user_request needs to set the synced flag."""

        open_edx_user.has_been_synced = True
        open_edx_user.save()
        return True

    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    mock_client = mocker.MagicMock()
    enroll_return_values = [
        mocker.Mock(is_active=True),
        mocker.Mock(is_active=False),
        mocker.Mock(is_active=True),
    ]
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        side_effect=enroll_return_values
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)
    if has_edx_username:
        mocker.patch("openedx.api.repair_faulty_edx_user", return_value=(None, None))
    mocker.patch(
        "openedx.api._create_edx_user_request", side_effect=mock_create_edx_user_request
    )
    course_runs = CourseRunFactory.build_batch(2)

    # Test to make sure reconcile_edx_username runs as expected.
    if not has_edx_username:
        user.openedx_users.all().delete()
        user.refresh_from_db()

    enroll_results = enroll_in_edx_course_runs(user, course_runs)

    mock_client.enrollments.create_student_enrollment.assert_any_call(
        course_runs[0].courseware_id,
        mode=EDX_DEFAULT_ENROLLMENT_MODE,
        username=user.edx_username,
        force_enrollment=True,
    )
    mock_client.enrollments.create_student_enrollment.assert_any_call(
        course_runs[1].courseware_id,
        mode=EDX_DEFAULT_ENROLLMENT_MODE,
        username=user.edx_username,
        force_enrollment=True,
    )
    assert enroll_results == [enroll_return_values[0], enroll_return_values[2]]

    if not has_edx_username:
        assert user.openedx_users.exists()


def test_enroll_in_edx_course_runs_skips_repair_when_already_synced(mocker):
    """
    enroll_in_edx_course_runs should not call repair_faulty_edx_user for a
    user who's already synced locally - repair's own check re-verifies
    existence against edX over HTTP even when nothing's wrong, so paying for
    that (plus the AccessToken/OpenEdxUser writes repair performs) on every
    enrollment call is wasted work for the common case.
    """
    user = UserFactory.create()  # has a synced openedx_user by default
    mock_client = mocker.MagicMock()
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        return_value=mocker.Mock(is_active=True)
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)
    patched_repair = mocker.patch("openedx.api.repair_faulty_edx_user")
    course_run = CourseRunFactory.build()

    enroll_in_edx_course_runs(user, [course_run])

    patched_repair.assert_not_called()


def test_enroll_in_edx_course_runs_repairs_when_not_synced(mocker):
    """
    enroll_in_edx_course_runs should still call repair_faulty_edx_user when
    the user isn't known to be synced locally - the self-heal behavior for a
    genuinely faulty user is preserved.
    """
    user = UserFactory.create(no_openedx_user=True)
    assert user.edx_username is None  # cached on the instance, as a caller would
    mock_client = mocker.MagicMock()
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        return_value=mocker.Mock(is_active=True)
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)

    def fake_repair(repaired_user):
        OpenEdxUserFactory.create(user=repaired_user, has_been_synced=True)

    patched_repair = mocker.patch(
        "openedx.api.repair_faulty_edx_user", side_effect=fake_repair
    )
    course_run = CourseRunFactory.build()

    enroll_in_edx_course_runs(user, [course_run])

    patched_repair.assert_called_once_with(user)
    assert (
        mock_client.enrollments.create_student_enrollment.call_args.kwargs["username"]
        == user.openedx_users.get().edx_username
    )


def test_enroll_in_edx_course_runs_reads_a_username_written_since_the_caller_cached_it(
    mocker,
):
    """
    establish_basket reads user.edx_username before the OpenEdxUser row exists
    and queues its creation; by the time the same instance reaches enrollment
    the row is there, and the enrollment must carry its username.
    """
    user = UserFactory.create(no_openedx_user=True)
    assert user.edx_username is None  # cached on the instance, as a caller would
    OpenEdxUserFactory.create(user=user, has_been_synced=True)  # the task's write
    mock_client = mocker.MagicMock()
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        return_value=mocker.Mock(is_active=True)
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)
    patched_repair = mocker.patch("openedx.api.repair_faulty_edx_user")
    course_run = CourseRunFactory.build()

    enroll_in_edx_course_runs(user, [course_run])

    patched_repair.assert_not_called()
    assert (
        mock_client.enrollments.create_student_enrollment.call_args.kwargs["username"]
        == user.openedx_users.get().edx_username
    )


def test_enroll_api_fail(mocker, user):
    """
    Tests that enroll_in_edx_course_runs raises an EdxApiEnrollErrorException if the request fails
    """
    mock_client = mocker.MagicMock()
    enrollment_response = MockResponse({"message": "no dice"}, status_code=401)
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        side_effect=HTTPError(response=enrollment_response)
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)
    mocker.patch("openedx.api.repair_faulty_edx_user", return_value=(None, None))
    course_run = CourseRunFactory.build()

    with pytest.raises(EdxApiEnrollErrorException):
        enroll_in_edx_course_runs(user, [course_run])


def test_enroll_pro_unknown_fail(settings, mocker, user):
    """
    Tests that enroll_in_edx_course_runs raises an UnknownEdxApiEnrollException if an unexpected exception
    is encountered
    """
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    mock_client = mocker.MagicMock()
    mock_client.enrollments.create_student_enrollment = mocker.Mock(
        side_effect=ValueError("Unexpected error")
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mocker.patch("openedx.api.repair_faulty_edx_user", return_value=(None, None))
    course_run = CourseRunFactory.build()

    with pytest.raises(UnknownEdxApiEnrollException):
        enroll_in_edx_course_runs(user, [course_run])


@pytest.mark.parametrize("exception_raised", [Exception("An error happened"), None])
def test_retry_failed_edx_enrollments(mocker, caplog, exception_raised):
    """
    Tests that retry_failed_edx_enrollments loops through enrollments that failed in edX
    and attempts to enroll them again
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        failed_enrollments = CourseRunEnrollmentFactory.create_batch(
            3, edx_enrolled=False, user__is_active=True
        )
        CourseRunEnrollmentFactory.create(edx_enrolled=False, user__is_active=False)
    patched_enroll_in_edx = mocker.patch(
        "openedx.api.enroll_in_edx_course_runs",
        side_effect=[None, exception_raised or None, None],
    )
    patched_log_exception = mocker.patch("openedx.api.log.exception")
    with caplog.at_level(logging.INFO):
        successful_enrollments = retry_failed_edx_enrollments()

    assert patched_enroll_in_edx.call_count == len(failed_enrollments)
    repaired_lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Repaired edX enrollment:")
    ]
    assert len(repaired_lines) == len(successful_enrollments)
    for enrollment in successful_enrollments:
        assert any(
            f"enrollment_id={enrollment.id} user={enrollment.user.id} "
            f"run={enrollment.run.courseware_id}" in line
            for line in repaired_lines
        )
    assert len(successful_enrollments) == (3 if exception_raised is None else 2)
    assert patched_log_exception.called == bool(exception_raised)
    if exception_raised:
        failed_enroll_user, failed_enroll_runs = patched_enroll_in_edx.call_args_list[
            1
        ][0]
        expected_successful_enrollments = [
            e
            for e in failed_enrollments
            if e.user != failed_enroll_user and e.run != failed_enroll_runs[0]
        ]
        assert {e.id for e in successful_enrollments} == {
            e.id for e in expected_successful_enrollments
        }
        for enrollment in successful_enrollments:
            assert enrollment.edx_emails_subscription is True


def test_retry_failed_enroll_grace_period(mocker):
    """
    Tests that retry_failed_edx_enrollments does not attempt to repair any enrollments that were recently created
    """
    now = now_in_utc()
    with freeze_time(now - timedelta(minutes=OPENEDX_REPAIR_GRACE_PERIOD_MINS - 1)):
        CourseRunEnrollmentFactory.create(edx_enrolled=False, user__is_active=True)
    with freeze_time(now - timedelta(minutes=OPENEDX_REPAIR_GRACE_PERIOD_MINS + 1)):
        older_enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False, user__is_active=True
        )
    patched_enroll_in_edx = mocker.patch("openedx.api.enroll_in_edx_course_runs")
    successful_enrollments = retry_failed_edx_enrollments()

    assert successful_enrollments == [older_enrollment]
    patched_enroll_in_edx.assert_called_once_with(
        older_enrollment.user, [older_enrollment.run], mode=EDX_ENROLLMENT_AUDIT_MODE
    )


def _permanent_enroll_error(user, course_run, status_code=status.HTTP_400_BAD_REQUEST):
    """Build an EdxApiEnrollErrorException wrapping the given HTTP status"""
    return EdxApiEnrollErrorException(
        user,
        course_run,
        HTTPError(
            response=MockResponse({"message": "no dice"}, status_code=status_code)
        ),
    )


def test_retry_failed_edx_enrollments_increments_retry_count(mocker):
    """A failed retry attempt from a permanent (4xx) error should bump edx_enrollment_retry_count by 1"""
    with freeze_time(now_in_utc() - timedelta(days=1)):
        enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False, user__is_active=True
        )
    mocker.patch(
        "openedx.api.enroll_in_edx_course_runs",
        side_effect=_permanent_enroll_error(enrollment.user, enrollment.run),
    )
    mocker.patch("openedx.api.log.exception")

    retry_failed_edx_enrollments()

    enrollment.refresh_from_db()
    assert enrollment.edx_enrollment_retry_count == 1


def test_retry_failed_edx_enrollments_counts_missing_openedx_user(mocker):
    """
    OpenEdxUserMissingError (repair_faulty_edx_user couldn't create/verify
    the user in edX) must count toward the retry cap - MITXONLINE-5Q0 shows
    this doesn't resolve itself on retry over 6+ months of repeated failures.
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False, user__is_active=True
        )
    mocker.patch(
        "openedx.api.enroll_in_edx_course_runs",
        side_effect=OpenEdxUserMissingError("user does not exist in OpenEdX"),
    )
    mocker.patch("openedx.api.log.exception")

    retry_failed_edx_enrollments()

    enrollment.refresh_from_db()
    assert enrollment.edx_enrollment_retry_count == 1


@pytest.mark.parametrize(
    "exception",
    [
        Exception("connection reset"),
        lambda user, run: EdxApiEnrollErrorException(
            user,
            run,
            HTTPError(
                response=MockResponse(
                    {"message": "unavailable"},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            ),
        ),
        lambda user, run: EdxApiEnrollErrorException(
            user,
            run,
            HTTPError(
                response=MockResponse(
                    {"message": "too many requests"},
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            ),
        ),
    ],
)
def test_retry_failed_edx_enrollments_does_not_count_transient_failures(
    mocker, exception
):
    """
    Transient/systemic failures (network errors, 5xx, 429 rate limiting) must
    not count against the retry cap - a single edX outage shouldn't be able
    to dead-letter every enrollment that gets retried during it.
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False, user__is_active=True
        )
    side_effect = (
        exception(enrollment.user, enrollment.run) if callable(exception) else exception
    )
    mocker.patch(
        "openedx.api.enroll_in_edx_course_runs",
        side_effect=side_effect,
    )
    mocker.patch("openedx.api.log.exception")

    retry_failed_edx_enrollments()

    enrollment.refresh_from_db()
    assert enrollment.edx_enrollment_retry_count == 0


def test_retry_failed_edx_enrollments_excludes_after_max_retries(mocker):
    """
    Once an enrollment has failed OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES times
    it must not be retried again automatically.
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        exhausted_enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False,
            user__is_active=True,
            edx_enrollment_retry_count=OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES,
        )
    patched_enroll_in_edx = mocker.patch("openedx.api.enroll_in_edx_course_runs")

    successful_enrollments = retry_failed_edx_enrollments()

    patched_enroll_in_edx.assert_not_called()
    assert successful_enrollments == []
    exhausted_enrollment.refresh_from_db()
    assert (
        exhausted_enrollment.edx_enrollment_retry_count
        == OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES
    )


def test_retry_failed_edx_enrollments_dead_letters_at_max_retries(mocker):
    """Reaching the retry cap should log a distinct give-up message"""
    with freeze_time(now_in_utc() - timedelta(days=1)):
        enrollment = CourseRunEnrollmentFactory.create(
            edx_enrolled=False,
            user__is_active=True,
            edx_enrollment_retry_count=OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES - 1,
        )
    mocker.patch(
        "openedx.api.enroll_in_edx_course_runs",
        side_effect=_permanent_enroll_error(enrollment.user, enrollment.run),
    )
    patched_log_exception = mocker.patch("openedx.api.log.exception")
    patched_log_warning = mocker.patch("openedx.api.log.warning")

    retry_failed_edx_enrollments()

    enrollment.refresh_from_db()
    assert (
        enrollment.edx_enrollment_retry_count == OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES
    )
    # permanent failures must not reach Sentry via log.exception - only the
    # give-up message, at WARNING, so it stays out of Sentry too
    patched_log_exception.assert_not_called()
    assert patched_log_warning.call_count == 2
    assert "Giving up" in patched_log_warning.call_args_list[-1][0][0]


@pytest.mark.parametrize(
    "no_openedx_user,no_edx_auth",  # noqa: PT006
    list(itertools.product([True, False], [True, False])),
)
def test_repair_faulty_edx_user(mocker, no_openedx_user, no_edx_auth):
    """
    Tests that repair_faulty_edx_user creates OpenEdxUser/OpenEdxApiAuth objects as necessary and
    returns flags that indicate what was created
    """
    user = UserFactory.create(
        no_openedx_user=no_openedx_user, no_openedx_api_auth=no_edx_auth
    )

    patched_create_edx_auth_token = mocker.patch("openedx.api.create_edx_auth_token")
    mocker.patch(
        "openedx.api.create_edx_user",
        return_value=True if no_openedx_user else False,  # noqa: SIM210
    )

    created_user, created_auth_token = repair_faulty_edx_user(user)

    if no_edx_auth:
        patched_create_edx_auth_token.assert_called_once_with(user)
    else:
        patched_create_edx_auth_token.assert_not_called()
    assert created_user is no_openedx_user
    assert created_auth_token is no_edx_auth


def _create_faulty_users():
    """Create a set of users that meet the criteria of being in a faulty state"""
    # these users shouldn't be picked up
    UserFactory.create()
    UserFactory.create(
        no_openedx_api_auth=True,
        openedx_user__has_been_synced=False,
        openedx_user__has_sync_error=True,
    )

    # same as the ones that get returned, but no last_login excludes them
    UserFactory.create(last_login=None, no_openedx_user=True)
    UserFactory.create(last_login=None, no_openedx_api_auth=True)
    UserFactory.create(last_login=None, openedx_user__has_been_synced=False)

    return [
        UserFactory.create(no_openedx_user=True),
        UserFactory.create(no_openedx_api_auth=True),
        UserFactory.create(openedx_user__has_been_synced=False),
    ]


def test_repair_all_faulty_openedx_users(mocker):
    """
    Tests that repair_faulty_openedx_users loops through all incorrectly configured Users, attempts to repair
    them, and continues iterating through the Users if an exception is raised
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        users = _create_faulty_users()

    patched_repair_users = mocker.patch(
        "openedx.api.repair_faulty_openedx_users",
    )

    repair_all_faulty_openedx_users()

    assert patched_repair_users.call_count == 1
    assert sorted(patched_repair_users.call_args.args[0], key=lambda u: u.id) == sorted(
        users, key=lambda u: u.id
    )


@pytest.mark.parametrize("exception_raised", [MockHttpError, Exception, None])
def test_repair_faulty_openedx_users(mocker, exception_raised):
    """
    Tests that repair_faulty_openedx_users loops through all incorrectly configured Users, attempts to repair
    them, and continues iterating through the Users if an exception is raised
    """
    with freeze_time(now_in_utc() - timedelta(days=1)):
        users = _create_faulty_users()

    patched_log_exception = mocker.patch("openedx.api.log.exception")
    patched_repair_user = mocker.patch(
        "openedx.api.repair_faulty_edx_user",
        side_effect=[
            (True, True),
            # Function should continue executing if an exception is thrown
            exception_raised or (True, True),
            (True, True),
        ],
    )
    repair_faulty_openedx_users(users)

    assert patched_repair_user.call_count == len(users), (
        patched_repair_user.call_args_list
    )

    assert patched_log_exception.called == bool(exception_raised)

    for user in users:
        patched_repair_user.assert_any_call(user)


def test_retry_users_grace_period(mocker):
    """
    Tests that repair_all_faulty_openedx_users does not attempt to repair any users that were recently created
    """
    now = now_in_utc()
    with freeze_time(now - timedelta(minutes=OPENEDX_REPAIR_GRACE_PERIOD_MINS - 1)):
        _create_faulty_users()
    with freeze_time(now - timedelta(minutes=OPENEDX_REPAIR_GRACE_PERIOD_MINS + 1)):
        users_to_repair = _create_faulty_users()
    patched_repair_users = mocker.patch("openedx.api.repair_faulty_openedx_users")

    repair_all_faulty_openedx_users()

    assert patched_repair_users.call_count == 1

    assert sorted(patched_repair_users.call_args.args[0], key=lambda u: u.id) == sorted(
        users_to_repair, key=lambda u: u.id
    )


def test_unenroll_edx_course_run(mocker):
    """Tests that unenroll_edx_course_run makes a call to unenroll in edX via the API client"""
    mock_client = mocker.MagicMock()
    run_enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
    courseware_id = run_enrollment.run.courseware_id
    username = run_enrollment.user.edx_username
    enroll_return_value = mocker.Mock(
        json={"course_id": courseware_id, "user": username}
    )
    mock_client.enrollments.deactivate_enrollment = mocker.Mock(
        return_value=enroll_return_value
    )
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)
    deactivated_enrollment = unenroll_edx_course_run(run_enrollment)

    mock_client.enrollments.deactivate_enrollment.assert_called_once_with(
        courseware_id, username=username
    )
    assert deactivated_enrollment == enroll_return_value


def test_update_user_edx_name(mocker, user):
    """Test that update_edx_user makes a call to update update_user_name in edX via API client"""
    user.name = "Test Name"
    mock_client = mocker.MagicMock()
    update_name_return_value = mocker.Mock(
        json={"name": user.name, "username": user.edx_username, "email": user.email}
    )
    mock_client.user_info.update_user_name = mocker.Mock(
        return_value=update_name_return_value
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    updated_user = update_edx_user_name(user)
    mock_client.user_info.update_user_name.assert_called_once_with(
        user.edx_username, user.name
    )
    assert update_name_return_value == updated_user


@pytest.mark.parametrize(
    "client_exception_raised,expected_exception",  # noqa: PT006
    [
        [MockHttpError, UserNameUpdateFailedException],  # noqa: PT007
        [ValueError, UserNameUpdateFailedException],  # noqa: PT007
        [Exception, UserNameUpdateFailedException],  # noqa: PT007
    ],
)
def test_update_edx_user_name_failure(
    mocker, client_exception_raised, expected_exception, user
):
    """Tests that update_edx_user_name translates exceptions raised by the API client"""
    mock_client = mocker.MagicMock()
    mock_client.user_info.update_user_name = mocker.Mock(
        side_effect=client_exception_raised
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    with pytest.raises(expected_exception):
        update_edx_user_name(user)


def test_update_edx_user_name_creates_missing_auth(mocker, user):
    """
    Regression test: update_edx_user_name should succeed even when the user had no
    OpenEdxApiAuth record beforehand.  The auth is now created transparently inside
    get_edx_api_client (which calls create_edx_auth_token as a safety net), so
    update_edx_user_name itself no longer needs to handle NoEdxApiAuthError.
    """
    mock_client = mocker.MagicMock()
    update_name_return_value = mocker.Mock(
        json={"name": user.name, "username": user.edx_username, "email": user.email}
    )
    mock_client.user_info.update_user_name = mocker.Mock(
        return_value=update_name_return_value
    )

    mock_get_edx_api_client = mocker.patch(
        "openedx.api.get_edx_api_client",
        return_value=mock_client,
    )

    result = update_edx_user_name(user)

    mock_get_edx_api_client.assert_called_once_with(user)
    mock_client.user_info.update_user_name.assert_called_once_with(
        user.edx_username, user.name
    )
    assert result == update_name_return_value


def test_update_edx_user_name_not_synced(mocker, user):
    """update_edx_user_name returns None without calling edX when user is not yet synced"""
    mocker.patch("openedx.api.get_edx_api_client", return_value=None)
    result = update_edx_user_name(user)
    assert result is None


def test_update_edx_user_name_not_synced_raises(mocker, user):
    """update_edx_user_name propagates NoEdxApiAuthError when user is not synced and IGNORE_EDX_FAILURES is False"""
    mocker.patch(
        "openedx.api.get_edx_api_client", side_effect=NoEdxApiAuthError("not synced")
    )
    with pytest.raises(NoEdxApiAuthError):
        update_edx_user_name(user)


def test_sync_enrollments_with_edx_active(mocker, user):
    """sync_enrollments_with_edx should update the 'active' property of existing enrollment records"""
    courseware_ids = [
        "course-v1:abc",
        "course-v1:def",
        "course-v1:ghi",
    ]
    CourseRunEnrollmentFactory.create_batch(
        3,
        user=user,
        run__courseware_id=factory.Iterator(courseware_ids),
        active=factory.Iterator([True, False, False]),
    )
    edx_active_flags = (False, True, False)
    mock_client = mocker.MagicMock()
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mock_client.enrollments.get_student_enrollments = mocker.Mock(
        return_value=mocker.Mock(
            enrollments={
                courseware_id: mocker.Mock(is_active=edx_active_flag)
                for courseware_id, edx_active_flag in zip(
                    courseware_ids, edx_active_flags
                )
            }
        )
    )
    results = sync_enrollments_with_edx(user)
    updated_enrollments = (
        user.courserunenrollment_set(manager="all_objects")
        .filter(run__courseware_id__in=courseware_ids)
        .order_by("run__courseware_id")
    )
    assert [
        (enrollment.run.courseware_id, enrollment.active)
        for enrollment in updated_enrollments
    ] == [
        ("course-v1:abc", False),
        ("course-v1:def", True),
        ("course-v1:ghi", False),
    ]
    assert len(results.created) == 0
    assert len(results.reactivated) == 1
    assert len(results.deactivated) == 1


def test_sync_enrollments_with_edx_new(mocker, user):
    """sync_enrollments_with_edx should create new enrollment records if they exist in edX but not locally"""
    run_id_1 = "course-v1:abc"
    run_id_2 = "course-v1:def"
    CourseRunFactory.create_batch(
        2, courseware_id=factory.Iterator([run_id_1, run_id_2])
    )
    mock_client = mocker.MagicMock()
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    mock_client.enrollments.get_student_enrollments = mocker.Mock(
        return_value=mocker.Mock(
            enrollments={
                run_id_1: mocker.Mock(is_active=True),
                run_id_2: mocker.Mock(is_active=False),
            }
        )
    )
    results = sync_enrollments_with_edx(user)
    user_enrollments = user.courserunenrollment_set(manager="all_objects").order_by(
        "run__courseware_id"
    )
    assert [
        (enrollment.run.courseware_id, enrollment.active)
        for enrollment in user_enrollments
    ] == [
        (run_id_1, True),
        (run_id_2, False),
    ]
    assert len(results.created) == 2


def test_sync_enrollments_with_edx_missing(mocker, user):
    """sync_enrollments_with_edx log an error if enrollments exist locally but not in edX"""
    CourseRunEnrollmentFactory.create(user=user, active=True)
    mock_client = mocker.MagicMock()
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    patched_log_error = mocker.patch("openedx.api.log.error")
    mock_client.enrollments.get_student_enrollments = mocker.Mock(
        return_value=mocker.Mock(enrollments={})
    )
    results = sync_enrollments_with_edx(user)
    patched_log_error.assert_called_once()
    assert results == SyncResult()


def test_sync_enrollments_with_edx_v2(mocker, enrollments_v2_settings, user):
    """
    With the v2 enrollment API, sync_enrollments_with_edx lists the user's
    enrollments with the service worker's client instead of the user's own token
    """
    run = CourseRunFactory.create()
    patched_user_client = mocker.patch("openedx.api.get_edx_api_client")
    patched_enrollments_client = mocker.patch(
        "openedx.api.get_edx_api_enrollments_client"
    )
    patched_enrollments_client.return_value.get_student_enrollments.return_value = (
        mocker.Mock(enrollments={run.courseware_id: mocker.Mock(is_active=True)})
    )

    results = sync_enrollments_with_edx(user)

    patched_user_client.assert_not_called()
    patched_enrollments_client.return_value.get_student_enrollments.assert_called_once_with(
        username=user.edx_username
    )
    assert [enrollment.run for enrollment in results.created] == [run]


@pytest.mark.parametrize(
    ("status_code", "skipped"),
    [
        (status.HTTP_429_TOO_MANY_REQUESTS, True),
        (status.HTTP_503_SERVICE_UNAVAILABLE, False),
    ],
)
def test_sync_enrollments_with_edx_v2_rate_limited(
    mocker, enrollments_v2_settings, user, status_code, skipped
):
    """
    With the v2 enrollment API, a rate-limited sync is skipped, since every
    learner's sync shares the service user's throttle; other errors still raise
    """
    CourseRunEnrollmentFactory.create(user=user, active=True)
    http_error = HTTPError(response=MockResponse("", status_code=status_code))
    mocker.patch(
        "openedx.api.get_edx_api_enrollments_client"
    ).return_value.get_student_enrollments.side_effect = http_error

    if skipped:
        assert sync_enrollments_with_edx(user) == SyncResult()
    else:
        with pytest.raises(HTTPError):
            sync_enrollments_with_edx(user)


@pytest.mark.parametrize(
    "token_error",
    [
        requests.exceptions.ConnectionError(),
        HTTPError(response=MockResponse("", status_code=status.HTTP_401_UNAUTHORIZED)),
        KeyError("access_token"),
    ],
)
def test_sync_enrollments_with_edx_v2_token_failure(
    mocker, enrollments_v2_settings, user, token_error
):
    """
    With the v2 enrollment API, a failed JWT request is logged and the sync is
    skipped, as when it is rate limited
    """
    CourseRunEnrollmentFactory.create(user=user, active=True)
    mocker.patch("openedx.api.get_edx_api_enrollments_client", side_effect=token_error)
    patched_log = mocker.patch("openedx.api.log")

    assert sync_enrollments_with_edx(user) == SyncResult()
    patched_log.exception.assert_called_once()


@responses.activate
def test_sync_enrollments_with_edx_v2_jwt_refresh_failure(
    mocker, enrollments_v2_settings, user
):
    """
    With the v2 enrollment API, a failed request for a new JWT after edX
    rejects the cached one is logged and the sync is skipped
    """
    CourseRunEnrollmentFactory.create(user=user, active=True)
    _reject_jwt_and_fail_its_refresh(
        responses.GET, CourseEnrollmentsV2.enrollment_url, {}
    )
    patched_log = mocker.patch("openedx.api.log")

    assert sync_enrollments_with_edx(user) == SyncResult()
    patched_log.exception.assert_called_once()


def test_sync_enrollments_with_edx_v2_not_synced(mocker, enrollments_v2_settings, user):
    """With the v2 enrollment API, a user edX doesn't know yet is skipped without calling edX"""
    user.openedx_users.update(has_been_synced=False)
    patched_enrollments_client = mocker.patch(
        "openedx.api.get_edx_api_enrollments_client"
    )

    assert sync_enrollments_with_edx(user) == SyncResult()
    patched_enrollments_client.assert_not_called()


def test_sync_enrollments_with_edx_not_synced(mocker, user):
    """sync_enrollments_with_edx returns an empty SyncResult without calling edX when client is None"""
    CourseRunEnrollmentFactory.create(user=user, active=True)
    mocker.patch("openedx.api.get_edx_api_client", return_value=None)
    result = sync_enrollments_with_edx(user)
    assert result == SyncResult()


def test_subscribe_to_edx_course_emails(mocker, user):
    """Tests that subscribe_to_edx_course_emails makes a call to subscribe for course emails in edX via api client"""
    mock_client = mocker.MagicMock()
    run_enrollment = CourseRunEnrollmentFactory()
    courseware_id = run_enrollment.run.courseware_id
    subscribe_return_value = mocker.Mock(json={"course_id": courseware_id})
    mock_client.email_settings.subscribe = mocker.Mock(
        return_value=subscribe_return_value
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    subscribe_to_course_emails = subscribe_to_edx_course_emails(
        user, run_enrollment.run
    )

    mock_client.email_settings.subscribe.assert_called_once_with(courseware_id)
    assert subscribe_to_course_emails == subscribe_return_value


def test_subscribe_to_edx_course_emails_not_synced(mocker, user):
    """subscribe_to_edx_course_emails returns None without calling edX when client is None"""
    run_enrollment = CourseRunEnrollmentFactory()
    mocker.patch("openedx.api.get_edx_api_client", return_value=None)
    result = subscribe_to_edx_course_emails(user, run_enrollment.run)
    assert result is None


@pytest.mark.parametrize(
    "client_exception_raised, expected_exception",  # noqa: PT006
    [
        [MockHttpError, EdxApiEmailSettingsErrorException],  # noqa: PT007
        [ValueError, UnknownEdxApiEmailSettingsException],  # noqa: PT007
        [Exception, UnknownEdxApiEmailSettingsException],  # noqa: PT007
    ],
)
def test_subscribe_to_edx_course_emails_failure(
    mocker, user, client_exception_raised, expected_exception
):
    """Tests that subscribe_to_edx_course_emails translates exceptions raised by api client"""
    mock_client = mocker.MagicMock()
    run_enrollment = CourseRunEnrollmentFactory()
    mock_client.email_settings.subscribe = mocker.Mock(
        side_effect=client_exception_raised
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)

    with pytest.raises(expected_exception):
        subscribe_to_edx_course_emails(user, run_enrollment.run)


def test_unsubscribe_from_edx_course_emails(mocker, user):
    """Tests that unsubscribe_from_edx_course_emails makes a call to unsubscribe for course emails in edX via api client"""
    mock_client = mocker.MagicMock()
    run_enrollment = CourseRunEnrollmentFactory()
    courseware_id = run_enrollment.run.courseware_id
    unsubscribe_return_value = mocker.Mock(json={"courseware_id": courseware_id})
    mock_client.email_settings.unsubscribe = mocker.Mock(
        return_value=unsubscribe_return_value
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)
    unsubscribe_to_course_emails = unsubscribe_from_edx_course_emails(
        user, run_enrollment.run
    )

    mock_client.email_settings.unsubscribe.assert_called_once_with(courseware_id)
    assert unsubscribe_to_course_emails == unsubscribe_return_value


def test_unsubscribe_from_edx_course_emails_not_synced(mocker, user):
    """unsubscribe_from_edx_course_emails returns None without calling edX when client is None"""
    run_enrollment = CourseRunEnrollmentFactory()
    mocker.patch("openedx.api.get_edx_api_client", return_value=None)
    result = unsubscribe_from_edx_course_emails(user, run_enrollment.run)
    assert result is None


@pytest.mark.parametrize(
    "client_exception_raised, expected_exception",  # noqa: PT006
    [
        (MockHttpError, EdxApiEmailSettingsErrorException),
        (ValueError, UnknownEdxApiEmailSettingsException),
        (Exception, UnknownEdxApiEmailSettingsException),
    ],
)
def test_unsubscribe_from_edx_course_emails_failure(
    mocker, user, client_exception_raised, expected_exception
):
    """Tests that unsubscribe_from_edx_course_emails translates exception raised by api client"""
    mock_client = mocker.MagicMock()
    run_enrollment = CourseRunEnrollmentFactory()
    mock_client.email_settings.unsubscribe = mocker.Mock(
        side_effect=client_exception_raised
    )
    mocker.patch("openedx.api.get_edx_api_client", return_value=mock_client)

    with pytest.raises(expected_exception):
        unsubscribe_from_edx_course_emails(user, run_enrollment.run)


@pytest.mark.parametrize(
    "edx_enrollment_is_active, edx_enrollment_mode, enrollment_mode_to_match, enrollment_is_active_to_match, existing_edx_enrollment_found",  # noqa: PT006
    [
        (True, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, True),
        (False, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, False),
        (True, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE, True, False),
        (True, EDX_ENROLLMENT_VERIFIED_MODE, EDX_ENROLLMENT_VERIFIED_MODE, True, True),
        (
            False,
            EDX_ENROLLMENT_VERIFIED_MODE,
            EDX_ENROLLMENT_VERIFIED_MODE,
            True,
            False,
        ),
        (True, EDX_ENROLLMENT_VERIFIED_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, False),
        (True, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, False, False),
        (True, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE, False, False),
    ],
)
def test_existing_edx_enrollment(  # noqa: PLR0913
    mocker,
    user,
    edx_enrollment_is_active,
    edx_enrollment_mode,
    enrollment_mode_to_match,
    enrollment_is_active_to_match,
    existing_edx_enrollment_found,
):
    """existing_edx_enrollment should return enrollments matching parameters provided."""
    run_id = "course-v1:abc"
    mock_client = mocker.MagicMock()
    mocker.patch("openedx.api.get_edx_api_service_client", return_value=mock_client)

    mock_client.enrollments.get_enrollments = mocker.Mock(
        return_value=[
            mocker.Mock(mode=edx_enrollment_mode, is_active=edx_enrollment_is_active)
        ]
    )

    if existing_edx_enrollment_found:
        assert (
            existing_edx_enrollment(
                user,
                run_id,
                enrollment_mode_to_match,
                is_active=enrollment_is_active_to_match,
            )
            is not None
        )
    else:
        assert (
            existing_edx_enrollment(
                user,
                run_id,
                enrollment_mode_to_match,
                is_active=enrollment_is_active_to_match,
            )
            is None
        )


@pytest.mark.parametrize(
    ("edx_is_active", "edx_mode", "mode", "is_active", "found"),
    [
        (True, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, True),
        (False, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, False, True),
        (False, EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, False),
        (True, EDX_ENROLLMENT_VERIFIED_MODE, EDX_ENROLLMENT_AUDIT_MODE, True, False),
    ],
)
@responses.activate
def test_existing_edx_enrollment_v2(  # noqa: PLR0913
    enrollments_v2_settings, user, edx_is_active, edx_mode, mode, is_active, found
):
    """
    Over v2, existing_edx_enrollment checks the learner's own enrollment list,
    inactive enrollments included, rather than the always-throttled admin list
    """
    run_id = "course-v1:a+b+c"
    responses.add(
        responses.POST,
        f"http://example.com{OPENEDX_OAUTH2_ACCESS_TOKEN_PATH}",
        json={"access_token": "a_jwt", "expires_in": 3600},
    )
    responses.add(
        responses.GET,
        f"http://example.com{CourseEnrollmentsV2.enrollment_url}",
        match=[
            responses.matchers.query_param_matcher(
                {"user": user.edx_username, "page_size": "100"}
            )
        ],
        json={
            "results": [
                {
                    "course_details": {"course_id": "course-v1:other+run+x"},
                    "mode": mode,
                    "is_active": is_active,
                    "user": user.edx_username,
                },
                {
                    "course_details": {"course_id": run_id},
                    "mode": edx_mode,
                    "is_active": edx_is_active,
                    "user": user.edx_username,
                },
            ],
            "next": None,
        },
    )

    enrollment = existing_edx_enrollment(user, run_id, mode, is_active=is_active)

    assert (enrollment is not None) is found
    if found:
        assert enrollment.course_id == run_id
    assert responses.calls[-1].request.headers["Authorization"] == "jwt a_jwt"


def test_bulk_retire_edx_users(mocker):
    """Tests that bulk_retire_edx_users calls the edX bulk retirement api via the edx api client"""
    test_usernames = "test_username1,test_username2"
    mock_client = mocker.MagicMock()
    mock_get_edx_retirement_service_client = mocker.patch(
        "openedx.api.get_edx_retirement_service_client", return_value=mock_client
    )
    mock_client.bulk_user_retirement.retire_users = mocker.Mock(
        return_value={
            "successful_user_retirements": ["test_username1", "test_username2"]
        }
    )
    resp = bulk_retire_edx_users(test_usernames)
    assert resp["successful_user_retirements"] == ["test_username1", "test_username2"]
    mock_get_edx_retirement_service_client.assert_called()
    mock_client.bulk_user_retirement.retire_users.assert_called_with(
        {"usernames": test_usernames}
    )


@pytest.mark.parametrize("name_is_empty", [True, False])
def test_reconcile_edx_username(name_is_empty):
    """Ensure the edX username reconciliation works properly."""

    user = UserFactory.create(openedx_user=None)
    if name_is_empty:
        user.name = ""
        user.save()

    assert reconcile_edx_username(user)

    user.refresh_from_db()

    assert user.openedx_users.count() == 1

    if name_is_empty:
        assert user.openedx_users.get().edx_username == _reformat_for_username(
            user.email.split("@")[0]
        )
    else:
        assert user.openedx_users.get().edx_username == _reformat_for_username(
            user.name
        )


def test_reconcile_edx_username_conflict():
    """Test that reconciling the username adds suffixes properly if there's a conflict"""

    user = UserFactory.create(
        username="bobjones@place.email",
        name="Bob Jones",
        openedx_user=None,
    )
    assert reconcile_edx_username(user)

    user.refresh_from_db()

    new_user = UserFactory.create(
        username="bobjones@other.place.email",
        openedx_user=None,
        name="Bob Jones",
    )
    assert reconcile_edx_username(new_user)

    new_user.refresh_from_db()

    assert user.edx_username in new_user.edx_username
    assert user.edx_username != new_user.edx_username


@patch("openedx.api.get_valid_edx_api_auth")
@patch("openedx.api.requests.Session")
@pytest.mark.parametrize("has_rows", [True, False])
def test_update_edx_user_profile_success(mock_session, mock_get_auth, mocker, has_rows):
    """
    Test that update_edx_user_profile makes a call to update the user profile in Open edX via an API client,
    including for a user with no LegalAddress or UserProfile row
    """
    user = UserFactory.create(
        **({} if has_rows else {"legal_address": None, "user_profile": None})
    )
    mock_auth = mocker.MagicMock()
    mock_auth.access_token = "token"  # noqa: S105
    mock_get_auth.return_value = mock_auth

    mock_resp = mocker.MagicMock()
    mock_resp.status_code = 200
    mock_session.return_value.patch.return_value = mock_resp

    update_edx_user_profile(user)
    mock_session.return_value.patch.assert_called_once()
    data = mock_session.return_value.patch.call_args.kwargs["json"]
    assert data["country"] == (user.legal_address.country if has_rows else None)
    assert data["year_of_birth"] == (
        user.user_profile.year_of_birth if has_rows else None
    )


@patch("openedx.api.get_valid_edx_api_auth")
@patch("openedx.api.requests.Session")
def test_update_edx_user_profile_no_openedx_user(
    mock_session, mock_get_auth, user, caplog
):
    """
    Test that update_edx_user_profile does not attempt to update the user profile in Open edX when Open edX user is not synced
    """
    user.openedx_users.all().delete()
    with caplog.at_level(logging.INFO):
        update_edx_user_profile(user)
    assert "Skipping user profile update" in caplog.text


@patch("openedx.api.get_valid_edx_api_auth")
@patch("openedx.api.requests.Session")
def test_update_edx_user_profile_error(mock_session, mock_get_auth, mocker, user):
    """
    Test that update_edx_user_profile raises an EdxApiUserUpdateError if the request fails
    """
    mock_auth = mocker.MagicMock()
    mock_auth.access_token = "token"  # noqa: S105
    mock_get_auth.return_value = mock_auth

    mock_resp = mocker.MagicMock()
    mock_resp.status_code = 400
    mock_session.return_value.patch.return_value = mock_resp

    with patch("openedx.api.get_error_response_summary", return_value="error summary"):
        with pytest.raises(EdxApiUserUpdateError) as exc:
            update_edx_user_profile(user)
        assert "Error updating Open edX user" in str(exc.value)


def test_push_edx_modes_from_run(mocker):
    """
    Test that we can push modes into edX from a course. The verified mode gets
    the run's upgrade deadline as its expiration; other modes get none.
    """

    mocked_edx_modes = mocker.patch("openedx.api.get_edx_course_modes", return_value=[])
    mocked_create_edx_mode = mocker.patch("openedx.api.create_edx_course_mode")

    course_run = CourseRunFactory.create(upgrade_deadline=now_in_utc())
    audit = EnrollmentModeFactory.create(
        mode_slug=EDX_ENROLLMENT_AUDIT_MODE, requires_payment=False
    )
    verified = EnrollmentModeFactory.create(
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE, requires_payment=True
    )
    course_run.enrollment_modes.add(audit, verified)

    assert course_run.edx_modes == []
    assert mocked_edx_modes.called

    created = push_edx_modes_from_run(course_run)

    assert created == 2
    mocked_create_edx_mode.assert_has_calls(
        [
            call(
                course_id=course_run.courseware_id,
                mode_slug=EDX_ENROLLMENT_AUDIT_MODE,
                mode_display_name=audit.mode_display_name,
                min_price=0,
                expiration_datetime=None,
                client=ANY,
            ),
            call(
                course_id=course_run.courseware_id,
                mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
                mode_display_name=verified.mode_display_name,
                min_price=1,
                expiration_datetime=course_run.upgrade_deadline,
                client=ANY,
            ),
        ],
        any_order=True,
    )


def _course_run_api_error(status_code):
    """Build the CourseRunAPIError edx_api raises, with its HTTPError cause."""

    response = MockResponse(content="", status_code=status_code)
    exc = CourseRunAPIError(f"Failed to get course run: {status_code}")
    exc.__cause__ = HTTPError(response=response)
    return exc


def test_process_course_run_clone_lookup_error_is_not_absence(mocker, mocked_clone_edx):
    """
    A target lookup that fails with anything but a 404 is re-raised for the task
    to retry, without stamping the record or asking edX to clone.
    """

    mocker.patch(
        "openedx.api.get_edx_course",
        side_effect=[
            True,
            _course_run_api_error(status.HTTP_500_INTERNAL_SERVER_ERROR),
        ],
    )
    course_run = CourseRunFactory.create()
    clone = CourseRunClone.objects.create(
        course_run=course_run,
        source_courseware_id="course-v1:PyT+TestCourse+9T3036",
    )

    with pytest.raises(CourseRunAPIError):
        process_course_run_clone(course_run, clone.source_courseware_id, clone=clone)

    clone.refresh_from_db()
    assert clone.clone_requested_at is None
    mocked_clone_edx.assert_not_called()


def test_process_course_run_clone(mocker):
    """Test that the course run clone calls the edX APIs properly."""

    mocker.patch("openedx.api.get_edx_api_jwt_client")
    mocker.patch(
        "openedx.api.get_edx_course",
        side_effect=[True, _course_run_api_error(status.HTTP_404_NOT_FOUND)],
    )
    mocker.patch("openedx.api.get_edx_course_modes", return_value=[])
    mocker.patch("openedx.api.fix_cloned_run_data")
    mocker.patch("openedx.api.create_edx_course_mode")

    mocked_clone_course = mocker.patch(
        "openedx.api.clone_edx_course", return_value={"result": "success"}
    )

    cloneable_key = "course-v1:PyT+TestCourse+9T3036"
    calls = []

    course_run = CourseRunFactory.create()
    mxo_modes = EnrollmentModeFactory.create_batch(2)

    for mode in mxo_modes:
        course_run.enrollment_modes.add(mode)
        calls.append(
            call(
                course_id=course_run.courseware_id,
                mode_slug=mode.mode_slug,
                mode_display_name=mode.mode_display_name,
                min_price=(1 if mode.requires_payment else 0),
                client=ANY,
            )
        )

    process_course_run_clone(course_run, cloneable_key)

    mocked_clone_course.assert_called_with(
        cloneable_key, course_run.courseware_id, client=ANY
    )


@pytest.fixture
def mocked_clone_edx(mocker):
    """Patch the edX calls process_course_run_clone makes."""

    mocker.patch("openedx.api.get_edx_api_jwt_client")
    mocker.patch("openedx.api.fix_cloned_run_data")
    mocker.patch("openedx.api.push_edx_modes_from_run")
    return mocker.patch(
        "openedx.api.clone_edx_course", return_value={"result": "success"}
    )


@pytest.mark.parametrize("previously_requested", [True, False])
def test_process_course_run_clone_target_exists(
    mocker, mocked_clone_edx, previously_requested
):
    """
    A target already in edX is accepted only when an earlier attempt for this
    run asked edX to create it. Otherwise it belongs to something else.
    """

    mocker.patch("openedx.api.get_edx_course", return_value=True)
    course_run = CourseRunFactory.create()
    clone = CourseRunClone.objects.create(
        course_run=course_run,
        source_courseware_id="course-v1:PyT+TestCourse+9T3036",
        clone_requested_at=now_in_utc() if previously_requested else None,
    )

    if previously_requested:
        process_course_run_clone(course_run, clone.source_courseware_id, clone=clone)
    else:
        with pytest.raises(ValueError, match="was found in edX"):
            process_course_run_clone(
                course_run, clone.source_courseware_id, clone=clone
            )

    mocked_clone_edx.assert_not_called()


def test_process_course_run_clone_stamps_request(mocker, mocked_clone_edx):
    """The clone record is stamped before edX is asked to clone."""

    mocker.patch(
        "openedx.api.get_edx_course",
        side_effect=[True, _course_run_api_error(status.HTTP_404_NOT_FOUND)],
    )
    course_run = CourseRunFactory.create()
    clone = CourseRunClone.objects.create(
        course_run=course_run,
        source_courseware_id="course-v1:PyT+TestCourse+9T3036",
    )

    def assert_stamped(*args, **kwargs):
        clone.refresh_from_db()
        assert clone.clone_requested_at is not None
        return {"result": "success"}

    mocked_clone_edx.side_effect = assert_stamped

    process_course_run_clone(course_run, clone.source_courseware_id, clone=clone)

    mocked_clone_edx.assert_called_once()


def test_update_edx_user_profile_no_edx_auth(mocker, user, caplog):
    """
    update_edx_user_profile bails out when no Open edX auth can be created, rather
    than falling through to get_valid_edx_api_auth and raising DoesNotExist
    """
    mocker.patch("openedx.api.create_edx_auth_token", return_value=None)
    mock_get_auth = mocker.patch("openedx.api.get_valid_edx_api_auth")
    mock_session = mocker.patch("openedx.api.requests.Session")

    with caplog.at_level(logging.INFO):
        update_edx_user_profile(user)

    assert "could not create edX auth" in caplog.text
    mock_get_auth.assert_not_called()
    mock_session.return_value.patch.assert_not_called()


def test_update_edx_user_profile_creates_missing_auth(mocker, user):
    """
    Regression test: a synced user with no OpenEdxApiAuth record must not blow up
    with OpenEdxApiAuth.DoesNotExist. get_valid_edx_api_auth does a plain .get(),
    so update_edx_user_profile calls create_edx_auth_token as a safety net first -
    the common shape for SCIM-provisioned users, who never go through create_user
    and so never had an auth token created for them.
    """
    OpenEdxApiAuth.objects.filter(user=user).delete()

    mock_create_auth = mocker.patch(
        "openedx.api.create_edx_auth_token",
        side_effect=lambda auth_user: OpenEdxApiAuthFactory.create(user=auth_user),
    )
    mock_session = mocker.patch("openedx.api.requests.Session")
    mock_session.return_value.patch.return_value = mocker.Mock(
        status_code=status.HTTP_200_OK
    )

    update_edx_user_profile(user)

    mock_create_auth.assert_called_once_with(user)
    mock_session.return_value.patch.assert_called_once()


def test_update_edx_user_email_no_openedx_user(mocker, user, caplog):
    """
    update_edx_user_email skips the Open edX OAuth handshake entirely when the user
    has no edX account - otherwise it would run the whole flow against nothing
    """
    user.openedx_users.all().delete()

    mock_create_session = mocker.patch("openedx.api.auth_api.create_user_session")
    mock_session = mocker.patch("openedx.api.requests.Session")

    with caplog.at_level(logging.INFO):
        update_edx_user_email(user)

    assert "Skipping user email update" in caplog.text
    mock_create_session.assert_not_called()
    mock_session.return_value.get.assert_not_called()


NOTIFICATION_PREFERENCES_RESPONSE = {
    "status": "success",
    "message": "Notification preferences retrieved successfully.",
    "show_preferences": True,
    "show_email_preferences": True,
    "data": {
        "discussion": {
            "enabled": True,
            "non_editable": [],
            "notification_types": {
                "new_discussion_post": {
                    "web": False,
                    "push": False,
                    "email": False,
                    "email_cadence": "Daily",
                    "info": "",
                }
            },
        }
    },
}


@pytest.fixture
def synced_user(user):
    """
    A user with a known, unexpired Open edX bearer token.

    UserFactory already attaches an OpenEdxApiAuth via RelatedFactory, so this
    pins its token to a predictable value rather than creating a second row
    (OpenEdxApiAuth.user is unique).
    """
    OpenEdxApiAuth.objects.filter(user=user).update(
        access_token="edx-access-token",  # noqa: S106
        access_token_expires_on=now_in_utc() + timedelta(hours=1),
    )
    return user


@responses.activate
def test_get_notification_preferences(settings, mocker, synced_user):
    """get_notification_preferences returns the LMS payload for the learner"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    resp = responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        json=NOTIFICATION_PREFERENCES_RESPONSE,
        status=status.HTTP_200_OK,
    )

    assert get_notification_preferences(synced_user) == (
        NOTIFICATION_PREFERENCES_RESPONSE
    )
    assert resp.call_count == 1
    assert (
        responses.calls[0].request.headers["Authorization"] == "Bearer edx-access-token"
    )


@responses.activate
def test_get_notification_preferences_upstream_error(settings, mocker, synced_user):
    """get_notification_preferences raises when the LMS does not return a 200"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        json={"detail": "nope"},
        status=status.HTTP_403_FORBIDDEN,
    )

    with pytest.raises(EdxApiNotificationPreferencesError):
        get_notification_preferences(synced_user)


@responses.activate
def test_update_notification_preference(settings, mocker, synced_user):
    """update_notification_preference forwards the validated body verbatim"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        responses.PUT,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        json={"status": "success"},
        status=status.HTTP_200_OK,
    )
    preference = {
        "notification_app": "discussion",
        "notification_type": "new_discussion_post",
        "notification_channel": "email",
        "value": True,
    }

    assert update_notification_preference(synced_user, preference) == {
        "status": "success"
    }
    assert json.loads(responses.calls[0].request.body) == preference
    assert (
        responses.calls[0].request.headers["Authorization"] == "Bearer edx-access-token"
    )


@responses.activate
def test_update_notification_preference_upstream_error(settings, mocker, synced_user):
    """update_notification_preference raises when the LMS rejects the write"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        responses.PUT,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        json={"status": "error"},
        status=status.HTTP_400_BAD_REQUEST,
    )

    with pytest.raises(EdxApiNotificationPreferencesError):
        update_notification_preference(
            synced_user,
            {
                "notification_app": "discussion",
                "notification_type": "new_discussion_post",
                "notification_channel": "web",
                "value": False,
            },
        )


@pytest.mark.parametrize(
    ("method", "api_func"),
    [
        (responses.GET, get_notification_preferences),
        (responses.PUT, lambda user: update_notification_preference(user, {})),
    ],
)
@pytest.mark.parametrize(
    "network_error",
    [requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError],
)
@responses.activate
def test_notification_preferences_network_error(  # noqa: PLR0913
    settings, mocker, synced_user, method, api_func, network_error
):
    """A timeout or dropped connection to the LMS is an upstream error, not a crash"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        method,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        body=network_error("unreachable"),
    )

    with pytest.raises(EdxApiNotificationPreferencesError) as exc_info:
        api_func(synced_user)

    assert exc_info.value.status_code is None


@pytest.mark.parametrize(
    ("method", "api_func"),
    [
        (responses.GET, get_notification_preferences),
        (responses.PUT, lambda user: update_notification_preference(user, {})),
    ],
)
@responses.activate
def test_notification_preferences_invalid_json(
    settings, mocker, synced_user, method, api_func
):
    """A 200 whose body is not JSON is an upstream error, not a crash"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        method,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        body="<html>not json</html>",
        status=status.HTTP_200_OK,
    )

    with pytest.raises(EdxApiNotificationPreferencesError):
        api_func(synced_user)


def test_notification_preferences_token_service_unreachable(mocker, user):
    """A network failure while refreshing the token is an upstream error, not a crash"""
    mocker.patch(
        "openedx.api.create_edx_auth_token",
        side_effect=requests.exceptions.ReadTimeout("token service timed out"),
    )

    with pytest.raises(EdxApiNotificationPreferencesError):
        get_notification_preferences(user)


@pytest.mark.parametrize(
    "api_func",
    [
        get_notification_preferences,
        lambda user: update_notification_preference(user, {}),
    ],
)
def test_notification_preferences_not_synced(mocker, user, api_func):
    """Both helpers raise NoEdxApiAuthError when the user is not synced with edX"""
    mocker.patch("openedx.api.create_edx_auth_token", return_value=None)

    with pytest.raises(NoEdxApiAuthError):
        api_func(user)


def test_notification_preferences_missing_auth_record(mocker, user):
    """A user with no OpenEdxApiAuth row raises NoEdxApiAuthError, not DoesNotExist"""
    OpenEdxApiAuth.objects.filter(user=user).delete()
    # create_edx_auth_token returning truthy without leaving a row is the
    # pathological case: the lookup must surface as NoEdxApiAuthError.
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())

    with pytest.raises(NoEdxApiAuthError):
        get_notification_preferences(user)


def _http_error(status_code):
    """An HTTPError carrying a response, the way raise_for_status raises it"""
    response = MockResponse({}, status_code=status_code)
    return HTTPError(f"{status_code} from the token endpoint", response=response)


@pytest.mark.parametrize("upstream_status", [400, 401, 403, 500, 502, 503])
def test_notification_preferences_token_service_failure_is_not_a_409(
    mocker, user, upstream_status
):
    """
    A token-service or credentials failure is not this learner's account being
    unprovisioned -- it must not masquerade as the 409 "still being set up"
    state, or a synced learner gets a permanent, non-retryable message. That
    includes a 400: a dead grant never gets this far, because the refresh
    recovers from invalid_grant itself.
    """
    mocker.patch(
        "openedx.api.create_edx_auth_token",
        side_effect=_http_error(upstream_status),
    )

    with pytest.raises(EdxApiNotificationPreferencesError) as exc_info:
        get_notification_preferences(user)

    assert exc_info.value.status_code == upstream_status


def test_notification_preferences_oauth_handshake_failure_is_not_a_409(mocker, user):
    """An incomplete OAuth handshake is a configuration/flow fault, not a 409"""
    mocker.patch(
        "openedx.api.create_edx_auth_token",
        side_effect=OpenEdXOAuth2Error("redirected somewhere unexpected"),
    )

    with pytest.raises(EdxApiNotificationPreferencesError):
        get_notification_preferences(user)


def test_notification_preferences_dead_grant_without_account_is_a_409(mocker, user):
    """
    A dead refresh token with no synced account to re-authorize against is the
    one refresh failure that means this learner has no usable auth: the refresh
    raises NoEdxApiAuthError itself, and that must still surface as a 409.
    """
    OpenEdxApiAuth.objects.filter(user=user).update(
        access_token_expires_on=now_in_utc() - timedelta(hours=1)
    )
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    mocker.patch(
        "openedx.api._refresh_edx_api_auth",
        side_effect=NoEdxApiAuthError("no synced account to re-authorize"),
    )

    with pytest.raises(NoEdxApiAuthError):
        get_notification_preferences(user)


@pytest.mark.parametrize("upstream_status", [400, 503])
def test_notification_preferences_refresh_failure_is_not_a_409(
    mocker, user, upstream_status
):
    """
    A refresh HTTPError that escapes is unrecoverable misconfiguration (400) or
    an outage (503), not a missing account, so it must not read as a 409
    """
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    mocker.patch(
        "openedx.api.get_valid_edx_api_auth",
        side_effect=_http_error(upstream_status),
    )

    with pytest.raises(EdxApiNotificationPreferencesError) as exc_info:
        get_notification_preferences(user)

    assert exc_info.value.status_code == upstream_status


@responses.activate
def test_notification_preferences_error_carries_upstream_status(
    settings, mocker, synced_user
):
    """The upstream status is preserved so the view can honour a throttle"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"
    mocker.patch("openedx.api.create_edx_auth_token", return_value=mocker.Mock())
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}{OPENEDX_NOTIFICATION_PREFERENCES_PATH}",
        json={"detail": "slow down"},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )

    with pytest.raises(EdxApiNotificationPreferencesError) as exc_info:
        get_notification_preferences(synced_user)

    assert exc_info.value.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def _edx_mode(
    mode_slug=EDX_ENROLLMENT_VERIFIED_MODE, expiration_datetime=None, **extra
):
    """Build an edx-api-client CourseMode the way the modes endpoint returns one."""
    payload = {
        "course_id": "course-v1:edX+Test+Run",
        "mode_slug": mode_slug,
        "mode_display_name": mode_slug.title(),
        "min_price": 100,
        "currency": "usd",
        "description": "a description",
        "expiration_datetime": expiration_datetime,
        **extra,
    }
    return CourseMode(payload)


def test_sync_upgrade_deadline_no_verified_mode(mocker):
    """A run with only an audit mode in edX has nothing to set a deadline on."""
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=now_in_utc())

    assert (
        sync_courserun_upgrade_deadline_to_edx(run)
        == UpgradeDeadlineSyncResult.NO_VERIFIED_MODE
    )
    mocked_update.assert_not_called()


def test_sync_upgrade_deadline_pushes_new_deadline(mocker):
    """
    A changed deadline is pushed, and the rest of the mode's fields are echoed
    back so the PATCH only moves expiration_datetime.

    min_price especially: update_edx_course_mode defaults it to 0, and
    edx-api-client only strips None, so omitting it would zero out the price of
    the paid mode in edX.
    """
    deadline = now_in_utc() + timedelta(days=30)
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(expiration_datetime="2020-01-01T00:00:00Z")],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=deadline)

    assert (
        sync_courserun_upgrade_deadline_to_edx(run) == UpgradeDeadlineSyncResult.UPDATED
    )
    mocked_update.assert_called_once_with(
        course_id=run.courseware_id,
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
        mode_display_name="Verified",
        description="a description",
        currency="usd",
        min_price=100,
        expiration_datetime=deadline,
        client=ANY,
    )


def test_sync_upgrade_deadline_skips_when_already_matching(mocker):
    """An identical, explicitly set deadline in edX should not produce a write."""
    deadline = datetime(2030, 6, 1, tzinfo=UTC)
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[
            _edx_mode(
                expiration_datetime="2030-06-01T00:00:00Z",
                expiration_datetime_is_explicit=True,
            )
        ],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=deadline)

    assert (
        sync_courserun_upgrade_deadline_to_edx(run)
        == UpgradeDeadlineSyncResult.UNCHANGED
    )
    mocked_update.assert_not_called()


@pytest.mark.parametrize(
    "explicit_flag", [{"expiration_datetime_is_explicit": False}, {}]
)
def test_sync_upgrade_deadline_pins_matching_default_deadline(mocker, explicit_flag):
    """
    A matching date that isn't marked explicit in edX is still pushed. Until the
    flag is set, edX treats the date as its own default (course end minus a
    window) and rewrites it on every Studio publish.
    """
    deadline = datetime(2030, 6, 1, tzinfo=UTC)
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[
            _edx_mode(expiration_datetime="2030-06-01T00:00:00Z", **explicit_flag)
        ],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=deadline)

    assert (
        sync_courserun_upgrade_deadline_to_edx(run) == UpgradeDeadlineSyncResult.UPDATED
    )
    mocked_update.assert_called_once()
    assert mocked_update.call_args.kwargs["expiration_datetime"] == deadline
    assert mocked_update.call_args.kwargs["min_price"] == 100


def test_sync_upgrade_deadline_cannot_clear_existing_edx_deadline(mocker, caplog):
    """
    Clearing the deadline here cannot be propagated: edX's serializer rejects a
    null expiration_datetime and edx-api-client drops None from the payload, so
    the write would silently do nothing. Report it instead of pretending.
    """
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(expiration_datetime="2030-06-01T00:00:00Z")],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=None)

    with caplog.at_level(logging.WARNING):
        result = sync_courserun_upgrade_deadline_to_edx(run)

    assert result == UpgradeDeadlineSyncResult.CLEAR_UNSUPPORTED
    mocked_update.assert_not_called()
    assert "cannot unset an existing deadline" in caplog.text
    assert run.courseware_id in caplog.text


def test_sync_upgrade_deadline_no_deadline_on_either_side(mocker):
    """No deadline here and none in edX is already consistent."""
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(expiration_datetime=None)],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=None)

    assert (
        sync_courserun_upgrade_deadline_to_edx(run)
        == UpgradeDeadlineSyncResult.UNCHANGED
    )
    mocked_update.assert_not_called()


def test_sync_upgrade_deadline_tolerates_unparseable_edx_value(mocker):
    """
    edx-api-client parses expiration_datetime with dateutil and only guards
    against a missing key, so a non-null unparseable value raises. Treat it as
    "no deadline set" and push ours rather than blowing up the caller.
    """
    deadline = now_in_utc() + timedelta(days=10)
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(expiration_datetime="")],
    )
    mocked_update = mocker.patch("openedx.api.update_edx_course_mode")
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=deadline)

    assert (
        sync_courserun_upgrade_deadline_to_edx(run) == UpgradeDeadlineSyncResult.UPDATED
    )
    assert mocked_update.call_args.kwargs["expiration_datetime"] == deadline


def test_sync_upgrade_deadline_propagates_edx_errors(mocker):
    """Failures from edX should surface so the celery task can retry them."""
    mocker.patch(
        "openedx.api.get_edx_course_modes",
        return_value=[_edx_mode(expiration_datetime=None)],
    )
    mocker.patch(
        "openedx.api.update_edx_course_mode",
        side_effect=HTTPError(response=MockResponse({}, status.HTTP_502_BAD_GATEWAY)),
    )
    mocker.patch("openedx.api.get_edx_api_service_client")

    run = CourseRunFactory.create(upgrade_deadline=now_in_utc())

    with pytest.raises(HTTPError):
        sync_courserun_upgrade_deadline_to_edx(run)


def test_redis_socket_timeout_outlasts_create_user_lock_wait():
    """A socket timeout at or below the lock wait makes the lock's BLPOP raise TimeoutError instead of returning False"""
    pool = caches["redis"].client.get_client().connection_pool

    assert pool.make_connection().socket_timeout > OPENEDX_CREATE_USER_LOCK_WAIT_SECONDS
