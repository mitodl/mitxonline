"""Utils tests"""

from datetime import date, datetime
from threading import Timer
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from mitol.common.utils.urls import remove_password_from_url

from main.models import AuditModel
from main.settings import TIME_ZONE
from main.utils import (
    date_to_datetime,
    get_field_names,
    get_js_settings,
    get_learn_base_url,
    get_learn_product_url,
    get_partitioned_set_difference,
    get_redis_lock,
    keycloak_realm_url,
    parse_supplied_date,
)


def test_get_field_names():
    """
    Assert that get_field_names does not include related fields
    """
    assert set(get_field_names(AuditModel)) == {
        "data_before",
        "data_after",
        "acting_user",
        "created_on",
        "updated_on",
        "call_stack",
    }


def test_get_js_settings(settings, rf):
    """Test get_js_settings"""
    settings.GA_TRACKING_ID = "fake"
    settings.ENVIRONMENT = "test"
    settings.VERSION = "4.5.6"
    settings.EMAIL_SUPPORT = "support@text.com"

    request = rf.get("/")

    assert get_js_settings(request) == {
        "gaTrackingID": "fake",
        "environment": settings.ENVIRONMENT,
        "sentry_dsn": remove_password_from_url(settings.SENTRY_DSN),
        "release_version": settings.VERSION,
        "support_email": settings.EMAIL_SUPPORT,
        "site_name": settings.SITE_NAME,
        "features": {},
        "posthog_api_token": settings.POSTHOG_PROJECT_API_KEY,
        "posthog_api_host": settings.POSTHOG_API_HOST,
        "mit_learn_terms_url": settings.MIT_LEARN_TERMS_URL,
        "mit_learn_privacy_url": settings.MIT_LEARN_PRIVACY_URL,
        "mit_learn_honor_code_url": settings.MIT_LEARN_HONOR_CODE_URL,
        "mit_learn_base_url": settings.MIT_LEARN_BASE_URL,
    }


@pytest.mark.parametrize(
    "base_url",
    [
        "https://learn.mit.edu",
        "https://rc.learn.mit.edu",
        "http://open.odl.local:8065",
    ],
)
def test_get_learn_base_url(settings, base_url):
    """Test that get_learn_base_url returns the configured MIT_LEARN_BASE_URL setting"""
    settings.MIT_LEARN_BASE_URL = base_url
    assert get_learn_base_url() == base_url


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://sso.example.mit.edu", "https://sso.example.mit.edu/realms/olapps"),
        ("https://sso.example.mit.edu/", "https://sso.example.mit.edu/realms/olapps"),
        ("https://example.mit.edu/kc", "https://example.mit.edu/kc/realms/olapps"),
        ("https://example.mit.edu/kc/", "https://example.mit.edu/kc/realms/olapps"),
    ],
)
def test_keycloak_realm_url_keeps_a_path_in_the_base_url(settings, base_url, expected):
    """A base URL with a path keeps it, with or without a trailing slash."""
    settings.KEYCLOAK_BASE_URL = base_url
    settings.KEYCLOAK_REALM_NAME = "olapps"
    assert keycloak_realm_url() == expected


@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        (
            "https://learn.mit.edu",
            "https://learn.mit.edu/courses/course-v1:MITx+DEDP",
        ),
        (
            "https://rc.learn.mit.edu",
            "https://rc.learn.mit.edu/courses/course-v1:MITx+DEDP",
        ),
        (
            "https://ci.learn.mit.edu",
            "https://ci.learn.mit.edu/courses/course-v1:MITx+DEDP",
        ),
    ],
)
def test_get_learn_product_url_courses(settings, base_url, expected_url):
    """Test that get_learn_product_url builds the correct course URL from the base URL"""
    settings.MIT_LEARN_BASE_URL = base_url
    assert get_learn_product_url("courses", "course-v1:MITx+DEDP") == expected_url


def test_get_learn_product_url_programs(settings):
    """Test that get_learn_product_url builds the correct program URL"""
    settings.MIT_LEARN_BASE_URL = "https://learn.mit.edu"
    assert (
        get_learn_product_url("programs", "program-v1:MITx+DEDP")
        == "https://learn.mit.edu/programs/program-v1:MITx+DEDP"
    )


def test_get_partitioned_set_difference():
    """
    get_partitioned_set_difference should return a tuple with unique and common items between two sets
    """
    set1 = {1, 2, 3, 4}
    set2 = {3, 4, 5, 6}
    assert get_partitioned_set_difference(set1, set2) == ({1, 2}, {3, 4}, {5, 6})
    set2 = {3, 4}
    assert get_partitioned_set_difference(set1, set2) == ({1, 2}, {3, 4}, set())


def test_parse_supplied_data():
    """Tests that this returns a datetime, or throws an exception"""

    successful_return = parse_supplied_date("2022-07-01")

    assert isinstance(successful_return, datetime)
    assert successful_return.year == 2022
    assert successful_return.month == 7
    assert successful_return.day == 1
    assert successful_return.tzinfo == ZoneInfo(TIME_ZONE)

    with pytest.raises(Exception):  # noqa: B017, PT011
        parse_supplied_date("this date isn't a date at all")


def test_date_to_datetime():
    """Tests that this returns a datetime, or throws an exception"""

    successful_return = date_to_datetime(date(2022, 7, 1), TIME_ZONE)

    assert isinstance(successful_return, datetime)
    assert successful_return.year == 2022
    assert successful_return.month == 7
    assert successful_return.day == 1
    assert successful_return.tzinfo == ZoneInfo(TIME_ZONE)

    with pytest.raises(AttributeError):
        date_to_datetime("this date isn't a date at all", TIME_ZONE)


def test_get_redis_lock():
    """A second caller waits for the lock, and gets it when it is released"""
    name = f"test-lock-{uuid4()}"
    holder = get_redis_lock(name, expire=30)
    waiter = get_redis_lock(name, expire=30)

    assert holder.acquire(blocking=False)
    start = monotonic()
    assert not waiter.acquire(timeout=1)
    assert monotonic() - start >= 0.9

    release = Timer(0.5, holder.release)
    release.start()
    start = monotonic()
    assert waiter.acquire(timeout=8)
    # Woken by the release, not by its own timeout.
    assert monotonic() - start < 6
    release.join()
    waiter.release()
