"""Courseware API functions"""

import logging
import random
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.shortcuts import reverse
from edx_api.client import EdxApi
from edx_api.course_detail.models import CourseMode
from edx_api.course_list import CourseList
from edx_api.course_runs.exceptions import CourseRunAPIError
from edx_api.course_runs.models import CourseRun, CourseRunList
from mitol.common.utils import (
    find_object_with_matching_attr,
    get_error_response_summary,
    now_in_utc,
    usernameify,
)
from oauth2_provider.models import AccessToken, Application
from oauthlib.common import generate_token
from requests.exceptions import HTTPError
from requests.hooks import default_hooks
from rest_framework import status

import courses.models
from authentication import api as auth_api
from courses.constants import ENROLL_CHANGE_STATUS_UNENROLLED
from main import features
from main.utils import get_partitioned_set_difference, get_redis_lock
from openedx.constants import (
    CANNOT_CLEAR_DEADLINE_MSG,
    EDX_DEFAULT_ENROLLMENT_MODE,
    EDX_ENROLLMENT_VERIFIED_MODE,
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
    EdxApiRegistrationValidationException,
    EdxApiUserUpdateError,
    EdxEnrollmentsJwtError,
    NoEdxApiAuthError,
    OpenEdXOAuth2Error,
    OpenEdxUserMissingError,
    UnknownEdxApiEmailSettingsException,
    UnknownEdxApiEnrollException,
    UserNameUpdateFailedException,
)
from openedx.models import CourseRunClone, OpenEdxApiAuth, OpenEdxUser
from openedx.utils import SyncResult, edx_url

log = logging.getLogger(__name__)
User = get_user_model()

OPENEDX_REGISTER_USER_PATH = "/user_api/v1/account/registration/"
OPENEDX_REGISTRATION_VALIDATION_PATH = "/api/user/v1/validation/registration"
OPENEDX_UPDATE_USER_PATH = "/api/user/v1/accounts/"
OPENEDX_NOTIFICATION_PREFERENCES_PATH = "/api/notifications/v3/configurations/"
OPENEDX_REQUEST_DEFAULTS = dict(honor_code=True)  # noqa: C408

OPENEDX_SOCIAL_LOGIN_PATH = settings.OPENEDX_SOCIAL_LOGIN_PATH
OPENEDX_OAUTH2_AUTHORIZE_PATH = "/oauth2/authorize"
OPENEDX_OAUTH2_ACCESS_TOKEN_PATH = "/oauth2/access_token"  # noqa: S105
OPENEDX_OAUTH2_SCOPES = ["read", "write"]
OPENEDX_OAUTH2_ACCESS_TOKEN_PARAM = "code"  # noqa: S105
OPENEDX_OAUTH2_ACCESS_TOKEN_EXPIRY_MARGIN_SECONDS = 10
OPENEDX_OAUTH2_INVALID_GRANT_ERROR = "invalid_grant"

OPENEDX_AUTH_DEFAULT_TTL_IN_SECONDS = 60
OPENEDX_AUTH_MAX_TTL_IN_SECONDS = 60 * 60

OPENEDX_AUTH_COMPLETE_URL = "openedx-private-oauth-complete-no-apisix"

ACCESS_TOKEN_HEADER_NAME = "X-Access-Token"  # noqa: S105


def create_user(user, edx_username=None):
    """
    Creates a user and any related artifacts in the openedx

    Args:
        user (user.models.User): the application user
        edx_username (str): the username to use in Open edX (optional)
    """
    ignore_edx_failures = settings.FEATURES.get(features.IGNORE_EDX_FAILURES, False)

    try:
        create_edx_user(user, edx_username)
    except Exception:
        log.exception("Failed to create edX user for user: %s", user.id)
        if not ignore_edx_failures:
            raise

    try:
        create_edx_auth_token(user)
    except Exception:
        log.exception("Failed to create edX auth token for user: %s", user.id)
        if not ignore_edx_failures:
            raise


def _build_user_data(user, current_username, access_token):
    """Build the user data dictionary for the edX API request."""
    return dict(
        username=current_username,
        email=user.email,
        name=user.name,
        country=(user.legal_address.country if user.legal_address else None),
        state=(user.legal_address.us_state if user.legal_address else None),
        gender=(user.user_profile.gender if user.user_profile else None),
        year_of_birth=(user.user_profile.year_of_birth if user.user_profile else None),
        level_of_education=(
            user.user_profile.level_of_education if user.user_profile else None
        ),
        provider=settings.OPENEDX_OAUTH_PROVIDER,
        access_token=access_token.token,
        **OPENEDX_REQUEST_DEFAULTS,
    )


def _is_duplicate_username_error(resp, data):
    """Check if the response indicates a duplicate username error."""
    return (
        resp.status_code == status.HTTP_409_CONFLICT
        and data.get("error_code") == "duplicate-username"
    )


def _is_duplicate_email_error(resp, data):
    """Check if the response indicates a duplicate email error."""
    return (
        resp.status_code == status.HTTP_409_CONFLICT
        and data.get("error_code") == "duplicate-email"
    )


def _is_bad_request(resp):
    """Check if the response indicates a bad request."""
    return resp.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_409_CONFLICT,
    )


def _extract_username_suggestions(data, suggestions_extracted):
    """Extract username suggestions from API response if not already extracted."""
    if not suggestions_extracted:
        suggestions = data.get("username_suggestions", [])
        if suggestions:
            return suggestions, True
    return [], suggestions_extracted


def _extract_username_from_email(username):
    """
    Extract a valid username from a username that might be an email address.

    Args:
        username (str): The username that might be an email address

    Returns:
        str: The local part of the email if it's an email, otherwise the original username
    """
    if "@" in username:
        return username.split("@")[0]
    return username


def generate_unique_username(base_username, max_length=OPENEDX_USERNAME_MAX_LEN):
    """
    Generate a unique username by appending random numbers to the base username.

    Args:
        base_username (str): The base username to use
        max_length (int): Maximum length for the generated username

    Returns:
        str or None: A unique username, or None if no unique username could be generated
    """
    ranges = (
        (0, 9),
        (10, 99),
        (100, 999),
        (1000, 9999),
        (10000, 99999),
    )

    for intrange in ranges:
        random_int = random.randint(intrange[0], intrange[1])  # noqa: S311
        username_to_try = f"{base_username}_{random_int}"

        if len(username_to_try) > max_length:
            amount_to_truncate = len(username_to_try) - max_length
            username_to_try = f"{base_username[:amount_to_truncate]}-{random_int}"

        if not OpenEdxUser.objects.filter(edx_username=username_to_try).exists():
            return username_to_try

    return None


def get_attemptable_username(user, desired_edx_username):
    """
    Return a unique username, starting with the desired one

    Args:
        user (User): the user we're doing this for
        desired_edx_username (str): the desired edx username

    Returns:
        str or None: A unique username, or None if no unique username could be generated
    """
    return (
        desired_edx_username
        if not OpenEdxUser.objects.filter(edx_username=desired_edx_username)
        .exclude(user=user)
        .exists()
        else generate_unique_username(desired_edx_username)
    )


def _handle_username_collision(  # noqa: PLR0913
    resp, data, open_edx_user, user, suggested_usernames, suggestions_extracted
):
    """
    Handle username collision by trying OpenEdX suggestions or falling back to local generation.

    Args:
        resp: HTTP response from OpenEdX
        data: Parsed JSON response data
        open_edx_user: OpenEdxUser instance
        user: User instance
        suggested_usernames: List of suggested usernames from previous attempts
        suggestions_extracted: Boolean indicating if suggestions were already extracted

    Returns:
        tuple: (new_username, should_continue, should_reset_attempts)
    """
    if not _is_duplicate_username_error(resp, data):
        return None, False, False

    suggestions, suggestions_extracted = _extract_username_suggestions(
        data, suggestions_extracted
    )
    if suggestions:
        suggested_usernames = suggestions

    # Filter out any suggestions that are already taken locally in MITx Online.
    # edX does not know about our local username uniqueness constraint, so its
    # suggestions may collide with existing OpenEdxUser records here.
    if suggested_usernames:
        locally_taken = set(
            OpenEdxUser.objects.filter(edx_username__in=suggested_usernames)
            .exclude(user=user)
            .values_list("edx_username", flat=True)
        )
        if locally_taken:
            log.debug(
                "Skipping OpenEdX suggestions already taken locally: %s",
                locally_taken,
            )
            suggested_usernames = [
                u for u in suggested_usernames if u not in locally_taken
            ]

    if not suggested_usernames:
        log.info(
            "OpenEdX returned no locally available username suggestions, falling back to local generation"
        )
        base_username = open_edx_user.desired_edx_username
        if not base_username:
            base_username = _extract_username_from_email(user.username)

        new_username = generate_unique_username(base_username)

        if new_username:
            return new_username, True, True
        else:
            return None, False, False

    return suggested_usernames.pop(0), True, False


def _parse_openedx_response(resp):
    """Parse the openedx response"""
    try:
        return resp.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        return {}


def _set_edx_error(open_edx_user, data):
    """Set the openedx error on the OpenEdxUser"""
    open_edx_user.has_sync_error = True
    open_edx_user.sync_error_data = data
    open_edx_user.save()


def _create_edx_user_request(open_edx_user, user, access_token):  # noqa: C901, PLR0915
    """
    Handle the actual user creation request to Open edX with retry logic for duplicate usernames.

    Args:
        open_edx_user (OpenEdxUser): the OpenEdxUser instance
        user (user.models.User): the application user
        access_token (AccessToken): the access token for the request

    Returns:
        bool: True if user was created successfully, False otherwise
    """
    req_session = requests.Session()
    if settings.MITX_ONLINE_REGISTRATION_ACCESS_TOKEN is not None:
        req_session.headers.update(
            {ACCESS_TOKEN_HEADER_NAME: settings.MITX_ONLINE_REGISTRATION_ACCESS_TOKEN}
        )

    max_attempts = 4
    attempt = 0
    suggested_usernames = []
    suggestions_extracted = False
    current_username = get_attemptable_username(
        user, open_edx_user.desired_edx_username
    )

    if current_username is None:
        log.error("Failed to generate an attemptable username")
        return False

    # we use a redis lock instead of a db lock because we need to be able to update the `edx_username`
    # we give ourselves a generous 120 seconds to accomplish this
    lock_name = f"openedx-create-user-lock.{user.global_id}"
    lock = get_redis_lock(lock_name, expire=120)

    # 5 second timeout to acquire the lock
    if not lock.acquire(timeout=5):
        log.debug("Failed to acquire lock: %s", lock_name)
        return False

    # now that we have the lock, refresh the user and bail if synced by another process
    open_edx_user.refresh_from_db()
    if open_edx_user.has_been_synced:
        log.debug("User has already been synced")
        return True

    try:
        resp = None
        data = None
        tried_duplicate_email_fix = False
        while attempt < max_attempts:
            attempt += 1

            # it is required to save the username because OpenedX will callback to our userinfo
            # API when we POST to the registration API
            # if the username doesn't match our input, it's possible we see an error
            open_edx_user.edx_username = current_username
            open_edx_user.save()

            user_data = _build_user_data(user, current_username, access_token)

            resp = req_session.post(edx_url(OPENEDX_REGISTER_USER_PATH), data=user_data)

            if resp.status_code == status.HTTP_200_OK:
                open_edx_user.has_been_synced = True
                open_edx_user.save()
                return True

            data = _parse_openedx_response(resp)

            # Only try for LTI user duplicate email error fix if the response error was duplicate-email
            if _is_duplicate_email_error(resp, data) and not tried_duplicate_email_fix:
                tried_duplicate_email_fix = True
                client = get_edx_api_lti_dup_email_client()
                dup_email_fix_resp = client.fix_lti_user(email=user.email)
                # If the LTI API fixed the duplicate email issue, Retry account creation
                if dup_email_fix_resp.status_code == status.HTTP_200_OK:
                    continue
                break

            new_username, should_continue, should_reset_attempts = (
                _handle_username_collision(
                    resp,
                    data,
                    open_edx_user,
                    user,
                    suggested_usernames,
                    suggestions_extracted,
                )
            )

            if should_continue:
                current_username = new_username
                if should_reset_attempts:
                    attempt = 0
                continue
            break

        if _is_bad_request(resp):
            # this is a known type of error dependent on user input
            _set_edx_error(open_edx_user, data)
            return False

        resp.raise_for_status()
    finally:
        lock.release()


def _edx_user_exists(user):
    """
    Returns True if the user can be verified to exist in edX, False otherwise.
    """
    try:
        client = get_edx_api_client(user)
        if client is None:
            return False
        client.user_info.get_user_info()
    except Exception:  # noqa: BLE001
        log.warning(
            "_edx_user_exists: could not verify edX user for: %s",
            user.id,
            exc_info=True,
        )
        return False
    return True


def create_edx_user(user, edx_username=None):
    """
    Makes a request to create an equivalent user in Open edX

    Args:
        user (user.models.User): the application user
        edx_username (str): the username to use in Open edX
    """
    ignore_edx_failures = settings.FEATURES.get(features.IGNORE_EDX_FAILURES, False)

    try:
        application = Application.objects.get(name=settings.OPENEDX_OAUTH_APP_NAME)
    except Application.DoesNotExist:
        log.exception(
            "create_edx_user: OpenEdX OAuth application not found for user: %s", user.id
        )
        if not ignore_edx_failures:
            raise
        return False

    expiry_date = now_in_utc() + timedelta(hours=settings.OPENEDX_TOKEN_EXPIRES_HOURS)
    access_token = AccessToken.objects.create(
        user=user, application=application, token=generate_token(), expires=expiry_date
    )

    if reconcile_edx_username(user, desired_username=edx_username):
        user.refresh_from_db()
        # refresh_from_db() leaves functools.cached_property values in
        # __dict__, so the caller's openedx_user would keep the pre-reconcile
        # row.
        user.clear_openedx_user_cache()

    open_edx_user = user.openedx_users.first()

    if not open_edx_user.edx_username:
        # no username has been set so skip this
        log.warning("create_edx_user: skipping create for %s, no edx_username", user)
        return False

    if open_edx_user.has_been_synced and _edx_user_exists(user):
        # User already exists in edX, skip creation
        return False

    try:
        return _create_edx_user_request(open_edx_user, user, access_token)
    except Exception:
        log.exception("create_edx_user: failed to create edX user for: %s", user.id)
        if not ignore_edx_failures:
            raise
        return False
    finally:
        # _create_edx_user_request saves every username it attempts, including
        # collision replacements, through its own OpenEdxUser instance, so the
        # row can change even when registration fails.
        user.clear_openedx_user_cache()


def reconcile_edx_username(user, *, desired_username=None):
    """
    Reconcile the user's edX username.

    If the user doesn't have an edX username, then we should use the user's
    supplied username if it exists. If they have a desired username, then we
    should use that, if it's OK to use. If they don't have a username either, then
    we should generate it.

    Args:
    - user: the user to reconcile
    - desired_username: the username we'd like to use (optional)
    Returns:
    - boolean, true if we created a username
    """
    edx_user, _ = OpenEdxUser.objects.get_or_create(platform=PLATFORM_EDX, user=user)

    if edx_user.edx_username:
        return False

    # skip the user's username if it's an email address or has a @ in it
    # @ is disallowed in edx usernames so instead force it through usernameify
    if desired_username and "@" not in desired_username:
        edx_username = desired_username
        edx_user.edx_username = edx_username
        edx_user.desired_edx_username = edx_username
    else:
        user_username = (
            None
            if "@" in user.username or user.username == user.email
            else user.username
        )

        edx_username = (
            user_username[:OPENEDX_USERNAME_MAX_LEN]
            if user_username
            else usernameify(user.name, user.email, OPENEDX_USERNAME_MAX_LEN)
        )
        edx_user.edx_username = edx_username
        edx_user.desired_edx_username = edx_username

    if not OpenEdxUser.objects.filter(edx_username=edx_username).exists():
        edx_user.save()
    else:
        unique_username = generate_unique_username(edx_username)
        if unique_username:
            edx_user.edx_username = unique_username
            edx_user.desired_edx_username = unique_username
            edx_user.save()
        else:
            log.error("Could not generate unique username for %s", edx_username)

    return True


@transaction.atomic
def create_edx_auth_token(user):
    """
    Creates refresh token for LMS for the user

    Args:
        user(user.models.User): the user to create the record for

    Returns:
        openedx.models.OpenEdXAuth: auth model with refresh_token populated
    """

    # In order to acquire auth tokens from Open edX we need to perform the following steps:
    #
    # 1. Create a persistent session so that state is retained like a browser
    # 2. Initialize a session cookie for xPro, this emulates a user login
    # 3. Initiate an Open edX login, delegates to xPro using the session cookie
    # 4. Initiate an Open edX OAuth2 authorization for xPro
    # 5. Redirects back to xPro with the access token
    # 6. Redeem access token for a refresh/access token pair

    # if the user hasn't been created on openedx, we can't do any of this
    if not user.openedx_users.filter(
        edx_username__isnull=False,
        has_been_synced=True,
    ).exists():
        return None

    # ensure only we can update this for the duration of the
    auth, _ = OpenEdxApiAuth.objects.select_for_update().get_or_create(user=user)

    # we locked on the previous operation and something else populated these values
    if auth.refresh_token and auth.access_token:
        return auth

    # Step 1
    with requests.Session() as req_session:
        # Step 2
        django_session = auth_api.create_user_session(user)
        session_cookie = requests.cookies.create_cookie(
            name=settings.SESSION_COOKIE_NAME,
            domain=urlparse(settings.SITE_BASE_URL).hostname,
            path=settings.SESSION_COOKIE_PATH,
            value=django_session.session_key,
        )
        req_session.cookies.set_cookie(session_cookie)

        # Step 3
        url = edx_url(OPENEDX_SOCIAL_LOGIN_PATH)
        resp = req_session.get(url)
        resp.raise_for_status()

        # Step 4
        redirect_uri = urljoin(
            settings.SITE_BASE_URL, reverse(OPENEDX_AUTH_COMPLETE_URL)
        )
        url = edx_url(OPENEDX_OAUTH2_AUTHORIZE_PATH)
        params = dict(  # noqa: C408
            client_id=settings.OPENEDX_API_CLIENT_ID,
            scope=" ".join(OPENEDX_OAUTH2_SCOPES),
            redirect_uri=redirect_uri,
            response_type="code",
        )
        resp = req_session.get(url, params=params)
        resp.raise_for_status()

        # Step 5
        if not resp.url.startswith(redirect_uri):
            raise OpenEdXOAuth2Error(
                f"Redirected to '{resp.url}', expected: '{redirect_uri}'"  # noqa: EM102
            )
        qs = parse_qs(urlparse(resp.url).query)
        if not qs.get(OPENEDX_OAUTH2_ACCESS_TOKEN_PARAM):
            raise OpenEdXOAuth2Error("Did not receive access_token from Open edX")  # noqa: EM101

        # Step 6
        auth = _create_tokens_and_update_auth(
            auth,
            dict(  # noqa: C408
                code=qs[OPENEDX_OAUTH2_ACCESS_TOKEN_PARAM],
                grant_type="authorization_code",
                client_id=settings.OPENEDX_API_CLIENT_ID,
                client_secret=settings.OPENEDX_API_CLIENT_SECRET,
                redirect_uri=redirect_uri,
            ),
        )

    return auth  # noqa: RET504


def update_edx_user_profile(user):
    """
    Updates the specified user's profile in edX. This only changes a handful of
    fields; it's mostly for syncing demographic data.

    Args:
        user(user.models.User): the user to update
    """
    if not user.openedx_user_exists:
        log.info(
            "Skipping user profile update for %s, user has no Open edX account", user
        )
        return

    # Safety net, mirroring get_edx_api_client: make sure the user actually has an
    # OpenEdxApiAuth record before we read it.
    if create_edx_auth_token(user) is None:
        log.info("Skipping user profile update for %s, could not create edX auth", user)
        return

    auth = get_valid_edx_api_auth(user)
    req_session = requests.Session()
    resp = req_session.patch(
        edx_url(urljoin(OPENEDX_UPDATE_USER_PATH, user.edx_username)),
        json=dict(  # noqa: C408
            name=user.name,
            country=user.legal_address.country if user.legal_address else None,
            state=user.legal_address.edx_us_state if user.legal_address else None,
            gender=user.user_profile.edx_gender if user.user_profile else None,
            year_of_birth=(
                user.user_profile.year_of_birth if user.user_profile else None
            ),
            level_of_education=(
                user.user_profile.level_of_education if user.user_profile else None
            ),
        ),
        headers={
            "Authorization": f"Bearer {auth.access_token}",
            "Content-Type": "application/merge-patch+json",
        },
    )

    # edX responds with 200 on success, not 201
    if resp.status_code != status.HTTP_200_OK:
        raise EdxApiUserUpdateError(
            f"Error updating Open edX user. {get_error_response_summary(resp)}"  # noqa: EM102
        )


def update_edx_user_email(user):
    """
    Updates the LMS email address for the user with the user's current email address
    utilizing the social auth (oauth) mechanism.

    Args:
        user(user.models.User): the user to update the record for
    """
    if not user.openedx_user_exists:
        log.info(
            "Skipping user email update for %s, user has no Open edX account", user
        )
        return

    with requests.Session() as req_session:
        django_session = auth_api.create_user_session(user)
        session_cookie = requests.cookies.create_cookie(
            name=settings.SESSION_COOKIE_NAME,
            domain=urlparse(settings.SITE_BASE_URL).hostname,
            path=settings.SESSION_COOKIE_PATH,
            value=django_session.session_key,
        )
        req_session.cookies.set_cookie(session_cookie)

        url = edx_url(OPENEDX_SOCIAL_LOGIN_PATH)
        resp = req_session.get(url)
        resp.raise_for_status()

        redirect_uri = urljoin(
            settings.SITE_BASE_URL, reverse(OPENEDX_AUTH_COMPLETE_URL)
        )
        url = edx_url(OPENEDX_OAUTH2_AUTHORIZE_PATH)
        params = dict(  # noqa: C408
            client_id=settings.OPENEDX_API_CLIENT_ID,
            scope=" ".join(OPENEDX_OAUTH2_SCOPES),
            redirect_uri=redirect_uri,
            response_type="code",
        )
        resp = req_session.get(url, params=params)
        resp.raise_for_status()


def _create_tokens_and_update_auth(auth, params):
    """
    Updates an OpenEdxApiAuth given the passed params

    Args:
        auth (openedx.models.OpenEdxApiAuth): the api auth credentials to update with the given params
        params (dict): the params to pass to the access token endpoint

    Returns:
        openedx.models.OpenEdxApiAuth:
            the updated auth records
    """
    resp = requests.post(edx_url(OPENEDX_OAUTH2_ACCESS_TOKEN_PATH), data=params)  # noqa: S113
    resp.raise_for_status()

    result = resp.json()

    # artificially reduce the expiry window since to cover
    expires_in = (
        result["expires_in"] - OPENEDX_OAUTH2_ACCESS_TOKEN_EXPIRY_MARGIN_SECONDS
    )

    auth.refresh_token = result["refresh_token"]
    auth.access_token = result["access_token"]
    auth.access_token_expires_on = now_in_utc() + timedelta(seconds=expires_in)
    auth.save()
    return auth


def repair_faulty_edx_user(user):
    """
    Loops through all Users that are incorrectly configured in edX and attempts to get
    them in the correct state.

    Args:
        user (User): User to repair
        platform (str): The openedx platform

    Returns:
        (bool, bool): Flags indicating whether a new edX user was created and whether a new
                edX auth token was created.
    """
    created_user, created_auth_token = False, False

    log.debug("Repairing faulty openedx user: %s", user.id)

    created_user = create_edx_user(user)

    if not hasattr(user, "openedx_api_auth"):
        create_edx_auth_token(user)
        created_auth_token = True

        if (
            find_object_with_matching_attr(
                user.openedx_users.all(), "platform", value=PLATFORM_EDX
            )
            is None
        ):
            # if we could create an auth token, then this user's just disconnected for some reason
            # so go ahead and create the OpenEdxUser record for them (if there isn't one)
            edx_user, _ = user.openedx_users.get_or_create()
            edx_user.save()

    return created_user, created_auth_token


def repair_all_faulty_openedx_users():
    """
    Loops through all Users that are incorrectly configured with the openedx and attempts to get
    them in the correct state.
    """
    users = User.faulty_users_iterator()
    repair_faulty_openedx_users(users)


def repair_faulty_openedx_users(users):
    """
    Loops through all Users that are incorrectly configured with the openedx and attempts to get
    them in the correct state.
    """
    for user in users:
        try:
            # edX is our only openedx for the time being. If a different openedx is added, this
            # function will need to be updated.
            repair_faulty_edx_user(user)
        except HTTPError as exc:  # noqa: PERF203
            log.exception(
                "Failed to repair faulty user %s (%s). %s",
                user.edx_username,
                user.email,
                get_error_response_summary(exc.response),
            )
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "Failed to repair faulty user %s (%s)", user.edx_username, user.email
            )


def get_valid_edx_api_auth(user, ttl_in_seconds=OPENEDX_AUTH_DEFAULT_TTL_IN_SECONDS):
    """
    Returns a valid api auth, possibly refreshing the tokens

    Args:
        user (users.models.User): the user to get an auth for
        ttl_in_seconds (int): how long the auth credentials need to remain
                              unexpired without needing a refresh (in seconds)

    Returns:
        auth:
            updated OpenEdxApiAuth
    """
    assert (  # noqa: S101
        ttl_in_seconds < OPENEDX_AUTH_MAX_TTL_IN_SECONDS
    ), f"ttl_in_seconds must be less than {OPENEDX_AUTH_MAX_TTL_IN_SECONDS}"

    expires_after = now_in_utc() + timedelta(seconds=ttl_in_seconds)
    auth = OpenEdxApiAuth.objects.filter(
        user=user, access_token_expires_on__gt=expires_after
    ).first()
    if not auth:
        # if the auth was no longer valid, try to update it
        with transaction.atomic():
            auth = OpenEdxApiAuth.objects.select_for_update().get(user=user)
            # check again once we have an exclusive lock, something else may have refreshed it for us
            if auth.access_token_expires_on > expires_after:
                return auth
            # it's still invalid, so refresh it now
            return _refresh_edx_api_auth(auth)
    # got a valid auth on first attempt
    return auth


def _is_dead_refresh_token_error(exc):
    """
    Determines whether a token endpoint error means the refresh token itself is dead.

    Only a 400 invalid_grant means the token is dead, which Open edX returns once it has
    been swept away by the expired-token job, rotated away, revoked (a password reset,
    retirement or support-tool disable deletes a user's tokens outright), or issued to a
    different OAuth application. Such a token can never be refreshed again, so the only
    recovery is a full re-authorization.

    The endpoint's other errors are not fixed by re-authorizing and would be hidden by
    it, so they propagate: unauthorized_client and invalid_scope mean the Open edX OAuth
    application is misconfigured, invalid_request and unsupported_grant_type mean we
    built the request wrong, and a 401 invalid_client means our credentials are wrong.

    Args:
        exc (requests.exceptions.HTTPError): the error raised by the token request

    Returns:
        bool: whether a full re-authorization should be attempted
    """
    response = exc.response
    if response is None or response.status_code != status.HTTP_400_BAD_REQUEST:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return (
        isinstance(body, dict)
        and body.get("error") == OPENEDX_OAUTH2_INVALID_GRANT_ERROR
    )


def _refresh_edx_api_auth(auth):
    """
    Updates the api tokens for the given auth

    If Open edX reports the stored refresh token is no longer usable, the tokens are
    cleared and replaced by re-running the full authorization flow. When that
    re-authorization fails the caller's transaction is left to roll the clearing back,
    so the dead record survives rather than the user losing it.

    Args:
        auth (openedx.models.OpenEdxApiAuth): the auth to update

    Returns:
        auth:
            the auth for the user, holding freshly issued tokens

    Raises:
        requests.exceptions.HTTPError: if the refresh failed for a reason re-authorizing
            cannot fix. Re-authorizing has its own failure modes, which propagate too.
        openedx.exceptions.NoEdxApiAuthError: if the user has no synced Open edX
            account, leaving nothing to re-authorize against
    """
    # Note: this is subject to thundering herd problems, we should address this at some point
    try:
        return _create_tokens_and_update_auth(
            auth,
            dict(  # noqa: C408
                refresh_token=auth.refresh_token,
                grant_type="refresh_token",
                client_id=settings.OPENEDX_API_CLIENT_ID,
                client_secret=settings.OPENEDX_API_CLIENT_SECRET,
            ),
        )
    except HTTPError as exc:
        user = auth.user
        response_summary = (
            get_error_response_summary(exc.response)
            if exc.response is not None
            else "no response available"
        )
        if not _is_dead_refresh_token_error(exc):
            # warning rather than exception: the raise below is what Sentry should
            # report, and logging at error level would file the same failure twice
            log.warning(
                "Refreshing the Open edX token for %s failed unrecoverably. %s",
                user,
                response_summary,
            )
            raise
        log.warning(
            "Open edX rejected the refresh token for %s as invalid_grant; "
            "re-running the authorization flow. %s",
            user,
            response_summary,
        )
        # cleared in place rather than deleted: get_valid_edx_api_auth holds this row
        # under select_for_update, and a waiter that unblocks on a deleted row sees no
        # row at all. Both values falsy is enough to stop create_edx_auth_token treating
        # the record as already authorized.
        auth.refresh_token = ""
        auth.access_token = ""
        auth.save(update_fields=["refresh_token", "access_token"])
        try:
            new_auth = create_edx_auth_token(user)
        except Exception:
            # distinguishes a failed recovery from an ordinary create_edx_auth_token
            # failure, which are otherwise identical in Sentry
            log.warning("Re-authorizing %s after invalid_grant failed", user)
            raise
        if new_auth is None:
            msg = f"{user!s} no longer has a synced Open edX account to re-authorize"
            raise NoEdxApiAuthError(msg) from exc
        return new_auth


def get_edx_api_client(user, ttl_in_seconds=OPENEDX_AUTH_DEFAULT_TTL_IN_SECONDS):
    """
    Gets an edx api client instance for the user

    Args:
        user (users.models.User): A user object
        ttl_in_seconds (int): number of seconds the auth credentials for this client should still be valid

    Returns:
         EdxApi: edx api client instance
    """
    # create_edx_auth_token is called here as a safety net to ensure the user always
    # has an OpenEdxApiAuth record before we try to read it. It is idempotent: internally
    # it uses get_or_create, so calling it on every request is safe and causes no side
    # effects when the record already exists.
    if create_edx_auth_token(user) is None:
        if settings.FEATURES.get(features.IGNORE_EDX_FAILURES, False):
            log.warning(
                "get_edx_api_client: user %s is not yet synced with edX, skipping", user
            )
            return None
        raise NoEdxApiAuthError(f"{user!s} is not yet synced with edX")  # noqa: EM102

    try:
        auth = get_valid_edx_api_auth(user, ttl_in_seconds=ttl_in_seconds)
    except OpenEdxApiAuth.DoesNotExist:
        raise NoEdxApiAuthError(f"{user!s} does not have an associated OpenEdxApiAuth")  # noqa: B904, EM102
    return EdxApi(
        {"access_token": auth.access_token},
        settings.OPENEDX_API_BASE_URL,
        timeout=settings.EDX_API_CLIENT_TIMEOUT,
    )


def get_edx_api_service_client():
    """
    Gets an edx api client instance for the service worker user

    Returns:
         EdxApi: edx api service worker client instance
    """
    if settings.OPENEDX_SERVICE_WORKER_API_TOKEN is None:
        raise ImproperlyConfigured("OPENEDX_SERVICE_WORKER_API_TOKEN is not set")  # noqa: EM101

    edx_client = EdxApi(
        {"access_token": settings.OPENEDX_SERVICE_WORKER_API_TOKEN},
        settings.OPENEDX_API_BASE_URL,
        timeout=settings.EDX_API_CLIENT_TIMEOUT,
    )

    return edx_client  # noqa: RET504


def get_edx_course_outline(course_id: str) -> dict:
    """
    Fetch course outline data from the Open edX course outline plugin endpoint.

    Args:
        course_id (str): edX course key (e.g., course-v1:MITx+1.00x+1T2026)
    Returns:
        dict: Parsed JSON response from the outline API
    """
    edx_client = get_edx_api_service_client()
    encoded_course_id = quote(course_id, safe="")
    outline_path = settings.OL_OPENEDX_COURSE_OUTLINE_URL.format(
        course_id=encoded_course_id
    )
    outline_url = edx_url(outline_path)
    requester = edx_client.get_requester()
    try:
        response = requester.get(outline_url)
        response.raise_for_status()
    except requests.exceptions.RequestException as exc:
        message = "Open edX course outline request failed"
        log.exception(
            "Failed to fetch Open edX course outline for course_id=%s url=%s",
            course_id,
            outline_url,
        )
        raise EdxApiCourseOutlineError(message) from exc

    try:
        return response.json()
    except (ValueError, requests.exceptions.JSONDecodeError) as exc:
        message = "Open edX course outline response was invalid"
        log.exception(
            "Open edX course outline response was not valid JSON for course_id=%s url=%s",
            course_id,
            outline_url,
        )
        raise EdxApiCourseOutlineError(message) from exc


def _request_edx_jwt(client_id: str, client_secret: str) -> dict:
    """
    Request a client-credentials JWT from Open edX

    Args:
    - client_id (str): the client ID to authenticate as
    - client_secret (str): the client secret to use for authentication
    Returns:
    - dict, the token response, with "access_token" and "expires_in"
    """
    resp = requests.post(
        edx_url(OPENEDX_OAUTH2_ACCESS_TOKEN_PATH),
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "token_type": "jwt",
        },
        timeout=settings.EDX_API_CLIENT_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def get_edx_api_jwt_client(
    client_id: str = settings.OPENEDX_API_CLIENT_ID,
    client_secret: str = settings.OPENEDX_API_CLIENT_SECRET,
    *,
    use_studio: bool = False,
) -> EdxApi:
    """
    Gets a JWT for the specified client ID, then return an edX API client that
    uses the JWT.

    Some APIs require a JWT, including user retirement and course management.
    If you need to use a specific client ID for the client, you can specify that.
    Otherwise, it will use the default OAuth2 client ID and secret, which is
    usually mitxonline-oauth-app usually.

    The JWT APIs may _require_ that there's an edX user associated with the OAuth2
    client. If your client doesn't have that, your API calls will likely fail.

    If you need to hit the Studio API (ex. for course creation), make sure you
    set settings.OPENEDX_STUDIO_API_BASE_URL and set the use_studio flag.

    Args:
    - client_id (str): the client ID to authenticate as
    - client_secret (str): the client secret to use for authentication
    Keyword Args:
    - use_studio (bool): Use the Studio API after getting the JWT.
    Returns:
    - EdxApi, with the JWT token in it for the user specified.
    """

    access_token = _request_edx_jwt(client_id, client_secret)["access_token"]

    edx_client = EdxApi(
        {
            "access_token": access_token,
        },
        settings.OPENEDX_API_BASE_URL
        if not use_studio or not settings.OPENEDX_STUDIO_API_BASE_URL
        else settings.OPENEDX_STUDIO_API_BASE_URL,
        timeout=settings.EDX_API_CLIENT_TIMEOUT,
    )

    return edx_client  # noqa: RET504


def get_edx_retirement_service_client():
    """
    Generates a JWT access token for the retirement service worker and returns the edX api client.
    """
    if not settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID:
        raise ImproperlyConfigured(
            "OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID is not set"  # noqa: EM101
        )
    elif not settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET:
        raise ImproperlyConfigured(
            "OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET is not set"  # noqa: EM101
        )

    return get_edx_api_jwt_client(
        settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID,
        settings.OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET,
    )


def get_edx_course_management_service_client():
    """
    Generate an edX API client for course management.

    Set a specific client ID/secret for this by setting OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID
    and OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET in settings. Otherwise, this
    will default to using the OPENEDX_API_CLIENT_ID.
    """

    if not settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID:
        raise ImproperlyConfigured(
            "OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID is not set"  # noqa: EM101
        )
    elif not settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET:
        raise ImproperlyConfigured(
            "OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET is not set"  # noqa: EM101
        )

    return get_edx_api_jwt_client(
        settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID,
        settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET,
        use_studio=True,
    )


def use_edx_enrollments_v2():
    """
    Whether enrollments go through the Open edX v2 enrollment API.

    The v1 API is deprecated (openedx/openedx-platform#39128) and v2 refuses the
    static service worker token, because it only accepts JWT or session auth, so
    v2 needs a client-credentials application of its own.
    """
    return bool(
        settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID
        and settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET
    )


def get_edx_api_enrollments_client():
    """
    Gets an edx api client for managing enrollments on behalf of the service worker

    Returns:
        CourseEnrollmentsV2 with a client-credentials JWT when
        use_edx_enrollments_v2() is true, otherwise CourseEnrollments with the
        static service worker token
    """
    if not use_edx_enrollments_v2():
        return get_edx_api_service_client().enrollments

    enrollments_client = EdxApi(
        {"access_token": _get_enrollments_jwt()},
        settings.OPENEDX_API_BASE_URL,
        timeout=settings.EDX_API_CLIENT_TIMEOUT,
    ).enrollments_v2
    enrollments_client.requester.hooks["response"].append(
        _retry_with_fresh_enrollments_jwt(enrollments_client.requester)
    )
    return enrollments_client


def _enrollments_jwt_cache_key():
    return f"openedx_jwt:{settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID}"


def _get_enrollments_jwt():
    """
    The enrollments service worker's JWT, reused until shortly before it
    expires. Enrollment runs once per learner action and sync once per
    dashboard load, and every token request makes the LMS write an
    AccessToken row.
    """
    access_token = cache.get(_enrollments_jwt_cache_key())
    if access_token is None:
        token = _request_edx_jwt(
            settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID,
            settings.OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET,
        )
        access_token = token["access_token"]
        cache.set(
            _enrollments_jwt_cache_key(),
            access_token,
            token["expires_in"] - OPENEDX_JWT_EXPIRY_MARGIN_SECONDS,
        )
    return access_token


def _retry_with_fresh_enrollments_jwt(session):
    """
    A response hook for the enrollments client's session that, on a 401,
    drops the cached JWT and resends the request once with a new one.

    edX can stop accepting a JWT before it expires (e.g. a signing key
    rotation). Without this every call would get a 401 until the cached JWT
    expired, and a 4xx counts against the enrollment's retries. It is a hook
    rather than a retry around each call because get_enrollments is a
    generator, so its requests happen while the caller iterates.
    """

    def hook(response, **kwargs):
        if response.status_code != status.HTTP_401_UNAUTHORIZED:
            return response
        cache.delete(_enrollments_jwt_cache_key())
        try:
            access_token = _get_enrollments_jwt()
        except ENROLLMENTS_JWT_REQUEST_ERRORS as exc:
            # Raised as an HTTPError, a 4xx from the token endpoint would be
            # taken for the enrollment call's own and count against its retries.
            raise EdxEnrollmentsJwtError from exc
        token_type = session.headers["Authorization"].split()[0]
        session.headers["Authorization"] = f"{token_type} {access_token}"
        retry = response.request.copy()
        retry.headers["Authorization"] = session.headers["Authorization"]
        # The retry goes out without this hook, so a 401 for the new JWT is
        # raised rather than retried again.
        retry.hooks = default_hooks()
        response.close()
        return session.send(retry, **kwargs)

    return hook


def get_edx_api_course_detail_client():
    """
    Gets an edx api client instance for use with the grades api

    Returns:
        CourseDetails: edx api course client instance
    """
    edx_client = get_edx_api_service_client()
    return edx_client.course_detail


def get_edx_api_lti_dup_email_client():
    """
    Gets an edx api client instance for use with the grades api

    Returns:
        CourseDetails: edx api course client instance
    """
    edx_client = get_edx_api_service_client()
    return edx_client.lti_tools


def get_edx_api_course_mode_client():
    """
    Gets an edx api client instance for use with the grades api

    Returns:
        CourseDetails: edx api course client instance
    """
    edx_client = get_edx_api_service_client()
    return edx_client.course_mode


def get_edx_api_course_list_client(*, use_jwt=True):
    """
    Gets an edx api client instance for use with the course list api

    Uses a client-credentials JWT for the courses service worker when one is
    configured, and the static service worker token otherwise. edX rate-limits
    the course list API per user, so the JWT only gets its own limit when its
    app is owned by a different user than the static token's, or once edX gives
    service users a separate rate (openedx/openedx-platform#39180). The app's
    user must be staff, or edX accepts the JWT but refuses to list courses;
    sync_course_runs switches to the static token when that happens.

    Falls back to the static token if the JWT can't be obtained, e.g. when the
    courses service worker settings fall back to an app that doesn't allow the
    client-credentials grant.

    Args:
        use_jwt (bool): False to skip the JWT and use the static token

    Returns:
        tuple: (CourseList, bool) the edx api course list client instance, and
        whether it uses the client-credentials JWT
    """
    if (
        use_jwt
        and settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID
        and settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET
    ):
        try:
            edx_client = get_edx_api_jwt_client(
                settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID,
                settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET,
            )
        except requests.HTTPError as e:
            # A 4xx means the app is set up wrong, which nothing else would
            # surface, so make sure it reaches Sentry.
            status_code = e.response.status_code if e.response is not None else None
            log.log(
                logging.ERROR
                if status_code is not None and 400 <= status_code < 500  # noqa: PLR2004
                else logging.WARNING,
                "Could not get a client-credentials JWT for the course list API "
                "(HTTP %s), using the static service worker token instead",
                status_code,
            )
        except (KeyError, ValueError) as e:
            # A 200 without a usable token also means the app is set up wrong.
            # No exc_info, the traceback's frames hold the client secret.
            log.error(  # noqa: TRY400
                "Could not get a client-credentials JWT for the course list API "
                "(%s), using the static service worker token instead",
                type(e).__name__,
            )
        except requests.RequestException as e:
            log.warning(
                "Could not get a client-credentials JWT for the course list API "
                "(%s), using the static service worker token instead",
                type(e).__name__,
            )
        else:
            # edX only accepts a JWT under the "JWT" scheme, but the client's
            # course_list property always sends "Bearer".
            return CourseList(
                edx_client.get_requester(token_type="jwt"),  # noqa: S106
                edx_client.base_url,
            ), True
    edx_client = get_edx_api_service_client()
    return edx_client.course_list, False


def get_edx_api_grades_client():
    """
    Gets an edx api client instance for use with the grades api

    Returns:
        UserCurrentGrades: edx api grades client instance
    """
    edx_client = get_edx_api_service_client()
    return edx_client.current_grades


def get_edx_grades_with_users(course_run, user=None):
    """
    Get all current grades for a course run from OpenEdX along with the enrolled user object

    Args:
        course_run (CourseRun): The course run for which to fetch the grades and users
        user (users.models.User): Limit the grades to this user

    Returns:
        List of (UserCurrentGrade, User) tuples
    """
    grades_client = get_edx_api_grades_client()
    if user:
        edx_grade = grades_client.get_student_current_grade(
            user.edx_username, course_run.courseware_id
        )
        yield edx_grade, user
    else:
        edx_course_grades = grades_client.get_course_current_grades(
            course_run.courseware_id
        )
        all_grades = list(edx_course_grades.all_current_grades)
        for edx_grade in all_grades:
            try:
                user = User.objects.get(openedx_users__edx_username=edx_grade.username)
            except User.DoesNotExist:  # noqa: PERF203
                log.warning("User with username %s not found", edx_grade.username)
            else:
                yield edx_grade, user


def existing_edx_enrollment(
    user,
    course_id,
    mode,
    is_active=True,  # noqa: FBT002
    *,
    enrollments_client=None,
):
    """
    Returns enrollment object if user is already enrolled in edx course run.

    Args:
        user (users.models.User): The user to enroll
        courseware_id : The course runs to enroll in
        mode (str): The course mode to enroll the user with
        is_active (boolean): Whether the expected course run enrollment is active.
        enrollments_client (CourseEnrollments): The client to use, so a caller
            checking several runs fetches one JWT instead of one per run.
            Defaults to get_edx_api_enrollments_client().

    Returns:
        (edx_api.enrollments.models.Enrollment or None):
            The results of enrollments via the edx API client
    """
    enrollments_client = enrollments_client or get_edx_api_enrollments_client()
    if use_edx_enrollments_v2():
        # v2's admin list is always throttled, at 120 requests a minute for
        # staff, and every check goes through the one service user. The
        # per-user list is only throttled while the LMS has
        # RateLimitConfiguration enabled.
        enrollment = enrollments_client.get_student_enrollments(
            username=user.edx_username, include_inactive=True
        ).get_enrollment_for_course(course_id)
        edx_enrollments = [] if enrollment is None else [enrollment]
    else:
        edx_enrollments = enrollments_client.get_enrollments(
            course_id=course_id, usernames=[user.edx_username]
        )
    for enrollment in edx_enrollments:
        if enrollment.mode == mode and enrollment.is_active == is_active:
            return enrollment
    return None


# What a failed JWT request for the enrollments client raises: the request
# failing, or a response without a token in it.
ENROLLMENTS_JWT_REQUEST_ERRORS = (requests.RequestException, KeyError, ValueError)


def _get_enrollments_client_to_enroll(user, course_run):
    """
    get_edx_api_enrollments_client, with a failed JWT request raised as an
    enrollment failure so enrollment callers handle it like any other.

    It is UnknownEdxApiEnrollException rather than EdxApiEnrollErrorException
    because _is_permanent_enrollment_failure counts a 4xx of the latter against
    the enrollment's retries, and a bad client secret would then use up the
    retries of every pending enrollment.
    """
    try:
        return get_edx_api_enrollments_client()
    except ENROLLMENTS_JWT_REQUEST_ERRORS as exc:
        raise UnknownEdxApiEnrollException(user, course_run, exc) from exc


def enroll_in_edx_course_runs(
    user,
    course_runs,
    *,
    mode=EDX_DEFAULT_ENROLLMENT_MODE,
    force_enrollment=True,
):
    """
    Enrolls a user in edx course runs. If the user doesn't have a valid
    set of API credentials, this will try to regenerate them (unless told not to).

    Args:
        user (users.models.User): The user to enroll
        course_runs (iterable of CourseRun): The course runs to enroll in
        mode (str): The course mode to enroll the user with
        force_enrollment (bool): If True, Enforces Enrollment after the enrollment end date
                                    has been passed or upgrade_deadline is ended

    Returns:
        list of edx_api.enrollments.models.Enrollment:
            The results of enrollments via the edx API client

    Raises:
        EdxApiEnrollErrorException: Raised if the underlying edX API HTTP request fails
        UnknownEdxApiEnrollException: Raised if an unknown error was encountered during the edX API request
    """
    # repair_faulty_edx_user's own check re-verifies existence against edX
    # over HTTP even when we already know locally that the user is synced
    # (see create_edx_user's `has_been_synced and _edx_user_exists(user)`),
    # so only pay for that round trip - plus the fresh AccessToken/OpenEdxUser
    # writes repair performs - when there's an actual local sign of trouble.
    if not user.openedx_user_exists:
        try:
            repair_faulty_edx_user(user)
        except Exception as exc:
            msg = f"Failed to verify/create user {user.edx_username} in OpenEdX"
            raise OpenEdxUserMissingError(msg) from exc

        # Only re-check after a repair attempt; re-reading the property on the
        # happy path repeats the same query (flagged as an N+1).
        openedx_user = user.openedx_users.first()
        if openedx_user is None or not openedx_user.has_been_synced:
            msg = f"User {user.edx_username} does not exist in OpenEdX and could not be created"
            raise OpenEdxUserMissingError(msg)

    # create_edx_user, which the repair above runs, clears this instance's
    # cached username itself. What it can't clear is a None cached before a
    # create_user_from_id worker wrote the row in another process:
    # establish_basket reads user.edx_username and queues that task only when
    # it is empty, so None is the only cached value that can be stale here.
    if user.edx_username is None:
        user.clear_openedx_user_cache()
    username = user.edx_username
    results = []
    enrollments_client = None
    for course_run in course_runs:
        enrollments_client = enrollments_client or _get_enrollments_client_to_enroll(
            user, course_run
        )
        try:
            enrollment = existing_edx_enrollment(
                user,
                course_run.courseware_id,
                mode=mode,
                enrollments_client=enrollments_client,
            )
            if enrollment is None:
                enrollment = enrollments_client.create_student_enrollment(
                    course_run.courseware_id,
                    mode=mode,
                    username=username,
                    force_enrollment=force_enrollment,
                )
                if not enrollment.is_active:
                    enrollment = enrollments_client.create_student_enrollment(
                        course_run.courseware_id,
                        mode=mode,
                        username=username,
                        force_enrollment=force_enrollment,
                    )
            results.append(enrollment)
        except HTTPError as exc:
            # logging is left to callers, who are best positioned to decide
            # the right level - retry_failed_edx_enrollments demotes
            # permanent per-enrollment failures to WARNING to avoid paging
            # Sentry on every retry (see MITXONLINE-5Q0); an unconditional
            # log.error here would page Sentry regardless of that decision.
            raise EdxApiEnrollErrorException(user, course_run, exc) from exc
        except Exception as exc:  # pylint: disable=broad-except
            raise UnknownEdxApiEnrollException(user, course_run, exc) from exc
    return results


def _is_permanent_enrollment_failure(exc):
    """
    Whether a failed edX enrollment attempt is unlikely to ever succeed on
    retry (expired course mode, deleted course run, etc) as opposed to a
    transient/systemic failure (5xx, rate limiting, network error).

    A systemic edX outage would otherwise cause every affected enrollment to
    fail on the same run and get counted toward the retry cap together,
    potentially exhausting all retries for perfectly healthy enrollments
    within a single extended outage window instead of just the handful that
    are actually permanently broken.
    """
    if isinstance(exc, OpenEdxUserMissingError):
        # a user edX record that repair_faulty_edx_user can't create is not
        # a transient blip in practice - see MITXONLINE-5Q0, chronic for 6+
        # months at 52k+ events with no sign of resolving itself on retry
        return True

    if not isinstance(exc, EdxApiEnrollErrorException):
        # network errors, unexpected exceptions, etc - assume transient
        return False

    response = exc.http_error.response
    if response is None:
        return False

    return (
        status.HTTP_400_BAD_REQUEST
        <= response.status_code
        < status.HTTP_500_INTERNAL_SERVER_ERROR
        and response.status_code != status.HTTP_429_TOO_MANY_REQUESTS
    )


def retry_failed_edx_enrollments():
    """
    Gathers all CourseRunEnrollments with edx_enrolled=False and retries them via the edX API.

    An enrollment that has already failed OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES
    times with a permanent, per-enrollment error (see
    _is_permanent_enrollment_failure) is excluded going forward instead of
    being retried on every run forever - see MITXONLINE-5ZV, where a handful
    of permanently-unrecoverable enrollments (expired course mode, deleted
    course run) generated hundreds of thousands of repeat failures over 6+
    months. Transient/systemic failures (edX downtime, rate limiting) don't
    count against the cap, so an outage doesn't dead-letter healthy
    enrollments that just happened to be retried during it.

    Returns:
        list of CourseRunEnrollment: All CourseRunEnrollments that were successfully retried
    """
    now = now_in_utc()
    failed_run_enrollments = courses.models.CourseRunEnrollment.objects.select_related(
        "user", "run"
    ).filter(
        user__is_active=True,
        edx_enrolled=False,
        created_on__lt=now - timedelta(minutes=OPENEDX_REPAIR_GRACE_PERIOD_MINS),
        edx_enrollment_retry_count__lt=OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES,
    )
    succeeded = []
    for enrollment in failed_run_enrollments:
        user = enrollment.user
        course_run = enrollment.run
        try:
            enroll_in_edx_course_runs(
                user, [course_run], mode=enrollment.enrollment_mode
            )
        except Exception as exc:  # pylint: disable=broad-except
            if not _is_permanent_enrollment_failure(exc):
                # transient/unexpected - worth a Sentry event since it may
                # signal a real edX outage or a new failure mode
                log.exception(str(exc))  # noqa: TRY401
                continue
            # permanent, per-enrollment failure that is already tracked via
            # edx_enrollment_retry_count and visible in the admin - logging
            # this at ERROR would send a Sentry event on every one of
            # OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES attempts for every broken
            # enrollment, which is exactly what buried MITXONLINE-5Q0 in 1.26M+
            # events. Log it at WARNING (kept in app logs, no Sentry issue)
            # instead.
            log.warning(
                "edX enrollment repair failed permanently for user %s in course run %s (%s)",
                user.edx_username,
                course_run.courseware_id,
                type(exc).__name__,
                exc_info=True,
            )
            enrollment.edx_enrollment_retry_count += 1
            enrollment.save(update_fields=["edx_enrollment_retry_count"])
            if (
                enrollment.edx_enrollment_retry_count
                >= OPENEDX_ENROLLMENT_REPAIR_MAX_RETRIES
            ):
                log.warning(
                    "Giving up on edX enrollment repair for user %s in course run "
                    "%s after %d failed attempts - will not be retried automatically",
                    user.edx_username,
                    course_run.courseware_id,
                    enrollment.edx_enrollment_retry_count,
                )
        else:
            enrollment.edx_enrolled = True
            enrollment.edx_emails_subscription = True
            enrollment.save_and_log(None)
            succeeded.append(enrollment)
            log.info(
                "Repaired edX enrollment: enrollment_id=%s user=%s run=%s "
                "mode=%s edx_enrollment_retry_count=%d",
                enrollment.id,
                user.id,
                course_run.courseware_id,
                enrollment.enrollment_mode,
                enrollment.edx_enrollment_retry_count,
            )
    return succeeded


def unenroll_edx_course_run(run_enrollment):
    """
    Unenrolls/deactivates a user in an edx course run

    Args:
        run_enrollment (CourseRunEnrollment): The enrollment record that represents the
            currently-enrolled course run

    Returns:
        edx_api.enrollments.models.Enrollment:
            The resulting Enrollment object (which should be set to inactive)

    Raises:
        EdxApiEnrollErrorException: Raised if the underlying edX API HTTP request fails
        UnknownEdxApiEnrollException: Raised if an unknown error was encountered during the edX API request
    """
    enrollments_client = _get_enrollments_client_to_enroll(
        run_enrollment.user, run_enrollment.run
    )
    try:
        deactivated_enrollment = enrollments_client.deactivate_enrollment(
            run_enrollment.run.courseware_id, username=run_enrollment.user.edx_username
        )
    except HTTPError as exc:
        raise EdxApiEnrollErrorException(run_enrollment.user, run_enrollment.run, exc)  # noqa: B904
    except Exception as exc:  # pylint: disable=broad-except  # noqa: BLE001
        raise UnknownEdxApiEnrollException(run_enrollment.user, run_enrollment.run, exc)  # noqa: B904
    else:
        return deactivated_enrollment


def update_edx_user_name(user):
    """
    Makes a request to update user's name on edx if changed in MITx Online

    Args:
        user (user.models.User): the application user

    Returns:
        edx_api.user_info.models.Info: Object representing updated details of user in edX

    Raises:
        UserNameUpdateFailedException: Raised if underlying edX API request fails due to any reason
    """
    edx_client = get_edx_api_client(user)
    if edx_client is None:
        return None
    try:
        return edx_client.user_info.update_user_name(user.edx_username, user.name)
    except Exception as exc:  # noqa: BLE001
        raise UserNameUpdateFailedException(  # noqa: B904
            "Error updating user's full name in edX.",  # noqa: EM101
            exc,
        )


def _get_edx_enrollments_to_sync(user):  # noqa: PLR0911
    """
    Get the user's enrollments from edX for sync_enrollments_with_edx

    Args:
        user (users.models.User): The user whose enrollments to get

    Returns:
        edx_api.enrollments.models.Enrollments or None: None when there is
            nothing to sync against
    """
    if not use_edx_enrollments_v2():
        client = get_edx_api_client(user)
        if client is None:
            return None
        return client.enrollments.get_student_enrollments()

    # get_edx_api_client returns None for a user edX doesn't know yet.
    if not user.openedx_user_exists:
        return None
    try:
        enrollments_client = get_edx_api_enrollments_client()
    except ENROLLMENTS_JWT_REQUEST_ERRORS:
        # As with rate limiting below, a bad secret or an edX outage shouldn't
        # fail the dashboard load that triggered the sync.
        log.exception(
            "Skipped edX enrollment sync for %s: could not get a JWT",
            user.edx_username,
        )
        return None
    try:
        return enrollments_client.get_student_enrollments(username=user.edx_username)
    except EdxEnrollmentsJwtError:
        # edX rejected the cached JWT and the request for a new one failed.
        log.exception(
            "Skipped edX enrollment sync for %s: could not get a JWT",
            user.edx_username,
        )
        return None
    except HTTPError as exc:
        # Every learner's sync now shares the service user's throttle, so
        # a busy minute shouldn't fail the dashboard load that triggered it.
        if (
            exc.response is None
            or exc.response.status_code != status.HTTP_429_TOO_MANY_REQUESTS
        ):
            raise
        log.warning(
            "Skipped edX enrollment sync for %s: rate limited", user.edx_username
        )
        return None


def sync_enrollments_with_edx(
    user: User,
) -> SyncResult[courses.models.CourseRunEnrollment]:
    """Syncs enrollment records so that local enrollments match the enrollment data in edX"""
    edx_enrollments = _get_edx_enrollments_to_sync(user)
    if edx_enrollments is None:
        return SyncResult()
    local_enrollments = (
        user.courserunenrollment_set(manager="all_objects")
        .filter(user=user)
        .exclude(run__courseware_id=None)
        .order_by("run__courseware_id")
        .all()
    )
    local_enrollments_map = {
        enrollment.run.courseware_id: enrollment for enrollment in local_enrollments
    }
    local_only_ids, common_ids, edx_only_ids = get_partitioned_set_difference(
        set(local_enrollments_map.keys()), set(edx_enrollments.enrollments.keys())
    )
    results = SyncResult()
    # Sync active status for local enrollments that have an equivalent enrollment in edX
    for courseware_id in common_ids:
        edx_enrollment = edx_enrollments.enrollments[courseware_id]
        local_enrollment = local_enrollments_map[courseware_id]
        if local_enrollment.active and not edx_enrollment.is_active:
            local_enrollment.deactivate_and_save(
                change_status=ENROLL_CHANGE_STATUS_UNENROLLED
            )
            results.deactivated.append(local_enrollment)
        elif not local_enrollment.active and edx_enrollment.is_active:
            local_enrollment.reactivate_and_save()
            results.reactivated.append(local_enrollment)
    # Create enrollment records for any enrollments that exist in edX but not locally
    if edx_only_ids:
        run_values_list = courses.models.CourseRun.objects.filter(
            courseware_id__in=edx_only_ids
        ).values("id", "courseware_id")
        for run_values in run_values_list:
            local_enrollment = user.courserunenrollment_set.create(
                user=user,
                run_id=run_values["id"],
                edx_enrolled=True,
                active=edx_enrollments.enrollments[
                    run_values["courseware_id"]
                ].is_active,
            )
            results.created.append(local_enrollment)

    # Confirm if local_only_ids are actually active enrollments before logging these as error
    local_only_active_ids = (
        user.courserunenrollment_set(manager="all_objects")
        .filter(user=user, run__courseware_id__in=local_only_ids, active=True)
        .values_list("run__courseware_id", flat=True)
    )
    # Log an error if any enrollments exist locally but not in edX
    if local_only_active_ids:
        log.error(
            "Found local enrollments with no equivalent enrollment in edX for User - %s (CourseRunEnrollment ids: %s)",
            user.edx_username,
            str(local_only_active_ids),
        )
    return results


def subscribe_to_edx_course_emails(user, course_run):
    """
    Subscribes a user to course emails in edX

    Args:
        user (users.models.User): The user that will be subscribed
        course_run (CourseRun): The course runs to subscribe to

    Returns:
        boolean:
            either subscribed successfully or not

    Raises:
        EdxApiEmailSettingsErrorException: Raised if the underlying edX API HTTP request fails
        EdxApiChangeEmailSettingsException: Raised if an unknown error was encountered during the edX API request
    """
    edx_client = get_edx_api_client(user)
    if edx_client is None:
        return None
    try:
        result = edx_client.email_settings.subscribe(course_run.courseware_id)
    except HTTPError as exc:
        raise EdxApiEmailSettingsErrorException(user, course_run, exc) from exc
    except Exception as exc:
        raise UnknownEdxApiEmailSettingsException(user, course_run, exc) from exc
    return result


def unsubscribe_from_edx_course_emails(user, course_run):
    """
    Unsubscribes a user from an edX course

    Args:
        user (users.models.User): The user to unsubscribe
        course_run (CourseRun): The enrolled course run

    Returns:
        boolean:
            either unsubscribed successfully or not

    Raises:
        EdxApiEmailSettingsErrorException: Raised if the underlying edX API HTTP request fails
        EdxApiChangeEmailSettingsException: Raised if an unknown error was encountered during the edX API request
    """
    edx_client = get_edx_api_client(user)
    if edx_client is None:
        return None
    try:
        result = edx_client.email_settings.unsubscribe(course_run.courseware_id)
    except HTTPError as exc:
        raise EdxApiEmailSettingsErrorException(user, course_run, exc) from exc
    except Exception as exc:
        raise UnknownEdxApiEmailSettingsException(user, course_run, exc) from exc
    return result


def validate_username_email_with_edx(edx_username, email):
    """
    Returns validation message after validating it with edX.

    Args:
        edx_username (str): the username in edx
        email (str): the email

    Raises:
        EdxApiRegistrationValidationException: Raised if response status is not OK.
    """

    req_session = requests.Session()
    req_session.headers.update(
        {ACCESS_TOKEN_HEADER_NAME: settings.MITX_ONLINE_REGISTRATION_ACCESS_TOKEN}
    )
    resp = req_session.post(
        edx_url(OPENEDX_REGISTRATION_VALIDATION_PATH),
        data=dict(  # noqa: C408
            username=edx_username,
            email=email,
        ),
    )
    if resp.status_code != status.HTTP_200_OK:
        raise EdxApiRegistrationValidationException(edx_username, resp)
    result = resp.json()
    return result["validation_decisions"]


def bulk_retire_edx_users(edx_usernames):
    """
    Bulk retires edX users.

    This method calls edX bulk retirement API to initiate the user retirement on edX.
    Users will be moved to the pending retirement state and then retirement will be carried out by our
    tubular concourse pipeline.

    Args:
        edx_usernames (str): Comma separated usernames
    """
    edx_client = get_edx_retirement_service_client()
    response = edx_client.bulk_user_retirement.retire_users(
        {"usernames": edx_usernames}
    )
    return response  # noqa: RET504


def get_edx_course(course_id: str, *, client: EdxApi | None = None) -> CourseRun:
    """
    Get information about a course from edX.

    Args:
    - course_id (str): the readable ID for the course run.
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - edx_api.course_runs.models.CourseRun: the course run details
    """

    edx_client = client if client else get_edx_course_management_service_client()

    return edx_client.course_runs.get_course_run(course_id)


def get_edx_course_list(
    page_url: str | None = None, *, client: EdxApi | None = None
) -> CourseRunList:
    """
    Get the paginated list of course runs from edX.

    Args:
    - page_url (str): The page to retreive. This is part of the CourseRunList object.
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - edx_api.course_runs.models.CourseRunList: paginated list of course runs
    """

    edx_client = client if client else get_edx_course_management_service_client()

    return edx_client.course_runs.get_course_runs_list(page_url)


def clone_edx_course(
    existing_course_id: str, new_course_id: str, *, client: EdxApi | None = None
) -> CourseRun | bool:
    """
    Clone an edX course run.

    Args:
    - existing_course_id: the readable ID of the course to use as the base
    - new_course_id: the readable ID of the new course
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - bool or edx_api.course_runs.models.CourseRun: the new course run details, or
      False if an error occurred
    """

    edx_client = client if client else get_edx_course_management_service_client()

    resp = edx_client.course_runs.clone_course_run(existing_course_id, new_course_id)

    if resp.ok:
        return get_edx_course(new_course_id)

    return False


def create_edx_course(  # noqa: PLR0913
    org: str,
    number: str,
    run: str,
    title: str,
    pacing_type: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    enrollment_start: datetime | None = None,
    enrollment_end: datetime | None = None,
    *,
    client: EdxApi | None = None,
) -> CourseRun:
    """
    Create a new, blank edX course run.

    Args:
    - org (str): Organization for the new course run.
    - number (str): Course number for the new course run. (Without 'course-v1')
    - run (str): The run id for the new course run.
    - title (str): The title of the new course run.
    - pacing_type (str, optional): The pacing type for the new course run. Defaults to None.
    - start (datetime, optional): The start date for the new course run. Defaults to None.
    - end (datetime, optional): The end date for the new course run. Defaults to None.
    - enrollment_start (datetime, optional): The enrollment start date for the new course run. Defaults to None.
    - enrollment_end (datetime, optional): The enrollment end date for the new course run. Defaults to None.
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - edx_api.course_runs.models.CourseRun: the course run details
    """

    edx_client = client if client else get_edx_course_management_service_client()

    return edx_client.course_runs.create_course_run(
        org,
        number,
        run,
        title,
        pacing_type,
        start,
        end,
        enrollment_start,
        enrollment_end,
    )


def update_edx_course(  # noqa: PLR0913
    course_id: str,
    title: str | None = None,
    pacing_type: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    enrollment_start: datetime | None = None,
    enrollment_end: datetime | None = None,
    *,
    client: EdxApi | None = None,
) -> CourseRun:
    """
    Update an existing edX course run.

    Args:
    - course_id (str): The readable ID of the course run to edit.
    - title (str): The title of the new course run.
    - pacing_type (str, optional): The pacing type for the new course run. Defaults to None.
    - start (datetime, optional): The start date for the new course run. Defaults to None.
    - end (datetime, optional): The end date for the new course run. Defaults to None.
    - enrollment_start (datetime, optional): The enrollment start date for the new course run. Defaults to None.
    - enrollment_end (datetime, optional): The enrollment end date for the new course run. Defaults to None.
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - edx_api.course_runs.models.CourseRun: the course run details
    """
    edx_client = client if client else get_edx_course_management_service_client()

    return edx_client.course_runs.update_course_run(
        course_id, title, pacing_type, start, end, enrollment_start, enrollment_end
    )


def fix_cloned_run_data(target_course: CourseRun, *, edx_client=None) -> CourseRun:
    """Fix the title, pacing, and dates for a newly cloned run."""

    course_params = [
        target_course.readable_id,
        target_course.title,
        "self_paced" if target_course.is_self_paced else "instructor_paced",
    ]

    if target_course.start_date and target_course.end_date:
        course_params.append(target_course.start_date)
        course_params.append(target_course.end_date)

        if target_course.enrollment_start and target_course.enrollment_end:
            course_params.append(target_course.enrollment_start)
            course_params.append(target_course.enrollment_end)

    return update_edx_course(
        *course_params,
        client=edx_client,
    )


def process_course_run_clone(
    target_course: CourseRun,
    base_course_key: str,
    *,
    clone: CourseRunClone | None = None,
):
    """
    Clone a course run in edX, using details from a set of MITx Online runs.

    In edX, re-running a course copies course content into the new run, and allows
    you to change certain parameters of the resulting run. Depending on final setup,
    the new run gets content updates from the parent course run.

    Re-running a course will instruct edX to re-run the specified base course,
    using the parameters of the specified target course for the new run, including
    the course run key (readable ID/courseware ID). Therefore, to use this, the
    target_course must be set up properly before passing it in. Ensure that the
    courseware ID is set up properly - including any run tag or organization field
    changes - and that the run dates are set if necessary. Note that enrollment
    dates can only be set if the course has a start and end date.

    We'll kick off the re-run process, then update the new run with the data from
    the target_course and ensure that the course modes are in as specified in the
    target_course.

    The base course can just be a course run key (as a string); it does not need
    to exist in MITx Online.

    The target course must _not_ exist in edX, unless `clone` shows an earlier
    attempt already asked edX to create it. Then the clone request is skipped
    and only the run data and modes are pushed, so a retry after a clone call
    that edX completed but we did not see finish does not fail forever.

    Args:
    - target_course (CourseRun): The CourseRun to create in edX.
    Kwargs:
    - base_course_key (str): The key of the course to re-run.
    - clone (CourseRunClone): the run's clone progress record, if tracked.
    """

    edx_client = get_edx_api_jwt_client(
        settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID,
        settings.OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET,
        use_studio=True,
    )

    # Ensure the base course exists on the edX side. You may pass a key in that
    # does not exist in MITx Online, so we can't just check locally.
    get_edx_course(base_course_key, client=edx_client)

    try:
        get_edx_course(target_course.readable_id, client=edx_client)
    except CourseRunAPIError as exc:
        # Only a 404 says the target is absent. Anything else (auth, a 5xx) says
        # nothing about it, and treating it as absent would stamp the request
        # and clone over whatever is there. Re-raise so the task retries.
        cause = exc.__cause__
        if not (
            isinstance(cause, HTTPError)
            and cause.response is not None
            and cause.response.status_code == status.HTTP_404_NOT_FOUND
        ):
            raise
        target_exists = False
    else:
        target_exists = True

    if target_exists and not (clone and clone.clone_requested_at):
        msg = f"Course ID {target_course.readable_id} was found in edX. Can't continue."
        raise ValueError(msg)

    if target_exists:
        log.info(
            "Course ID %s is already in edX from an earlier clone attempt, "
            "skipping the clone request",
            target_course.readable_id,
        )
    else:
        if clone:
            clone.mark_requested()

        resp = clone_edx_course(
            base_course_key, target_course.readable_id, client=edx_client
        )

        if not resp:
            msg = f"Couldn't clone {base_course_key} to {target_course.readable_id}."
            raise ValueError(msg)

    # We should have the target course in edX now. We need to update it with the
    # data from our course run.
    # Run these after the transaction that this will most likely be
    transaction.on_commit(partial(fix_cloned_run_data, target_course=target_course))
    transaction.on_commit(partial(push_edx_modes_from_run, course_run=target_course))


def get_edx_course_modes(
    course_id: str, *, client: EdxApi | None = None
) -> list[CourseMode]:
    """
    Get the current modes for a given course.

    Args:
    - course_id (str): the readable ID of the course to use as the base
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - list(edx_api.course_detail.models.CourseMode): the modes configured for the course
    """

    edx_client = client if client else get_edx_api_service_client()

    return edx_client.course_mode.get_course_modes(course_id=course_id)


def get_edx_course_mode(
    course_id: str, mode_slug: str, *, client: EdxApi | None = None
) -> CourseMode:
    """
    Get the specified mode for a given course.

    Args:
    - course_id: the readable ID of the course to use as the base
    - mode_slug: the slug of the mode you want to retrieve (audit, verified, etc)
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - list(edx_api.course_detail.models.CourseMode): the modes configured for the course
    """

    edx_client = client if client else get_edx_api_service_client()

    return edx_client.course_mode.get_course_mode(
        course_id=course_id, mode_slug=mode_slug
    )


def create_edx_course_mode(  # noqa: PLR0913
    course_id: str,
    mode_slug: str,
    mode_display_name: str,
    *,
    description: str | None = None,
    currency: str = "USD",
    expiration_datetime: datetime | None = None,
    client: EdxApi | None = None,
    min_price: int = 0,
) -> CourseMode:
    """Create a course mode for the given edX course."""

    edx_client = client if client else get_edx_api_service_client()

    return edx_client.course_mode.create_course_mode(
        course_id=course_id,
        mode_slug=mode_slug,
        mode_display_name=mode_display_name,
        description=description,
        currency=currency,
        expiration_datetime=str(expiration_datetime) if expiration_datetime else None,
        min_price=min_price,
    )


def update_edx_course_mode(  # noqa: PLR0913
    course_id: str,
    mode_slug: str,
    mode_display_name: str,
    *,
    description: str | None = None,
    currency: str = "USD",
    expiration_datetime: datetime | None = None,
    client: EdxApi | None = None,
    min_price: int = 0,
) -> None:
    """
    Update a course mode for the given edX course.

    Returns None - edx-api-client's update_course_mode has no return value, and
    edX answers the PATCH with 204 No Content.

    Note that every non-None argument here is sent to edX and overwrites what is
    already there, so callers doing a partial update (e.g. only the expiration
    date) must pass the mode's current values for everything else. In particular
    `min_price` defaults to 0 rather than None, so leaving it out zeroes the
    price of a paid mode.
    """

    edx_client = client if client else get_edx_api_service_client()

    edx_client.course_mode.update_course_mode(
        course_id=course_id,
        mode_slug=mode_slug,
        mode_display_name=mode_display_name,
        description=description,
        currency=currency,
        expiration_datetime=str(expiration_datetime) if expiration_datetime else None,
        min_price=min_price,
    )


def delete_edx_course_mode(
    course_id: str, mode_slug: str, *, client: EdxApi | None = None
):
    """Delete the specified course mode from the edX course."""

    edx_client = client if client else get_edx_api_service_client()

    return edx_client.course_mode.delete_course_mode(
        course_id=course_id,
        mode_slug=mode_slug,
    )


def push_edx_modes_from_run(course_run: CourseRun, *, edx_client=None) -> int:
    """Push course modes from the run into edX. Returns the number of modes created."""

    existing_mode_slugs = [edx_mode.mode_slug for edx_mode in course_run.edx_modes]
    created_count = 0

    for mode in course_run.enrollment_modes.all():
        if mode.mode_slug not in existing_mode_slugs:
            # If the mode requires payment, the price gets set to a nominal amount
            # because it just needs to be non-zero. edX doesn't need to know what
            # the price actually is, which is sometimes ambiguous anyway.

            create_edx_course_mode(
                course_id=course_run.courseware_id,
                mode_slug=mode.mode_slug,
                mode_display_name=mode.mode_display_name,
                min_price=(1 if mode.requires_payment else 0),
                # The CourseRun post_save signal skips new runs because their edX
                # course doesn't exist yet, so this is where a rerun's deadline
                # reaches edX.
                expiration_datetime=(
                    course_run.upgrade_deadline
                    if mode.mode_slug == EDX_ENROLLMENT_VERIFIED_MODE
                    else None
                ),
                client=edx_client,
            )
            created_count += 1

    return created_count


def _notification_preferences_headers(user):
    """
    Build Authorization headers that let us call the LMS as the learner.

    create_edx_auth_token() is called first as a safety net: it is idempotent
    (get_or_create internally), so a user provisioned purely through the API
    gateway still ends up with an OpenEdxApiAuth record before we read it.
    This mirrors get_edx_api_client().

    Args:
        user (users.models.User): the learner whose identity to borrow

    Returns:
        dict: request headers carrying the learner's bearer token

    Raises:
        NoEdxApiAuthError: if the user has no usable Open edX auth
    """
    # create_edx_auth_token and the token refresh both call raise_for_status
    # internally, so failures arrive as HTTPError / OpenEdXOAuth2Error. Those
    # are not all the same thing, and the difference matters to the learner:
    #
    #   * no OpenEdxUser / no OpenEdxApiAuth row -> this learner has no usable
    #     Open edX identity, which is the "still being set up" case
    #     (NoEdxApiAuthError). A dead refresh token lands here too: the refresh
    #     recovers from invalid_grant itself by re-authorizing, and raises
    #     NoEdxApiAuthError when there is no synced account to re-authorize.
    #   * any HTTPError that still escapes -- a 5xx, bad client credentials,
    #     or a 400 the refresh deliberately does not recover from
    #     (misconfiguration) -- or a handshake that never came back with a code
    #     -> the token service or its configuration is at fault, not this
    #     learner's account. Surface it as an upstream failure so a synced
    #     learner gets an accurate, retryable status instead of a misleading 409.
    try:
        if create_edx_auth_token(user) is None:
            raise NoEdxApiAuthError(f"{user!s} is not yet synced with edX")  # noqa: EM102
        auth = get_valid_edx_api_auth(user)
    except OpenEdxApiAuth.DoesNotExist:
        raise NoEdxApiAuthError(  # noqa: B904
            f"{user!s} does not have an associated OpenEdxApiAuth"  # noqa: EM102
        )
    except HTTPError as exc:
        raise EdxApiNotificationPreferencesError(  # noqa: B904
            f"Open edX token service failed for {user!s}: {exc!s}",  # noqa: EM102
            status_code=getattr(exc.response, "status_code", None),
        )
    except requests.exceptions.RequestException as exc:
        # Must follow the HTTPError branch, which is a subclass: this is the
        # token service timing out or refusing the connection.
        raise EdxApiNotificationPreferencesError(  # noqa: B904
            f"Could not reach the Open edX token service for {user!s}: {exc!s}"  # noqa: EM102
        )
    except OpenEdXOAuth2Error as exc:
        raise EdxApiNotificationPreferencesError(  # noqa: B904
            f"Open edX OAuth2 handshake failed for {user!s}: {exc!s}"  # noqa: EM102
        )

    return {"Authorization": f"Bearer {auth.access_token}"}


def get_notification_preferences(user):
    """
    Fetch the learner's notification preferences from Open edX.

    Args:
        user (users.models.User): the learner

    Returns:
        dict: the LMS response body

    Raises:
        NoEdxApiAuthError: if the user has no usable Open edX auth
        EdxApiNotificationPreferencesError: if the LMS rejects the request
    """
    headers = _notification_preferences_headers(user)
    try:
        resp = requests.get(
            edx_url(OPENEDX_NOTIFICATION_PREFERENCES_PATH),
            headers=headers,
            timeout=settings.EDX_API_CLIENT_TIMEOUT,
        )
    except requests.exceptions.RequestException as exc:
        # A timeout or connection failure is still an upstream failure; without
        # this it escapes the view as a 500 instead of a 502.
        raise EdxApiNotificationPreferencesError(
            f"Could not reach Open edX to fetch notification preferences: {exc!s}"  # noqa: EM102
        ) from exc

    if resp.status_code != status.HTTP_200_OK:
        raise EdxApiNotificationPreferencesError(
            f"Error fetching Open edX notification preferences. {get_error_response_summary(resp)}",  # noqa: EM102
            status_code=resp.status_code,
        )

    try:
        return resp.json()
    except requests.exceptions.JSONDecodeError as exc:
        raise EdxApiNotificationPreferencesError(
            "Open edX returned notification preferences that were not valid JSON"  # noqa: EM101
        ) from exc


def update_notification_preference(user, preference):
    """
    Update a single notification preference field for the learner.

    The upstream API is deliberately one-field-at-a-time; `preference` is the
    already-validated body (notification_app, notification_type,
    notification_channel and either value or email_cadence).

    Args:
        user (users.models.User): the learner
        preference (dict): the validated single-field update

    Returns:
        dict: the LMS response body

    Raises:
        NoEdxApiAuthError: if the user has no usable Open edX auth
        EdxApiNotificationPreferencesError: if the LMS rejects the request
    """
    headers = {
        **_notification_preferences_headers(user),
        "Content-Type": "application/json",
    }
    try:
        resp = requests.put(
            edx_url(OPENEDX_NOTIFICATION_PREFERENCES_PATH),
            json=preference,
            headers=headers,
            timeout=settings.EDX_API_CLIENT_TIMEOUT,
        )
    except requests.exceptions.RequestException as exc:
        raise EdxApiNotificationPreferencesError(
            f"Could not reach Open edX to update notification preferences: {exc!s}"  # noqa: EM102
        ) from exc

    if resp.status_code != status.HTTP_200_OK:
        raise EdxApiNotificationPreferencesError(
            f"Error updating Open edX notification preferences. {get_error_response_summary(resp)}",  # noqa: EM102
            status_code=resp.status_code,
        )

    try:
        return resp.json()
    except requests.exceptions.JSONDecodeError as exc:
        raise EdxApiNotificationPreferencesError(
            "Open edX returned a notification preferences update that was not valid JSON"  # noqa: EM101
        ) from exc


def get_edx_mode_expiration(edx_mode: CourseMode) -> datetime | None:
    """
    Read expiration_datetime off an edX course mode without letting a malformed
    value blow up the caller.

    edx-api-client parses the raw string with dateutil and only guards against
    a missing key, so a non-null-but-unparseable value (e.g. "") raises
    ParserError instead of returning None.
    """

    try:
        return edx_mode.expiration_datetime
    except ValueError:
        log.warning(
            "Could not parse expiration_datetime %r on the %s mode of %s",
            edx_mode.json.get("expiration_datetime"),
            edx_mode.mode_slug,
            edx_mode.course_id,
        )
        return None


def get_edx_verified_mode(
    courseware_id: str, *, client: EdxApi | None = None
) -> CourseMode | None:
    """
    Get the verified course mode for an edX course, or None if it has none.

    Args:
    - courseware_id (str): the edX course ID
    Keyword Args:
    - client (EdxApi): edX client (if you want to reuse one)
    Returns:
    - CourseMode or None
    """

    edx_client = client if client else get_edx_api_service_client()

    return find_object_with_matching_attr(
        get_edx_course_modes(courseware_id, client=edx_client),
        "mode_slug",
        EDX_ENROLLMENT_VERIFIED_MODE,
    )


def sync_courserun_upgrade_deadline_to_edx(
    course_run: "courses.models.CourseRun", *, client: EdxApi | None = None
) -> UpgradeDeadlineSyncResult:
    """
    Push a CourseRun's upgrade_deadline into the expiration_datetime of its
    verified course mode in edX.

    MITx Online's upgrade_deadline is what actually gates paid enrollment (it
    drives CourseRun.is_upgradable, which gates checkout), while edX keeps its
    own copy on the verified mode. Nothing synced the two, so edX's copy drifted
    - it gets rewritten to the course end minus a configurable window on every
    Studio publish. This makes MITx Online authoritative: whatever a staff
    member sets here is pushed to edX, and setting expiration_datetime flips
    edX's expiration_datetime_is_explicit flag, which stops the publish signal
    from overwriting it again.

    Args:
        course_run (CourseRun): the run whose deadline should be pushed.
        client (EdxApi): optional edX client to reuse across calls.

    Returns:
        UpgradeDeadlineSyncResult: what happened. The task records it as its
            result; reconcile_upgrade_deadlines --fix calls this directly to pin
            unpinned runs.

    Raises:
        HTTPError: if the edX API rejects the read or the write.
    """

    edx_client = client if client else get_edx_api_service_client()

    verified_mode = get_edx_verified_mode(course_run.courseware_id, client=edx_client)

    if verified_mode is None:
        log.warning(
            "No %s mode exists in edX for %s, so there is no upgrade deadline to set",
            EDX_ENROLLMENT_VERIFIED_MODE,
            course_run.courseware_id,
        )
        return UpgradeDeadlineSyncResult.NO_VERIFIED_MODE

    edx_deadline = get_edx_mode_expiration(verified_mode)
    new_deadline = course_run.upgrade_deadline

    if new_deadline is None:
        if edx_deadline is None:
            return UpgradeDeadlineSyncResult.UNCHANGED
        log.warning(
            CANNOT_CLEAR_DEADLINE_MSG.format(
                courseware_id=course_run.courseware_id,
                edx_deadline=edx_deadline.isoformat(),
            )
        )
        return UpgradeDeadlineSyncResult.CLEAR_UNSUPPORTED

    # A matching date is only safe to skip once edX marks it explicit. Until
    # then, edX treats it as its own default (course end minus a window) and
    # rewrites it on every Studio publish. Sending the date sets the flag.
    if (
        edx_deadline == new_deadline
        and verified_mode.json.get("expiration_datetime_is_explicit") is True
    ):
        log.debug(
            "edX already has upgrade deadline %s for %s",
            new_deadline.isoformat(),
            course_run.courseware_id,
        )
        return UpgradeDeadlineSyncResult.UNCHANGED

    # Every non-None field we send overwrites edX's copy, so echo the mode's
    # current values back and let only expiration_datetime actually change.
    # min_price especially: update_edx_course_mode defaults it to 0, which would
    # turn the paid mode free.
    update_edx_course_mode(
        course_id=course_run.courseware_id,
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
        mode_display_name=verified_mode.mode_display_name,
        description=verified_mode.description,
        currency=verified_mode.currency or "USD",
        min_price=verified_mode.min_price or 0,
        expiration_datetime=new_deadline,
        client=edx_client,
    )

    log.info(
        "Pushed upgrade deadline %s to the edX %s mode of %s (was %s)",
        new_deadline.isoformat(),
        EDX_ENROLLMENT_VERIFIED_MODE,
        course_run.courseware_id,
        edx_deadline.isoformat() if edx_deadline else None,
    )
    return UpgradeDeadlineSyncResult.UPDATED
