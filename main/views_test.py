"""
Test end to end django views.
"""

import pytest
from django.test import Client
from django.urls import reverse

from cms.models import SiteBanner
from users.factories import UserFactory

pytestmark = [
    pytest.mark.django_db,
]


def test_cms_signin_redirect_to_site_signin(client):
    """Test redirect from CMS login to site login."""
    # Test direct call to CMS login redirect
    response = client.get("/cms/login", follow=False)
    assert response.status_code == 302
    expected_redirect = "/login/?next=http%3A//testserver/cms/"
    assert response.url == expected_redirect


def test_create_account_redirects_anonymous_user_to_login(client):
    """The old /create-account/ entry point sends anonymous users to the gateway login"""
    response = client.get("/create-account/", follow=False)
    assert response.status_code == 302
    assert response.url == "/login/?next=http%3A//testserver/dashboard/"


def test_create_account_redirects_signed_in_user_to_dashboard(user_client):
    """The old /create-account/ entry point sends signed-in users to the dashboard"""
    response = user_client.get("/create-account/", follow=False)
    assert response.status_code == 302
    assert response.url == reverse("user-dashboard")


@pytest.mark.parametrize(
    "url_name", ["user-dashboard", "staff-dashboard", "catalog", "account-settings"]
)
def test_never_cache_views(staff_client, url_name):
    """
    Test that the staff dashboard and the dashboard, catalog and account
    settings redirects instruct clients not to cache the response
    """
    response = staff_client.get(reverse(url_name))

    assert (
        response.headers["Cache-Control"]
        == "max-age=0, no-cache, no-store, must-revalidate, private"
    )


@pytest.mark.parametrize("user_kind", ["anonymous", "with_global_id", "no_global_id"])
def test_dashboard_redirects_to_learn(settings, user_kind):
    """Every visitor is permanently redirected to the MIT Learn dashboard."""
    client = Client()
    if user_kind != "anonymous":
        global_id = "test-global-id" if user_kind == "with_global_id" else None
        client.force_login(UserFactory.create(global_id=global_id))

    response = client.get("/dashboard/", follow=False)

    assert response.status_code == 301
    assert response.url == settings.MIT_LEARN_DASHBOARD_URL


def test_dashboard_redirect_preserves_query_params(settings):
    """Query parameters are forwarded to the learn dashboard redirect URL."""
    response = Client().get("/dashboard/?a=1&b=2", follow=False)

    assert response.status_code == 301
    assert response.url == f"{settings.MIT_LEARN_DASHBOARD_URL}?a=1&b=2"


@pytest.mark.parametrize("path", ["/profile/", "/profile/edit/"])
@pytest.mark.parametrize("signed_in", [True, False])
def test_profile_redirects_to_learn(settings, path, signed_in):
    """The profile pages permanently redirect to the MIT Learn profile, uncached."""
    client = Client()
    if signed_in:
        client.force_login(UserFactory.create())

    response = client.get(path, follow=False)

    assert response.status_code == 301
    assert response.url == settings.MIT_LEARN_PROFILE_URL
    assert (
        response.headers["Cache-Control"]
        == "max-age=0, no-cache, no-store, must-revalidate, private"
    )


def test_profile_redirect_preserves_query_params(settings):
    """Query parameters are forwarded to the MIT Learn profile."""
    response = Client().get("/profile/?a=1&b=2", follow=False)

    assert response.status_code == 301
    assert response.url == f"{settings.MIT_LEARN_PROFILE_URL}?a=1&b=2"


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("/catalog/", ""),
        ("/catalog/programs/", ""),
        ("/catalog/courses/economics", "?a=1"),
    ],
)
def test_catalog_redirects_to_learn(settings, path, query):
    """Paths under /catalog/ are permanently redirected to MITx on MIT Learn."""
    response = Client().get(f"{path}{query}", follow=False)

    assert response.status_code == 301
    assert response.url == f"{settings.MIT_LEARN_BASE_URL}/c/unit/mitx{query}"


@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize("path", ["/account-settings/", "/account-settings/email/"])
@pytest.mark.parametrize("query", ["", "?a=1"])
def test_account_settings_redirects_to_learn(settings, signed_in, path, query):
    """Every visitor is permanently redirected to the MIT Learn settings page."""
    client = Client()
    if signed_in:
        client.force_login(UserFactory.create())

    response = client.get(f"{path}{query}", follow=False)

    assert response.status_code == 301
    assert response.url == f"{settings.MIT_LEARN_DASHBOARD_URL}/settings{query}"


@pytest.mark.parametrize(
    ("path", "expect_noindex"),
    [
        ("/records/", True),
        ("/records/programs/some-uuid/", True),
        ("/cart/", False),
    ],
)
def test_noindex_meta_on_learner_records(client, settings, path, expect_noindex):
    """Learner records pages should include a noindex meta tag, even in production."""
    settings.ENVIRONMENT = "production"  # Other envs always have noindex
    response = client.get(path)
    content = response.content.decode()
    if expect_noindex:
        assert '<meta name="robots" content="noindex">' in content
    else:
        assert '<meta name="robots" content="noindex">' not in content


@pytest.mark.parametrize(
    ("url", "shows_banner"),
    [
        ("/cart/", True),
        ("/cart/?ecom-service=true", True),
        ("/orders/history/", False),
    ],
)
def test_site_banner_on_checkout_pages(user_client, url, shows_banner):
    """Of the headerless checkout pages, only the cart shows the site banner."""
    banner = SiteBanner.objects.create(message="<p>Sale</p>")

    content = user_client.get(url).content.decode()

    assert (f'data-banner-id="{banner.id}"' in content) is shows_banner
