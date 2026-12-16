"""
Load the built webpack bundles in headless Chromium and check that they mount.

Nothing else in CI runs them: pytest stubs webpack-stats, and the JS unit tests
compile the source with a different Babel config than the production build.

Usage: smoke_bundles.py <base url>
SMOKE_USERNAME and SMOKE_PASSWORD are a superuser's credentials on that server.
"""

import os
import sys
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright

TIMEOUT_MS = 30_000


@contextmanager
def checked_page(context, base_url):
    """
    Yield a page, and fail if its scripts raised, logged an error, or didn't load.
    """
    problems = []
    page = context.new_page()

    def on_console(message):
        # Chromium logs every failed request here, including the blocked
        # third-party ones. on_response covers the ones that matter.
        if message.type == "error" and "Failed to load resource" not in message.text:
            problems.append(f"console error: {message.text}")

    def on_response(response):
        if urlsplit(response.url).path.startswith("/static/") and not response.ok:
            problems.append(f"{response.status} for {response.url}")

    page.on("pageerror", lambda error: problems.append(f"uncaught: {error.stack}"))
    page.on("console", on_console)
    page.on("response", on_response)
    # Fonts and analytics: a third party's outage shouldn't fail the build.
    page.route(
        lambda url: not url.startswith((base_url, "data:", "blob:")),
        lambda route: route.abort(),
    )
    try:
        yield page
    except (AssertionError, PlaywrightError) as error:
        # An uncaught error is usually why the expected element never appeared.
        raise AssertionError("\n".join([f"{page.url}: {error}", *problems])) from error
    if problems:
        raise AssertionError("\n".join([page.url, *problems]))
    page.close()


def check_public_site(context, base_url):
    """The `root`, `header`, `django` and `style` bundles."""
    with checked_page(context, base_url) as page:
        page.goto(f"{base_url}/catalog/")
        expect(page.get_by_role("heading", name="MITx Online Catalog")).to_be_visible()

    # index.html drops the server-rendered header, so load a page that keeps it.
    with checked_page(context, base_url) as page:
        page.goto(f"{base_url}/smoke-test-no-such-page/")
        expect(page.locator("#header header.site-header")).to_be_visible()


def check_staff_dashboard_login_redirect(context, base_url):
    """An anonymous visitor is sent to sign in."""
    response = context.request.get(f"{base_url}/staff-dashboard/", max_redirects=0)
    location = urlsplit(response.headers.get("location", ""))
    if (
        response.status != 302  # noqa: PLR2004
        or location.path != "/login/"
        or parse_qs(location.query).get("next") != [f"{base_url}/staff-dashboard/"]
    ):
        message = (
            "anonymous /staff-dashboard/ answered "
            f"{response.status} {location.geturl()!r}, not a redirect to /login/"
        )
        raise AssertionError(message)


def check_staff_dashboard(context, base_url):
    """The staff dashboard's `main` bundle, signed in."""
    page = context.new_page()
    page.goto(f"{base_url}/admin/login/")
    page.fill("#id_username", os.environ["SMOKE_USERNAME"])
    page.fill("#id_password", os.environ["SMOKE_PASSWORD"])
    page.click("input[type=submit]")
    expect(page.locator("#logout-form")).to_be_attached()
    page.close()

    with checked_page(context, base_url) as page:
        page.goto(f"{base_url}/staff-dashboard/")
        expect(
            page.get_by_role("heading", name="MITx Online Staff Dashboard")
        ).to_be_visible()
        # Through the router and the data provider, not only the first render.
        page.get_by_role("menuitem", name="Discounts").click()
        expect(page).to_have_url(f"{base_url}/staff-dashboard/discounts")
        expect(page.get_by_role("table")).to_be_visible()


def main():
    """Run every check, so one broken app doesn't hide the other."""
    base_url = sys.argv[1].rstrip("/")
    expect.set_options(timeout=TIMEOUT_MS)
    failed = False
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for check in (
            check_public_site,
            check_staff_dashboard_login_redirect,
            check_staff_dashboard,
        ):
            context = browser.new_context()
            try:
                check(context, base_url)
            except (AssertionError, PlaywrightError) as error:
                failed = True
                print(f"FAILED {check.__name__}\n{error}\n")  # noqa: T201
            else:
                print(f"ok {check.__name__}")  # noqa: T201
            context.close()
        browser.close()
    return failed


if __name__ == "__main__":
    sys.exit(main())
