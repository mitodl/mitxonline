# pylint: disable=too-many-lines
"""
Django settings for main.
"""

import logging
import os
import platform
import sys
from datetime import timedelta
from urllib.parse import urljoin

import cssutils
import dj_database_url
from celery.schedules import crontab
from django.conf import global_settings
from django.core.exceptions import ImproperlyConfigured
from mitol.apigateway.settings import *  # noqa: F403  # noqa: F403
from mitol.common.envs import (
    get_bool,
    get_delimited_list,
    get_features,
    get_int,
    get_list_literal,
    get_string,
    import_settings_modules,
)
from mitol.common.settings.celery import *  # noqa: F403
from mitol.google_sheets.settings.google_sheets import *  # noqa: F403
from mitol.google_sheets_deferrals.settings.google_sheets_deferrals import *  # noqa: F403
from mitol.google_sheets_refunds.settings.google_sheets_refunds import *  # noqa: F403
from mitol.payment_gateway.constants import MITOL_PAYMENT_GATEWAY_CYBERSOURCE
from mitol.scim.settings.scim import *  # noqa: F403
from redbeat import RedBeatScheduler

from main.celery_utils import OffsettingSchedule
from main.constants import ENV_TO_LEARN_HOSTNAME_MAP
from main.env import get_float
from main.sentry import init_sentry
from openapi.settings_spectacular import open_spectacular_settings

VERSION = "2026.12.3.1"

log = logging.getLogger()

# set log level on cssutils - should be fairly high or it will log messages for Outlook-specific styling
cssutils.log.setLevel(logging.CRITICAL)


ENVIRONMENT = get_string(
    name="MITX_ONLINE_ENVIRONMENT",
    default="dev",
    description="The execution environment that the app is in (e.g. dev, staging, prod)",
    required=True,
)
# this is only available to heroku review apps
HEROKU_APP_NAME = get_string(
    name="HEROKU_APP_NAME", default=None, description="The name of the review app"
)

# initialize Sentry before doing anything else so we capture any config errors
SENTRY_DSN = get_string(
    name="SENTRY_DSN", default="", description="The connection settings for Sentry"
)
SENTRY_LOG_LEVEL = get_string(
    name="SENTRY_LOG_LEVEL", default="ERROR", description="The log level for Sentry"
)
SENTRY_TRACES_SAMPLE_RATE = get_float("SENTRY_TRACES_SAMPLE_RATE", 0)
SENTRY_PROFILES_SAMPLE_RATE = get_float("SENTRY_PROFILES_SAMPLE_RATE", 0)
SENTRY_USER_HASH_KEY = get_string(
    name="SENTRY_USER_HASH_KEY",
    default="",
    description=(
        "HMAC key for the hashed user id sent to Sentry in place of the user. "
        "Rotating it makes every user look new to Sentry. Empty sends no user."
    ),
)
init_sentry(
    dsn=SENTRY_DSN,
    environment=ENVIRONMENT,
    version=VERSION,
    # Off: on, the SDK sends the user's email, username and IP, and every
    # cookie but Django's session and CSRF cookies. SENTRY_USER_HASH_KEY
    # restores user counts without the identity.
    collect_user_info=False,
    user_hash_key=SENTRY_USER_HASH_KEY,
    log_level=SENTRY_LOG_LEVEL,
    heroku_app_name=HEROKU_APP_NAME,
    traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
    profiles_sample_rate=SENTRY_PROFILES_SAMPLE_RATE,
)

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # noqa: PTH100, PTH120

SITE_BASE_URL = get_string(
    name="MITX_ONLINE_BASE_URL",
    default=None,
    description="Base url for the application in the format PROTOCOL://HOSTNAME[:PORT]",
    required=True,
)
MITXONLINE_DOCKER_BASE_URL = get_string(
    name="MITXONLINE_DOCKER_BASE_URL",
    default=None,
    description="Base url for the application when accessed from inside docker containers in the format PROTOCOL://HOSTNAME[:PORT]",
)

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = get_string(
    name="SECRET_KEY", default=None, description="Django secret key.", required=True
)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = get_bool(
    name="DEBUG",
    default=False,
    dev_only=True,
    description="Set to True to enable DEBUG mode. Don't turn on in production.",
)

ALLOWED_HOSTS = ["*"]
ALLOWED_REDIRECT_HOSTS = get_list_literal(
    name="ALLOWED_REDIRECT_HOSTS",
    default=[],
    description="List of hosts allowed to redirect to after login",
)

CSRF_COOKIE_DOMAIN = get_string(
    name="CSRF_COOKIE_DOMAIN",
    default=None,
    description="Domain to set the CSRF cookie to.",
)

# NOTE: this is hardcoded in many places so we do not allow it to be dynamic
CSRF_COOKIE_NAME = "csrf_mitxonline"

CSRF_TRUSTED_ORIGINS = get_delimited_list(
    name="CSRF_TRUSTED_ORIGINS",
    default=[],
    description="Comma separated string of trusted domains that should be CSRF exempt",
)

CORS_ALLOWED_ORIGINS = get_delimited_list(
    name="CORS_ALLOWED_ORIGINS",
    default=[],
    description="Comma separated string of trusted domains that should be allowed for CORS",
)

CORS_ALLOW_CREDENTIALS = get_bool(
    name="CORS_ALLOW_CREDENTIALS",
    default=True,
    description="Allow cookies to be sent in cross-site HTTP requests",
)
CORS_ALLOW_HEADERS = (
    # defaults
    "accept",
    "authorization",
    "content-type",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    # sentry tracing
    "baggage",
    "sentry-trace",
)

SESSION_COOKIE_DOMAIN = get_string(
    name="SESSION_COOKIE_DOMAIN",
    default=None,
    description="Domain to set the session cookie to.",
)
SESSION_COOKIE_NAME = get_string(
    name="SESSION_COOKIE_NAME",
    default="mitxonline_sessionid",
    description="Name of the session cookie.",
)

SECURE_SSL_REDIRECT = get_bool(
    name="MITX_ONLINE_SECURE_SSL_REDIRECT",
    default=True,
    description="Application-level SSL redirect setting.",
)

SECURE_REDIRECT_EXEMPT = get_delimited_list(
    name="MITX_ONLINE_SECURE_REDIRECT_EXEMPT",
    default=[
        r"cms/pages/.*",
        r"^health/startup/$",
        r"^health/liveness/$",
        r"^health/readiness/$",
        r"^health/full/$",
    ],
    description="Application-level SSL redirect  exemption setting.",
)

SECURE_SSL_HOST = get_string(
    name="MITX_ONLINE_SECURE_SSL_HOST",
    default=None,
    description="Hostame to redirect non-secure requests to. "
    "Overrides value from HOST header.",
)

WEBPACK_LOADER = {
    "DEFAULT": {
        "CACHE": not DEBUG,
        "STATS_FILE": os.path.join(BASE_DIR, "webpack-stats/default.json"),  # noqa: PTH118
        "POLL_INTERVAL": 0.1,
        "TIMEOUT": None,
        "IGNORE": [r".+\.hot-update\.+", r".+\.js\.map"],
    },
    "STAFF_DASHBOARD": {
        "CACHE": not DEBUG,
        "STATS_FILE": os.path.join(BASE_DIR, "webpack-stats/staff-dashboard.json"),  # noqa: PTH118
        "POLL_INTERVAL": 0.1,
        "TIMEOUT": None,
        "IGNORE": [r".+\.hot-update\.+", r".+\.js\.map"],
    },
}

SITE_ID = get_string(
    name="MITX_ONLINE_SITE_ID",
    default=1,
    description="The default site id for django sites framework",
)

# configure a custom user model
AUTH_USER_MODEL = "users.User"

# Application definition
INSTALLED_APPS = (
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django.contrib.sites",
    "django_user_agents",
    "django_removals",
    "oauth2_provider",
    "rest_framework",
    "anymail",
    "django_filters",
    "corsheaders",
    "webpack_loader",
    "django_scim",
    # WAGTAIL
    "wagtail.api.v2",
    "wagtail.contrib.forms",
    "wagtail.contrib.redirects",
    "wagtail.embeds",
    "wagtail.sites",
    "wagtail.snippets",
    "wagtail.documents",
    "wagtail.images",
    "wagtail.search",
    "wagtail.admin",
    "wagtailmetadata",
    "wagtail",
    "modelcluster",
    "taggit",
    "django_object_actions",
    # django-robots
    "robots",
    # django-reversion
    "reversion",
    # django-treebeard
    "treebeard",
    "health_check",
    # Put our apps after this point
    "main",
    "variants",
    "authentication",
    "courses",
    "hubspot_sync",
    "mail.apps.MailApp",
    "users",
    "cms.apps.CustomWagtailUsersAppConfig",
    "cms",
    "sheets",
    "compliance",
    "openedx",
    "location",
    # must be after "users" to pick up custom user model
    "ecommerce",
    "flexiblepricing",
    "micromasters_import",
    # ol-django apps, must be after this project's apps for template precedence
    "mitol.common.apps.CommonApp",
    "mitol.observability.apps.ObservabilityConfig",
    "mitol.google_sheets.apps.GoogleSheetsApp",
    "mitol.google_sheets_refunds.apps.GoogleSheetsRefundsApp",
    "mitol.google_sheets_deferrals.apps.GoogleSheetsDeferralsApp",
    # "mitol.digitalcredentials.apps.DigitalCredentialsApp",
    "mitol.hubspot_api",
    "mitol.mail.apps.MailApp",
    "mitol.payment_gateway.apps.PaymentGatewayApp",
    "mitol.olposthog.apps.OlPosthog",
    "mitol.scim.apps.ScimApp",
    # "mitol.oauth_toolkit_extensions.apps.OAuthToolkitExtensionsApp",
    "mitol.geoip.apps.GeoIPApp",
    "viewflow",
    "openapi",
    "drf_spectacular",
    "mitol.apigateway.apps.ApigatewayApp",
    "b2b",
    "rest_framework_api_key",
)
# Only include the seed data app if this isn't running in prod
# if ENVIRONMENT not in ("production", "prod"):
#     INSTALLED_APPS += ("localdev.seed",)  # noqa: ERA001

MIDDLEWARE = (
    # Outermost, so an error raised in any later middleware can still be
    # attributed to the user once AuthenticationMiddleware has set one.
    "main.sentry.SentryUserHashMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "mitol.apigateway.middleware.ApisixUserMiddleware",
    "main.middleware.AnonymousBasketHandoffMiddleware",
    # After ApisixUserMiddleware, so request.user is the gateway's view of who
    # is calling rather than a stale Django session (hq#12763).
    "main.middleware.BasketOwnerHandoffMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "main.middleware.HostBasedCSRFMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.contrib.sites.middleware.CurrentSiteMiddleware",
    "django_user_agents.middleware.UserAgentMiddleware",
    "main.middleware.CachelessAPIMiddleware",
    "wagtail.contrib.redirects.middleware.RedirectMiddleware",
    "oauth2_provider.middleware.OAuth2TokenMiddleware",
    "django_scim.middleware.SCIMAuthCheckMiddleware",
)
ZEAL_ENABLE = get_bool(
    name="ZEAL_ENABLE", default=False, description="Whether to enable zeal or not"
)

# enable the zeal nplusone profiler only in debug mode or under pytest
if ZEAL_ENABLE or ENVIRONMENT == "pytest":
    INSTALLED_APPS += ("zeal",)
    # this should be the first middleware so we catch any issues in our own middleware
    MIDDLEWARE += ("zeal.middleware.zeal_middleware",)

ZEAL_RAISE = False
ZEAL_ALLOWLIST = []

# django-object-actions 5.1 warns that its default changes to POST; pin today's behaviour
DJANGO_OBJECT_ACTIONS_DEFAULT_HTTP_METHOD = "GET"

# use a fast, insecure password hasher under pytest - tests don't need real hashing strength
if ENVIRONMENT == "pytest":
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

ANONYMOUS_BASKET_CULL_AGE = get_int(
    name="ANONYMOUS_BASKET_CULL_AGE",
    default=global_settings.SESSION_COOKIE_AGE,
    description="Seconds of inactivity after which an anonymous (unclaimed) basket is deleted",
)

PENDING_ORDER_CULL_AGE_DAYS = get_int(
    name="PENDING_ORDER_CULL_AGE_DAYS",
    default=60,
    description="Age in days after which an unresolved PendingOrder is deleted",
)

B2B_USER_LATEST_SESSION_CACHE_TIMEOUT = get_int(
    name="B2B_USER_LATEST_SESSION_CACHE_TIMEOUT",
    default=60 * 60 * 24 * 30,
    description="Seconds to keep the auth time of a user's most recent APISIX session, used to skip org reconciliation for older sessions",
)

MITXONLINE_NEW_USER_LOGIN_URL = get_string(
    name="MITXONLINE_NEW_USER_LOGIN_URL",
    default="http://mitxonline.odl.local:8013/create-profile",
    description="URL to redirect new users to after login",
)
LOGIN_REDIRECT_URL = "/"
LOGIN_URL = "gateway-login"
LOGOUT_REDIRECT_URL = get_string(
    name="LOGOUT_REDIRECT_URL",
    default="/",
    description="Url to redirect to after logout, typically Open edX's own logout url",
)

ROOT_URLCONF = "main.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, "templates")],  # noqa: PTH118
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "main.context_processors.api_keys",
                "main.context_processors.configuration_context",
            ]
        },
    }
]

WSGI_APPLICATION = "main.wsgi.application"


# Database
# https://docs.djangoproject.com/en/2.0/ref/settings/#databases
DEFAULT_DATABASE_CONFIG = dj_database_url.parse(
    get_string(
        name="DATABASE_URL",
        default="sqlite:///{0}".format(os.path.join(BASE_DIR, "db.sqlite3")),  # noqa: PTH118, UP030
        description="The connection url to the Postgres database",
        required=True,
    )
)
DEFAULT_DATABASE_CONFIG["CONN_MAX_AGE"] = get_int(
    name="MITX_ONLINE_DB_CONN_MAX_AGE",
    default=0,
    description="Maximum age of connection to Postgres in seconds",
)

if get_bool(
    name="MITX_ONLINE_DB_DISABLE_SSL",
    default=False,
    description="Disables SSL to postgres if set to True",
):
    DEFAULT_DATABASE_CONFIG["OPTIONS"] = {}
else:
    DEFAULT_DATABASE_CONFIG["OPTIONS"] = {"sslmode": "require"}

DATABASES = {"default": DEFAULT_DATABASE_CONFIG}

# Internationalization
# https://docs.djangoproject.com/en/2.0/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True


USE_TZ = True

# django-robots
ROBOTS_USE_HOST = False
ROBOTS_CACHE_TIMEOUT = get_int(
    name="ROBOTS_CACHE_TIMEOUT",
    default=60 * 60 * 24,
    description="How long the robots.txt file should be cached",
)

AUTHENTICATION_BACKENDS = (
    "authentication.backends.apisix_remote_user_org.ApisixRemoteUserOrgBackend",
    "oauth2_provider.backends.OAuth2Backend",
    "django.contrib.auth.backends.ModelBackend",
)

AUTH_CHANGE_EMAIL_TTL_IN_MINUTES = get_int(
    name="AUTH_CHANGE_EMAIL_TTL_IN_MINUTES",
    default=60 * 24,
    description="Expiry time for a change email request, default is 1440 minutes(1 day)",
)

# Disable the OIDC button on the signin screen.
# Doesn't actually disable OIDC login - you can still go to /login/ol-oidc/
# (assuming OIDC is set up).
EXPOSE_OIDC_LOGIN = get_bool(
    name="EXPOSE_OIDC_LOGIN",
    default=False,
    description="Expose the OIDC login functionality.",
)

# These are used for logout.
KEYCLOAK_BASE_URL = get_string(
    name="KEYCLOAK_BASE_URL",
    default="http://mit-keycloak-base-url.edu",
    description="Base URL for the Keycloak instance.",
)

KEYCLOAK_REALM_NAME = get_string(
    name="KEYCLOAK_REALM_NAME",
    default="olapps",
    description="Name of the realm the app uses in Keycloak.",
)

KEYCLOAK_CLIENT_ID = get_string(
    name="KEYCLOAK_CLIENT_ID",
    default=None,
    description="The client name for mitxonline.",
)

KEYCLOAK_CLIENT_SECRET = get_string(
    name="KEYCLOAK_CLIENT_SECRET",
    default=None,
    description="The client secret for mitxonline.",
)

KEYCLOAK_DISCOVERY_URL = get_string(
    name="KEYCLOAK_DISCOVERY_URL",
    default=None,
    description="The OpenID discovery URL for the Keycloak realm.",
)

KEYCLOAK_ADMIN_CLIENT_ID = get_string(
    name="KEYCLOAK_ADMIN_CLIENT_ID",
    default=None,
    description="The client name for the admin client.",
)

KEYCLOAK_ADMIN_CLIENT_SECRET = get_string(
    name="KEYCLOAK_ADMIN_CLIENT_SECRET",
    default=None,
    description="The client secret for the admin client.",
)

KEYCLOAK_MEMBERSHIP_CLIENT_ID = get_string(
    name="KEYCLOAK_MEMBERSHIP_CLIENT_ID",
    default=None,
    description=(
        "The client ID of the service account that adds users to Keycloak "
        "organizations during enrollment."
    ),
)

KEYCLOAK_MEMBERSHIP_CLIENT_SECRET = get_string(
    name="KEYCLOAK_MEMBERSHIP_CLIENT_SECRET",
    default=None,
    description="The client secret for KEYCLOAK_MEMBERSHIP_CLIENT_ID.",
)

KEYCLOAK_ADMIN_CLIENT_SCOPES = get_string(
    name="KEYCLOAK_ADMIN_CLIENT_SCOPES",
    default=None,
    description="The OpenID scopes to use for the admin client.",
)

KEYCLOAK_ADMIN_CLIENT_NO_VERIFY_SSL = get_bool(
    name="KEYCLOAK_ADMIN_CLIENT_NO_VERIFY_SSL",
    default=False,
    description="If true, do not verify SSL certificates for the admin client.",
)

# Social Auth Configuration end

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/1.8/howto/static-files/

# Serve static files with dj-static
STATIC_URL = "/static/"

STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

STATIC_ROOT = "staticfiles"
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, "static"),  # noqa: PTH118
]
for name, path in [
    ("mitx-online", os.path.join(BASE_DIR, "frontend/public/build")),  # noqa: PTH118
    (
        "staff-dashboard",
        os.path.join(BASE_DIR, "frontend/staff-dashboard/build"),  # noqa: PTH118
    ),
]:
    if os.path.exists(path):  # noqa: PTH110
        STATICFILES_DIRS.append((name, path))
    elif not ("pytest" in sys.modules or "test" in sys.argv):
        # Only log warning if we're not running tests
        log.warning(f"Static file directory was missing: {path}")  # noqa: G004

# Important to define this so DEBUG works properly
INTERNAL_IPS = (
    get_string(
        name="HOST_IP", default="127.0.0.1", description="This server's host IP"
    ),
)

# Configure e-mail settings
MITOL_MAIL_CONNECTION_BACKEND = get_string(
    name="MITOL_MAIL_CONNECTION_BACKEND",
    default="anymail.backends.mailgun.EmailBackend",
    description="The default email backend to use for outgoing email. This is used for anything that uses mitol.mail and should only be overridden for testing",
)
EMAIL_BACKEND = get_string(
    name="MITX_ONLINE_EMAIL_BACKEND",
    default="django.core.mail.backends.smtp.EmailBackend",
    description="The default email backend to use for outgoing email. This is used in some places by django itself. See `NOTIFICATION_EMAIL_BACKEND` for the backend used for most application emails.",
)
EMAIL_HOST = get_string(
    name="MITX_ONLINE_EMAIL_HOST",
    default="localhost",
    description="Outgoing e-mail hostname",
)
EMAIL_PORT = get_int(
    name="MITX_ONLINE_EMAIL_PORT", default=25, description="Outgoing e-mail port"
)
EMAIL_HOST_USER = get_string(
    name="MITX_ONLINE_EMAIL_USER",
    default="",
    description="Outgoing e-mail auth username",
)
EMAIL_HOST_PASSWORD = get_string(
    name="MITX_ONLINE_EMAIL_PASSWORD",
    default="",
    description="Outgoing e-mail auth password",
)
EMAIL_USE_TLS = get_bool(
    name="MITX_ONLINE_EMAIL_TLS",
    default=False,
    description="Outgoing e-mail TLS setting",
)

DEFAULT_FROM_EMAIL = get_string(
    name="MITX_ONLINE_FROM_EMAIL",
    default="webmaster@localhost",
    description="E-mail to use for the from field",
)

MITX_ONLINE_REPLY_TO_ADDRESS = get_string(
    name="MITX_ONLINE_REPLY_TO_ADDRESS",
    default=DEFAULT_FROM_EMAIL,
    description="E-mail to use for reply-to address of emails",
)

MAILGUN_FROM_EMAIL = DEFAULT_FROM_EMAIL
MAILGUN_SENDER_DOMAIN = get_string(
    name="MAILGUN_SENDER_DOMAIN",
    default=None,
    description="The domain to send mailgun email through",
    required=True,
)
MAILGUN_KEY = get_string(
    name="MAILGUN_KEY",
    default=None,
    description="The token for authenticating against the Mailgun API",
    required=True,
)
MAILGUN_BATCH_CHUNK_SIZE = get_int(
    name="MAILGUN_BATCH_CHUNK_SIZE",
    default=1000,
    description="Maximum number of emails to send in a batch",
)
MAILGUN_RECIPIENT_OVERRIDE = get_string(
    name="MAILGUN_RECIPIENT_OVERRIDE",
    default=None,
    dev_only=True,
    description="Override the recipient for outgoing email, development only",
)

EMAIL_SUPPORT = get_string(
    name="MITX_ONLINE_SUPPORT_EMAIL",
    default=MAILGUN_RECIPIENT_OVERRIDE or "support@localhost",
    description="Email address listed for customer support in the frontend. Not used for sending email.",
)

REFUND_REQUEST_EMAIL = get_string(
    name="MITX_ONLINE_REFUND_REQUEST_EMAIL",
    default=EMAIL_SUPPORT,
    description="Email address that receives refund request notifications from learners.",
)

NOTIFICATION_EMAIL_BACKEND = get_string(
    name="MITX_ONLINE_NOTIFICATION_EMAIL_BACKEND",
    default="anymail.backends.mailgun.EmailBackend",
    description="The email backend to use for application emails",
)

ANYMAIL = {
    "MAILGUN_API_KEY": MAILGUN_KEY,
    "MAILGUN_SENDER_DOMAIN": MAILGUN_SENDER_DOMAIN,
}

# e-mail configurable admins
ADMIN_EMAIL = get_string(
    name="MITX_ONLINE_ADMIN_EMAIL",
    default="",
    description="E-mail to send 500 reports to.",
    required=True,
)
if ADMIN_EMAIL != "":  # noqa: SIM108
    ADMINS = (("Admins", ADMIN_EMAIL),)
else:
    ADMINS = ()

MIT_LEARN_FROM_EMAIL = get_string(
    name="MIT_LEARN_FROM_EMAIL",
    default="MIT Learn <mitlearn-support@mit.edu>",
    description="From email address for outgoing application emails",
)

MIT_LEARN_BASE_URL = get_string(
    name="MIT_LEARN_BASE_URL",
    default=f"https://{ENV_TO_LEARN_HOSTNAME_MAP.get(ENVIRONMENT, 'learn.mit.edu')}",
    description="Base URL of the MIT Learn instance for this environment",
)

# MIT Learn's API is on a separate host, so MIT_LEARN_BASE_URL cannot be reused.
# Defaults to empty: this setting is called rather than used to build links, and
# an unconfigured deployment should make no outbound request at all.
MIT_LEARN_API_BASE_URL = get_string(
    name="MIT_LEARN_API_BASE_URL",
    default="",
    description="Base URL of the MIT Learn API",
)

MIT_LEARN_DASHBOARD_URL = get_string(
    name="MIT_LEARN_DASHBOARD_URL",
    default=f"{MIT_LEARN_BASE_URL}/dashboard",
    description="MIT Learn dashboard URL, used for email links and /dashboard/ redirects",
)

MIT_LEARN_TERMS_URL = get_string(
    name="MIT_LEARN_TERMS_URL",
    default=f"{MIT_LEARN_BASE_URL}/terms",
    description="Terms of service URL",
)

MIT_LEARN_PRIVACY_URL = get_string(
    name="MIT_LEARN_PRIVACY_URL",
    default=f"{MIT_LEARN_BASE_URL}/privacy",
    description="Privacy policy URL",
)

MIT_LEARN_HONOR_CODE_URL = get_string(
    name="MIT_LEARN_HONOR_CODE_URL",
    default=f"{MIT_LEARN_BASE_URL}/honor_code",
    description="Honor code URL",
)

MAILGUN_WEBHOOK_SIGNING_SECRET = get_string(
    name="MAILGUN_WEBHOOK_SIGNING_SECRET",
    default="",
    description="The secret to use for validating Mailgun webhook signatures",
)

MAILGUN_WEBHOOK_VALIDATE_SIGNATURE = get_bool(
    name="MAILGUN_WEBHOOK_VALIDATE_SIGNATURE",
    default=True,
    description="Whether to validate Mailgun signature webhooks for enrollment invite emails. Most useful to disable for local development w/ synthetic payloads",
)

# Logging configuration
LOG_LEVEL = get_string(
    name="MITX_ONLINE_LOG_LEVEL", default="INFO", description="The log level default"
)
DJANGO_LOG_LEVEL = get_string(
    name="DJANGO_LOG_LEVEL", default="INFO", description="The log level for django"
)

# mitol-django-observability reads LOG_LEVEL directly from os.environ; bridge the
# legacy MITX_ONLINE_LOG_LEVEL env var so operators don't silently lose log control.
os.environ.setdefault("LOG_LEVEL", LOG_LEVEL)

HOSTNAME = platform.node().split(".")[0]

# LOGGING is provided by mitol-django-observability (structlog-based, JSON in prod)
from mitol.observability.settings.logging import LOGGING  # noqa: E402

# Restore the AdminEmailHandler so Django still emails ADMINS on unhandled 500
# errors in production (i.e. when DEBUG=False). Sentry captures errors too, but
# this provides an independent email-based safety net.
LOGGING.setdefault("filters", {})
LOGGING["filters"]["require_debug_false"] = {"()": "django.utils.log.RequireDebugFalse"}
LOGGING["handlers"]["mail_admins"] = {
    "level": "ERROR",
    "filters": ["require_debug_false"],
    "class": "django.utils.log.AdminEmailHandler",
}
LOGGING["loggers"]["django.request"]["handlers"].append("mail_admins")

# django.template logs every failed template variable lookup at DEBUG with a full
# traceback. Wagtail and Django admin templates rely on missing variables
# rendering as empty, so letting this logger inherit DJANGO_LOG_LEVEL=DEBUG
# floods the console. With DEBUG=True, structlog's rich traceback formatter also
# renders every frame's locals, which slows each request to a crawl. Keep it
# quiet by default; set DJANGO_TEMPLATE_LOG_LEVEL=DEBUG to see these lookups.
# Applied in main.apps.RootConfig.ready(), because mitol-django-observability
# re-runs dictConfig in its own ready() and resets any django.* child logger
# configured here.
DJANGO_TEMPLATE_LOG_LEVEL = get_string(
    name="DJANGO_TEMPLATE_LOG_LEVEL",
    default="INFO",
    description=(
        "The log level for django.template. DEBUG logs a traceback for every "
        "missing template variable."
    ),
).upper()

# server-status
STATUS_TOKEN = get_string(
    name="STATUS_TOKEN", default="", description="Token to access the status API."
)

GTM_TRACKING_ID = get_string(
    name="GTM_TRACKING_ID", default="", description="Google Tag Manager container ID"
)
GA_TRACKING_ID = get_string(
    name="GA_TRACKING_ID", default="", description="Google analytics tracking ID"
)
REACT_GA_DEBUG = get_bool(
    name="REACT_GA_DEBUG",
    default=False,
    dev_only=True,
    description="Enable debug for react-ga, development only",
)

RECAPTCHA_SITE_KEY = get_string(
    name="RECAPTCHA_SITE_KEY", default="", description="The ReCaptcha site key"
)
RECAPTCHA_SECRET_KEY = get_string(
    name="RECAPTCHA_SECRET_KEY", default="", description="The ReCaptcha secret key"
)

USE_X_FORWARDED_HOST = get_bool(
    name="USE_X_FORWARDED_HOST",
    default=False,
    description="Set HOST header to original domain accessed by user",
)
SITE_NAME = get_string(
    name="SITE_NAME",
    default="MIT Learn",
    description="Name of the site. e.g MIT Learn",
)
WAGTAIL_SITE_NAME = SITE_NAME

WAGTAILSEARCH_BACKENDS = {
    "default": {
        "BACKEND": "wagtail.search.backends.database",
        "ATOMIC_REBUILD": True,
    },
}

WAGTAILADMIN_BASE_URL = SITE_BASE_URL

MEDIA_ROOT = get_string(
    name="MEDIA_ROOT",
    default="/var/media/",
    description="The root directory for locally stored media. Typically not used.",
)
MEDIA_URL = "/media/"
MITX_ONLINE_USE_S3 = get_bool(
    name="MITX_ONLINE_USE_S3",
    default=False,
    description="Use S3 for storage backend (required on Heroku)",
)

AWS_ACCESS_KEY_ID = get_string(
    name="AWS_ACCESS_KEY_ID", default=None, description="AWS Access Key for S3 storage."
)
AWS_SECRET_ACCESS_KEY = get_string(
    name="AWS_SECRET_ACCESS_KEY",
    default=None,
    description="AWS Secret Key for S3 storage.",
)
AWS_STORAGE_BUCKET_NAME = get_string(
    name="AWS_STORAGE_BUCKET_NAME", default=None, description="S3 Bucket name."
)
AWS_S3_CUSTOM_DOMAIN = get_string(
    name="AWS_S3_CUSTOM_DOMAIN",
    default=None,
    description=(
        "Host (and optional path) that media URLs are built on instead of the bucket's "
        "S3 hostname, e.g. mitxonline.mit.edu/media to serve them through the CDN."
    ),
)
AWS_QUERYSTRING_AUTH = get_bool(
    name="AWS_QUERYSTRING_AUTH",
    default=False,
    description="Enables querystring auth for S3 urls",
)
AWS_S3_FILE_OVERWRITE = get_bool(
    name="AWS_S3_FILE_OVERWRITE",
    # Django Storages defaults this setting to True, but our desired default is False to avoid name collisions in
    # files uploaded in the CMS.
    default=False,
    description=(
        "Django Storages setting. By default files with the same name will overwrite each other. "
        "Set this to False to have extra characters appended."
    ),
)
# Provide nice validation of the configuration
if MITX_ONLINE_USE_S3 and (
    not AWS_ACCESS_KEY_ID or not AWS_SECRET_ACCESS_KEY or not AWS_STORAGE_BUCKET_NAME
):
    raise ImproperlyConfigured(
        "You have enabled S3 support, but are missing one of "  # noqa: EM101
        "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, or "
        "AWS_STORAGE_BUCKET_NAME"
    )
if MITX_ONLINE_USE_S3:
    # Override default storage backend to use S3 (Django 5.0+)
    STORAGES = global_settings.STORAGES.copy()
    STORAGES["default"]["BACKEND"] = "storages.backends.s3boto3.S3Boto3Storage"

FEATURES_DEFAULT = get_bool(
    name="FEATURES_DEFAULT",
    default=False,
    dev_only=True,
    description="The default value for all feature flags",
)

# Multiple cart items feature flag
ENABLE_MULTIPLE_CART_ITEMS = get_bool(
    name="ENABLE_MULTIPLE_CART_ITEMS",
    default=False,
    description="Enable users to add multiple items to their cart/basket",
)

FEATURES = get_features()

# Redis
REDISCLOUD_URL = get_string(
    name="REDISCLOUD_URL", default=None, description="RedisCloud connection url"
)
if REDISCLOUD_URL is not None:
    _redis_url = REDISCLOUD_URL
else:
    _redis_url = get_string(
        name="REDIS_URL", default=None, description="Redis URL for non-production use"
    )
# Use the more consistently looked-for name to support healthchecks package
REDIS_URL = _redis_url

# Celery
USE_CELERY = True
CELERY_BROKER_URL = get_string(
    name="CELERY_BROKER_URL",
    default=_redis_url,
    description="Where celery should get tasks, default is Redis URL",
)
CELERY_RESULT_BACKEND = get_string(
    name="CELERY_RESULT_BACKEND",
    default=_redis_url,
    description="Where celery should put task results, default is Redis URL",
)
CELERY_BEAT_SCHEDULER = RedBeatScheduler
CELERY_REDBEAT_REDIS_URL = _redis_url
CELERY_TASK_ALWAYS_EAGER = get_bool(
    name="CELERY_TASK_ALWAYS_EAGER",
    default=False,
    dev_only=True,
    description="Enables eager execution of celery tasks, development only",
)
CELERY_TASK_EAGER_PROPAGATES = get_bool(
    name="CELERY_TASK_EAGER_PROPAGATES",
    default=True,
    description="Early executed tasks propagate exceptions",
)
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = "UTC"
CELERY_CREATE_MISSING_QUEUES = True
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_SEND_SENT_EVENT = True
CRON_COURSERUN_SYNC_HOURS = get_string(
    name="CRON_COURSERUN_SYNC_HOURS",
    default=0,
    description="'hours' value for scheduled task to sync course run data (by default, it will run at midnight",
)
CRON_COURSERUN_SYNC_DAYS = get_string(
    name="CRON_COURSERUN_SYNC_DAYS",
    default="*",
    description="day_of_week' value for scheduled task to sync course run data (by default, it will run each day of the week).",
)
CRON_PROCESS_REFUND_REQUESTS_MINUTES = get_string(
    name="CRON_PROCESS_REFUND_REQUESTS_MINUTES",
    default="*",
    description="minute value for scheduled task to process refund requests",
)
CRON_COURSE_CERTIFICATES_HOURS = get_string(
    name="CRON_COURSE_CERTIFICATES_HOURS",
    default="*",
    description="'hours' value for the 'generate-course-certificate' scheduled task (defaults to midnight)",
)
CRON_COURSE_CERTIFICATES_DAYS = get_string(
    name="CRON_COURSE_CERTIFICATES_DAYS",
    default="*",
    description="'day_of_week' value for 'generate-course-certificate' scheduled task (default will run once a day).",
)
CRON_UPGRADE_PROGRAM_ENROLLMENTS_HOURS = get_string(
    name="CRON_UPGRADE_PROGRAM_ENROLLMENTS_HOURS",
    default="1",
    description="'hours' value for the 'upgrade-eligible-program-enrollments' scheduled task (default runs at 1 AM).",
)
CRON_UPGRADE_PROGRAM_ENROLLMENTS_DAYS = get_string(
    name="CRON_UPGRADE_PROGRAM_ENROLLMENTS_DAYS",
    default="*",
    description="'day_of_week' value for 'upgrade-eligible-program-enrollments' scheduled task (default runs daily).",
)
CRON_MISSING_PROGRAM_CERTIFICATES_HOURS = get_string(
    name="CRON_MISSING_PROGRAM_CERTIFICATES_HOURS",
    default="2",
    description="'hours' value for the 'generate-missing-program-certificates' scheduled task (default runs at 2 AM).",
)
CRON_MISSING_PROGRAM_CERTIFICATES_DAYS = get_string(
    name="CRON_MISSING_PROGRAM_CERTIFICATES_DAYS",
    default="*",
    description="'day_of_week' value for 'generate-missing-program-certificates' scheduled task (default runs daily).",
)
CRON_ORPHAN_CHECK_HOURS = get_string(
    name="CRON_ORPHAN_CHECK_HOURS",
    default="3",
    description="'hours' value for 'check-for-program-orphans' scheduled task (default will run at 3 AM).",
)
CRON_ORPHAN_CHECK_DAYS = get_string(
    name="CRON_ORPHAN_CHECK_DAYS",
    default="*",
    description="'day_of_week' value for 'check-for-program-orphans' scheduled task (default will run once a day).",
)
CRON_DISCOUNT_CHECK_HOURS = get_string(
    name="CRON_DISCOUNT_CHECK_HOURS",
    default="3",
    description="'hours' value for 'check-discount-redemptions' scheduled task (default will run at 3 AM).",
)
CRON_DISCOUNT_CHECK_DAYS = get_string(
    name="CRON_DISCOUNT_CHECK_DAYS",
    default="2",
    description="'day_of_week' value for 'check-discount-redemptions' scheduled task (default will run on Tuesday).",
)

CERTIFICATE_CREATION_WINDOW_IN_DAYS = get_int(
    name="CERTIFICATE_CREATION_WINDOW_IN_DAYS",
    default=31,
    description="The number of days a course run is eligible for certificate creation after it ends.",
)

RETRY_FAILED_EDX_ENROLLMENT_FREQUENCY = get_int(
    name="RETRY_FAILED_EDX_ENROLLMENT_FREQUENCY",
    default=60 * 30,
    description="How many seconds between retrying failed edX enrollments",
)
REPAIR_OPENEDX_USERS_FREQUENCY = get_int(
    name="REPAIR_OPENEDX_USERS_FREQUENCY",
    default=60 * 30,
    description="How many seconds between repairing openedx records for faulty users",
)
REPAIR_OPENEDX_USERS_OFFSET = int(REPAIR_OPENEDX_USERS_FREQUENCY / 2)

KEYCLOAK_ORG_SYNC_FREQUENCY = get_int(
    name="KEYCLOAK_ORG_SYNC_FREQUENCY",
    default=86400,
    description="How many seconds to wait between refreshing organization data from the Keycloak API",
)

KEYCLOAK_ORG_SYNC_OFFSET = get_int(
    name="KEYCLOAK_ORG_SYNC_OFFSET",
    default=int(KEYCLOAK_ORG_SYNC_FREQUENCY / 2),
    description="Offset for the Keycloak org sync",
)

B2B_GSHEETS_UPDATE_FREQUENCY = get_int(
    name="B2B_GSHEETS_UPDATE_FREQUENCY",
    default=3600,
    description="How many seconds to wait between updating the enrollment code Google Sheets for B2B contracts",
)

B2B_GSHEETS_UPDATE_OFFSET = get_int(
    name="B2B_GSHEETS_UPDATE_OFFSET",
    default=int(B2B_GSHEETS_UPDATE_FREQUENCY / 2),
    description="Offset for the B2B enrollment code sheet updates",
)

CELERY_BEAT_SCHEDULE = {
    "retry-failed-edx-enrollments": {
        "task": "openedx.tasks.retry_failed_edx_enrollments",
        "schedule": RETRY_FAILED_EDX_ENROLLMENT_FREQUENCY,
    },
    "update-currency-exchange-rates-every-24-hrs": {
        "task": "flexiblepricing.tasks.sync_currency_exchange_rates",
        "schedule": crontab(minute=0, hour="3"),
    },
    "repair-faulty-edx-users": {
        "task": "openedx.tasks.repair_faulty_openedx_users",
        "schedule": OffsettingSchedule(
            run_every=timedelta(seconds=REPAIR_OPENEDX_USERS_FREQUENCY),
            offset=timedelta(seconds=REPAIR_OPENEDX_USERS_OFFSET),
        ),
    },
    "sync-courseruns-data": {
        "task": "courses.tasks.sync_courseruns_data",
        "schedule": crontab(
            minute=10,
            hour=CRON_COURSERUN_SYNC_HOURS,
            day_of_week=CRON_COURSERUN_SYNC_DAYS,
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "process-google-sheets-requests": {
        "task": "sheets.tasks.process_google_sheets_requests",
        "schedule": crontab(minute=CRON_PROCESS_REFUND_REQUESTS_MINUTES, hour="10-2"),
    },
    "generate-course-certificate": {
        "task": "courses.tasks.generate_course_certificates",
        "schedule": crontab(
            minute=0,
            hour=CRON_COURSE_CERTIFICATES_HOURS,
            day_of_week=CRON_COURSE_CERTIFICATES_DAYS,
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "sync-keycloak": {
        "task": "b2b.tasks.queue_organization_sync",
        "schedule": OffsettingSchedule(
            run_every=timedelta(seconds=KEYCLOAK_ORG_SYNC_FREQUENCY),
            offset=timedelta(seconds=KEYCLOAK_ORG_SYNC_OFFSET),
        ),
    },
    "push-unconfirmed-org-members-to-keycloak": {
        "task": "b2b.tasks.push_unconfirmed_org_members_to_keycloak",
        "schedule": OffsettingSchedule(
            run_every=timedelta(seconds=KEYCLOAK_ORG_SYNC_FREQUENCY),
            offset=timedelta(seconds=KEYCLOAK_ORG_SYNC_OFFSET),
        ),
    },
    "clear-expired-tokens": {
        "task": "main.tasks.run_clear_tokens",
        "schedule": crontab(minute=0, hour=9, day_of_week=1),  # every week
    },
    "upgrade-eligible-program-enrollments": {
        "task": "courses.tasks.upgrade_eligible_program_enrollments",
        "schedule": crontab(
            minute=0,
            hour=CRON_UPGRADE_PROGRAM_ENROLLMENTS_HOURS,
            day_of_week=CRON_UPGRADE_PROGRAM_ENROLLMENTS_DAYS,
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "generate-missing-program-certificates": {
        "task": "courses.tasks.generate_program_certificates",
        "schedule": crontab(
            minute=0,
            hour=CRON_MISSING_PROGRAM_CERTIFICATES_HOURS,
            day_of_week=CRON_MISSING_PROGRAM_CERTIFICATES_DAYS,
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "update-b2b-enrollment-code-sheets": {
        "task": "b2b.tasks.queue_update_all_contract_enrollment_sheets",
        "schedule": OffsettingSchedule(
            run_every=timedelta(seconds=B2B_GSHEETS_UPDATE_FREQUENCY),
            offset=timedelta(seconds=B2B_GSHEETS_UPDATE_OFFSET),
        ),
    },
    "cull-anonymous-baskets": {
        "task": "ecommerce.tasks.perform_cull_anonymous_baskets",
        "schedule": crontab(minute=0, hour=4),
    },
    "cull-stale-pending-orders": {
        "task": "ecommerce.tasks.perform_cull_stale_pending_orders",
        "schedule": crontab(minute=30, hour=4),
    },
    "check-discount-redemptions": {
        "task": "ecommerce.tasks.perform_check_for_duplicate_discount_redemptions",
        "schedule": crontab(
            minute=30,
            hour=CRON_DISCOUNT_CHECK_HOURS,
            day_of_week=CRON_DISCOUNT_CHECK_DAYS,
            day_of_month="*",
            month_of_year="*",
        ),
    },
}

# django cache back-ends
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "local-in-memory-cache",
    },
    "redis": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": CELERY_BROKER_URL,
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    },
    "durable": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "durable_cache",
    },
}

# required for migrations
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = "oauth2_provider.AccessToken"  # noqa: S105
OAUTH2_PROVIDER_APPLICATION_MODEL = "oauth2_provider.Application"
OAUTH2_PROVIDER_REFRESH_TOKEN_MODEL = "oauth2_provider.RefreshToken"  # noqa: S105

OAUTH2_PROVIDER = {
    "OIDC_ENABLED": True,
    "OIDC_RSA_PRIVATE_KEY": get_string(
        name="OIDC_RSA_PRIVATE_KEY",
        default=None,
        description="RSA private key for OIDC",
    ),
    # this is the list of available scopes
    "SCOPES": {
        "read": "Read scope",
        "write": "Write scope",
        "openid": "OpenID Connect scope",
        "user:read": "Can read user and profile data",
        # Service-to-service only, never granted to a user-facing client.
        # Remove with b2b/views/v0/service.py once org-manager status is
        # visible in Keycloak (mitodl/hq#10594).
        "b2b:manager-check": "Can check whether a user manages an organization",
        # "digitalcredentials": "Can read and write Digital Credentials data",  # noqa: ERA001
    },
    "DEFAULT_SCOPES": ["user:read"],
    "OAUTH2_VALIDATOR_CLASS": "main.oidc_provider_settings.CustomOAuth2Validator",
    # "SCOPES_BACKEND_CLASS": "mitol.oauth_toolkit_extensions.backends.ApplicationAccessOrSettingsScopes",  # noqa: ERA001
    "ERROR_RESPONSE_WITH_SCOPES": DEBUG,
    "ALLOWED_REDIRECT_URI_SCHEMES": get_delimited_list(
        name="OAUTH2_PROVIDER_ALLOWED_REDIRECT_URI_SCHEMES",
        default=["http", "https"],
        description="List of schemes allowed for oauth2 redirect URIs",
    ),
    "PKCE_REQUIRED": False,
    "REFRESH_TOKEN_EXPIRE_SECONDS": get_int(
        name="REFRESH_TOKEN_EXPIRE_SECONDS",
        default=60 * 60 * 24 * 30,  # 30 days
        description="Number of seconds until a refresh token expires",
    ),
}

SCIM_SERVICE_PROVIDER["USER_ADAPTER"] = "users.adapters.LearnUserAdapter"  # noqa: F405

ENROLLMENT_ELIGIBILITY_THROTTLE_RATE = get_string(
    name="ENROLLMENT_ELIGIBILITY_THROTTLE_RATE",
    default="2/min",
    description=(
        "DRF throttle rate for the enrollment eligibility endpoints. A cache "
        "miss there costs a live CyberSource export compliance call."
    ),
)

# DRF configuration
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework.authentication.SessionAuthentication",
        "oauth2_provider.contrib.rest_framework.OAuth2Authentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "EXCEPTION_HANDLER": "main.exceptions.exception_handler",
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
    "DEFAULT_VERSIONING_CLASS": "main.versioning.FallbackNamespaceVersioning",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "ALLOWED_VERSIONS": ["v0", "v1", "v2", "v3"],
    "DEFAULT_THROTTLE_RATES": {
        "enrollment_eligibility": ENROLLMENT_ELIGIBILITY_THROTTLE_RATE,
    },
    "DEFAULT_RENDERER_CLASSES": ("rest_framework.renderers.JSONRenderer",)
    if not DEBUG
    else (
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ),
}

# ol-django configuration

import_settings_modules(
    "mitol.payment_gateway.settings",
    "mitol.olposthog.settings.olposthog",
)

CYBERSOURCE_INQUIRY_LOG_NACL_ENCRYPTION_KEY = get_string(
    name="CYBERSOURCE_INQUIRY_LOG_NACL_ENCRYPTION_KEY",
    default=None,
    description=(
        "Base64-encoded NaCl public key used to encrypt cached CyberSource "
        "export compliance request/response payloads."
    ),
)

EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS = get_int(
    name="EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS",
    default=12,
    description=(
        "Months a manual export compliance approval lets the learner enroll "
        "in any course run or program without a new CyberSource check."
    ),
)
if EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS < 1:
    raise ImproperlyConfigured(
        "EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS must be at least 1"  # noqa: EM101
    )

# mitol-django-common
MITOL_COMMON_USER_FACTORY = "users.factories.UserFactory"

# mitol-django-mail
MITOL_MAIL_FROM_EMAIL = MIT_LEARN_FROM_EMAIL
MITOL_MAIL_REPLY_TO_ADDRESS = MITX_ONLINE_REPLY_TO_ADDRESS
MITOL_MAIL_MESSAGE_CLASSES = ["b2b.mail.EnrollmentCodeAssignmentMessage"]
MITOL_MAIL_RECIPIENT_OVERRIDE = MAILGUN_RECIPIENT_OVERRIDE
MITOL_MAIL_FORMAT_RECIPIENT_FUNC = "users.utils.format_recipient"
MITOL_MAIL_ENABLE_EMAIL_DEBUGGER = get_bool(  # NOTE: this will override the legacy mail debugger defined in this project
    name="MITOL_MAIL_ENABLE_EMAIL_DEBUGGER",
    default=False,
    description="Enable the mitol-mail email debugger",
    dev_only=True,
)

OPENEDX_OAUTH_PROVIDER = get_string(
    name="OPENEDX_OAUTH_PROVIDER",
    default="mitxpro-oauth2",
    description="Social auth provider backend name",
)

OPENEDX_SOCIAL_LOGIN_PATH = get_string(
    name="OPENEDX_SOCIAL_LOGIN_PATH",
    default="/auth/login/mitxpro-oauth2/?auth_entry=login",
    description="Open edX social auth login url",
)

OPENEDX_OAUTH_APP_NAME = get_string(
    name="OPENEDX_OAUTH_APP_NAME",
    default="edx-oauth-app",
    required=True,
    description="The 'name' value for the Open edX OAuth Application",
)
OPENEDX_API_BASE_URL = get_string(
    name="OPENEDX_API_BASE_URL",
    default="http://edx.odl.local:18000",
    description="The base URL for the Open edX API",
    required=True,
)
OPENEDX_STUDIO_API_BASE_URL = get_string(
    name="OPENEDX_STUDIO_API_BASE_URL",
    default="http://studio.edx.odl.local:18001",
    description="The base URL for the Open edX Studio CMS API",
    required=True,
)
OPENEDX_COURSE_BASE_URL = get_string(
    name="OPENEDX_COURSE_BASE_URL",
    default="http://edx.odl.local:18000/learn/course/",
    description="The base URL to use to construct URLs to a course",
)
OPENEDX_COURSE_BASE_URL_SUFFIX = get_string(
    name="OPENEDX_COURSE_BASE_URL_SUFFIX",
    default="/home",
    description="The suffix (with leading slash) to append to a course URL.",
)
OL_OPENEDX_COURSE_OUTLINE_URL = get_string(
    name="OL_OPENEDX_COURSE_OUTLINE_URL",
    default="/api/ol-course-outline/v0/{course_id}/",
    description="Path template for Open edX course outline plugin endpoint.",
)

OPENEDX_BASE_REDIRECT_URL = get_string(
    name="OPENEDX_BASE_REDIRECT_URL",
    default=OPENEDX_API_BASE_URL,
    description="The base redirect URL for an OAuth Application for the Open edX API",
)
OPENEDX_TOKEN_EXPIRES_HOURS = get_int(
    name="OPENEDX_TOKEN_EXPIRES_HOURS",
    default=1000,
    description="The number of hours until an access token for the Open edX API expires",
)
OPENEDX_API_CLIENT_ID = get_string(
    name="OPENEDX_API_CLIENT_ID",
    default=None,
    description="The OAuth2 client id to connect to Open edX with",
    required=True,
)
OPENEDX_API_CLIENT_SECRET = get_string(
    name="OPENEDX_API_CLIENT_SECRET",
    default=None,
    description="The OAuth2 client secret to connect to Open edX with",
    required=True,
)

MITX_ONLINE_REGISTRATION_ACCESS_TOKEN = get_string(
    name="MITX_ONLINE_REGISTRATION_ACCESS_TOKEN",
    default=None,
    description="Access token to secure Open edX registration API with",
)

OPENEDX_SERVICE_WORKER_API_TOKEN = get_string(
    name="OPENEDX_SERVICE_WORKER_API_TOKEN",
    default=None,
    description="Active access token with staff level permissions to use with OpenEdX API client for service tasks",
)
OPENEDX_SERVICE_WORKER_USERNAME = get_string(
    name="OPENEDX_SERVICE_WORKER_USERNAME",
    default=None,
    description="Username of the user whose token has been set in OPENEDX_SERVICE_WORKER_API_TOKEN",
)

OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID = get_string(
    name="OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_ID",
    default=None,
    description="OAuth2 client id for retirement service worker",
)
OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET = get_string(
    name="OPENEDX_RETIREMENT_SERVICE_WORKER_CLIENT_SECRET",
    default=None,
    description="OAuth2 client secret for retirement service worker",
)

OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID = get_string(
    name="OPENEDX_COURSES_SERVICE_WORKER_CLIENT_ID",
    default=OPENEDX_API_CLIENT_ID,
    description="OAuth2 client id for retirement service worker",
)
OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET = get_string(
    name="OPENEDX_COURSES_SERVICE_WORKER_CLIENT_SECRET",
    default=OPENEDX_API_CLIENT_SECRET,
    description="OAuth2 client secret for retirement service worker",
)

OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID = get_string(
    name="OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID",
    default=None,
    description=(
        "OAuth2 client id whose client-credentials JWT manages enrollments through the "
        "Open edX v2 enrollment API. The application's user must be global staff. When "
        "unset, enrollments use the v1 API with OPENEDX_SERVICE_WORKER_API_TOKEN."
    ),
)
OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET = get_string(
    name="OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_SECRET",
    default=None,
    description="OAuth2 client secret for OPENEDX_ENROLLMENTS_SERVICE_WORKER_CLIENT_ID",
)

EDX_API_CLIENT_TIMEOUT = get_int(
    name="EDX_API_CLIENT_TIMEOUT",
    default=60,
    description="Timeout (in seconds) for requests made via the edX API client",
)

OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES = get_int(
    name="OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES",
    default=3,
    description="How many times to retry a rate-limited (429) edX course list API request",
)
OPENEDX_COURSE_LIST_THROTTLE_WAIT_SECONDS = get_int(
    name="OPENEDX_COURSE_LIST_THROTTLE_WAIT_SECONDS",
    default=60,
    description="Seconds to wait before retrying a rate-limited edX course list API request when edX doesn't say how long to wait, and the longest wait allowed when it does",
)

OPENEDX_COURSE_CLONE_MAX_RETRIES = get_int(
    name="OPENEDX_COURSE_CLONE_MAX_RETRIES",
    default=5,
    description="Maximum number of retry attempts for transient Open edX course clone failures",
)

OPENEDX_COURSE_CLONE_RETRY_DELAY = get_int(
    name="OPENEDX_COURSE_CLONE_RETRY_DELAY",
    default=300,
    description="Base retry delay in seconds for Open edX course clone retries; each successive retry multiplies this delay",
)

OPENEDX_COURSE_CLONE_RETRY_JITTER = get_int(
    name="OPENEDX_COURSE_CLONE_RETRY_JITTER",
    default=60,
    description="Maximum number of randomized jitter seconds to add to Open edX course clone retries",
)

# django debug toolbar only in debug mode
if DEBUG:
    INSTALLED_APPS += ("debug_toolbar",)
    # it needs to be enabled before other middlewares
    MIDDLEWARE = ("debug_toolbar.middleware.DebugToolbarMiddleware",) + MIDDLEWARE  # noqa: RUF005

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"


# Open Exchange Rates
OPEN_EXCHANGE_RATES_URL = get_string(
    name="OPEN_EXCHANGE_RATES_URL",
    default="https://openexchangerates.org/api/",
    description="open exchange api url for fetching currency exchange rate",
)
OPEN_EXCHANGE_RATES_APP_ID = get_string(
    name="OPEN_EXCHANGE_RATES_APP_ID",
    default="",
    description="open exchange app id for fetching currency exchange rate",
)

MITX_ONLINE_REFINE_OIDC_CONFIG_CLIENT_ID = get_string(
    name="MITX_ONLINE_REFINE_OIDC_CONFIG_CLIENT_ID",
    default=None,
    description="open exchange app id for fetching currency exchange rate",
)
MITX_ONLINE_REFINE_OIDC_CONFIG_AUTHORITY = get_string(
    name="MITX_ONLINE_REFINE_OIDC_CONFIG_AUTHORITY",
    default=urljoin(SITE_BASE_URL, "/oauth2/"),
    description="open exchange app id for fetching currency exchange rate",
)
MITX_ONLINE_REFINE_OIDC_CONFIG_REDIRECT_URI = get_string(
    name="MITX_ONLINE_REFINE_OIDC_CONFIG_REDIRECT_URI",
    default=urljoin(SITE_BASE_URL, "/staff-dashboard/oauth2/login/"),
    description="Url to redirect the user to",
)
MITX_ONLINE_REFINE_MITX_ONLINE_DATASOURCE = get_string(
    name="MITX_ONLINE_REFINE_MITX_ONLINE_DATASOURCE",
    default=urljoin(SITE_BASE_URL, "/api"),
    description="open exchange app id for fetching currency exchange rate",
)
GOOGLE_DOMAIN_VERIFICATION_TAG_VALUE = get_string(
    name="GOOGLE_DOMAIN_VERIFICATION_TAG_VALUE",
    default=None,
    description="The value of the meta tag used by Google to verify the owner of a domain (used for enabling push notifications)",
)

MITOL_GOOGLE_SHEETS_REFUNDS_PLUGINS = ["sheets.refunds_plugin.RefundPlugin"]
MITOL_GOOGLE_SHEETS_DEFERRALS_PLUGINS = ["sheets.deferrals_plugin.DeferralPlugin"]


# Fastly configuration
# MITxOnline's own Fastly config follows the convention used throughout this file:
# the MITX_ONLINE_-prefixed name is the *env var*, the unprefixed one the setting
# (as EMAIL_BACKEND is read from MITX_ONLINE_EMAIL_BACKEND, and 16 others).
# These three previously inverted that -- prefixed settings reading bare env vars --
# which is how the env vars came to be renamed to the setting names, breaking the
# read entirely: https://github.com/mitodl/ol-infrastructure/pull/5119
FASTLY_AUTH_TOKEN = get_string(
    name="MITX_ONLINE_FASTLY_AUTH_TOKEN",
    default=None,
    description="Optional token for the Fastly purge API.",
)

FASTLY_URL = get_string(
    name="MITX_ONLINE_FASTLY_URL",
    default="https://api.fastly.com",
    description="The URL to the Fastly API.",
)

# Not MITX_ONLINE_-prefixed, because the value is not MITxOnline's: MIT_LEARN_* is
# this file's namespace for MIT Learn config, and those seven settings all use the
# env var name unchanged.
MIT_LEARN_FASTLY_SERVICE_ID = get_string(
    name="MIT_LEARN_FASTLY_SERVICE_ID",
    default=None,
    description=(
        "Fastly service ID for the MIT Learn frontend, used for surrogate key "
        "(tag) purging. MIT Learn tags its product page responses with MITxOnline "
        "surrogate keys, so this is Learn's service ID -- not the service ID of "
        "MITxOnline's own Fastly service."
    ),
)

# Hubspot sync settings
MITOL_HUBSPOT_API_PRIVATE_TOKEN = get_string(
    name="MITOL_HUBSPOT_API_PRIVATE_TOKEN",
    default=None,
    description="Hubspot private token to authenticate with API",
)
MITOL_HUBSPOT_API_RETRIES = get_int(
    name="MITOL_HUBSPOT_API_RETRIES",
    default=3,
    description="Number of times to retry a failed hubspot API request",
)
MITOL_HUBSPOT_API_ID_PREFIX = get_string(
    name="MITOL_HUBSPOT_API_ID_PREFIX",
    default="MITXONLINE",
    description="The prefix to use for hubspot unique_app_id field values",
)
HUBSPOT_PIPELINE_ID = get_string(
    name="HUBSPOT_PIPELINE_ID",
    default="default",
    description="Hubspot ID for the ecommerce pipeline",
)
HUBSPOT_MAX_CONCURRENT_TASKS = get_int(
    name="HUBSPOT_MAX_CONCURRENT_TASKS",
    default=4,
    description="Max number of concurrent Hubspot tasks to run",
)
HUBSPOT_TASK_DELAY = get_int(
    name="HUBSPOT_TASK_DELAY",
    default=60,
    description="Number of milliseconds to wait between consecutive Hubspot calls",
)

UAI_MITOL_HUBSPOT_API_PRIVATE_TOKEN = get_string(
    name="UAI_MITOL_HUBSPOT_API_PRIVATE_TOKEN",
    default=None,
    description="Hubspot private token for UAI/Learn account",
)
UAI_HUBSPOT_PIPELINE_ID = get_string(
    name="UAI_HUBSPOT_PIPELINE_ID",
    default="75e28846-ad0d-4be2-a027-5e1da6590b98",
    description="Hubspot ecommerce pipeline ID for the UAI/xPro account",
)

SPECTACULAR_SETTINGS = open_spectacular_settings


# apigateway configuration

# Disable middleware. For local testing - you can have the middleware in place
# but not use it and use Django's built-in users instead.
MITOL_APIGATEWAY_DISABLE_MIDDLEWARE = get_bool(
    name="MITOL_APIGATEWAY_DISABLE_MIDDLEWARE",
    default=True,
    description="Disable middleware",
)

# Maps user data from the upstream API gateway to the user model(s)
MITOL_APIGATEWAY_USERINFO_MODEL_MAP = {
    # Mappings to the user model.
    "user_fields": {
        # Keys are data returned from the API gateway.
        # Values are tuple of model name (from above) and field name.
        # The base model is "user".
        "preferred_username": "username",
        "email": "email",
        "sub": "global_id",
        "name": ("name", False),
    },
    # Additional models to map in.
    # Key is the model name, then a list of tuples of header field name, model
    # field name, and default. The FK for the related user should be "user".
    "additional_models": {
        # ..then add additional ones here if needed
        "users.UserProfile": [],
        "users.LegalAddress": [],
    },
}

# MITOL_APIGATEWAY_USERINFO_CREATE (default True) and
# MITOL_APIGATEWAY_USERINFO_UPDATE (default False) are read from the environment
# by mitol.apigateway.settings. Declaring them here again raises at import.

# URL configuation

# Set to the URL that APISIX uses for logout.
MITOL_APIGATEWAY_LOGOUT_URL = "/logout/oidc"

# Set to the default URL the user should be sent to when logging out.
# If there's no redirect URL specified otherwise, the user gets sent here.
MITOL_APIGATEWAY_DEFAULT_POST_LOGOUT_DEST = get_string(
    name="MITOL_APIGATEWAY_DEFAULT_POST_LOGOUT_DEST",
    default="/",
    description="The URL to redirect to after logging out",
)

# Set to the list of hosts the app is allowed to redirect to.
MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS = get_delimited_list(
    name="MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS",
    default=["localhost", "mitxonline.odl.local"],
    description="The list of hosts the app is allowed to redirect to",
)

# Telemetry turns on when any of OTEL_EXPORTER_OTLP_TRACES_ENDPOINT,
# OTEL_EXPORTER_OTLP_METRICS_ENDPOINT or OTEL_EXPORTER_OTLP_ENDPOINT is set in
# the environment, or the OPENTELEMETRY_ENDPOINT setting below is. Per signal
# the environment is read most-specific-first, and the setting applies only
# when the environment supplies nothing. There is no flag to disable it.
OPENTELEMETRY_SERVICE_NAME = get_string(
    name="OPENTELEMETRY_SERVICE_NAME",
    default="mitxonline",
    description="The name of the service to report to opentelemetry",
)
OPENTELEMETRY_INSECURE = get_bool(
    name="OPENTELEMETRY_INSECURE",
    default=True,
    description="Use insecure connection to opentelemetry",
)
OPENTELEMETRY_ENDPOINT = get_string(
    name="OPENTELEMETRY_ENDPOINT",
    default=None,
    description="Endpoint for opentelemetry",
)
# Name must match what mitol.observability.telemetry looks up, or the default
# silently applies instead.
OPENTELEMETRY_BATCH_SIZE = get_int(
    name="OPENTELEMETRY_BATCH_SIZE",
    default=512,
    description="Batch size for traces",
)
OPENTELEMETRY_EXPORT_TIMEOUT_MS = get_int(
    name="OPENTELEMETRY_EXPORT_TIMEOUT_MS",
    default=5000,
    description="Timeout for opentelemetry export",
)

DISABLE_USER_REPAIR_TASK = get_bool(
    name="DISABLE_USER_REPAIR_TASK",
    default=False,
    description="Disable the task so it no-ops",
)

EDX_MIGRATION_WAREHOUSE = get_string(
    name="EDX_MIGRATION_WAREHOUSE",
    default="trino",
    description=(
        "Which data platform warehouse migrate_edx_data reads from: trino "
        "(TRINO_* settings) or starrocks (STARROCKS_* settings)"
    ),
)

TRINO_HOST = get_string(
    name="TRINO_HOST",
    default=None,
    description="Host URL for Trino server",
)

TRINO_PORT = get_int(
    name="TRINO_PORT",
    default=443,
    description="Port number for Trino server",
)

TRINO_CATALOG = get_string(
    name="TRINO_CATALOG",
    default=None,
    description="Catalog name for Trino queries",
)

TRINO_USER = get_string(
    name="TRINO_USER",
    default=None,
    description="Username for Trino authentication",
)

TRINO_PASSWORD = get_string(
    name="TRINO_PASSWORD",
    default=None,
    description="Password for Trino authentication",
)

STARROCKS_HOST = get_string(
    name="STARROCKS_HOST",
    default=None,
    description="Host of the data platform's StarRocks FE, read by migrate_edx_data",
)

STARROCKS_PORT = get_int(
    name="STARROCKS_PORT",
    default=9030,
    description="MySQL protocol port of the data platform's StarRocks FE",
)

STARROCKS_USER = get_string(
    name="STARROCKS_USER",
    default=None,
    description="Username for StarRocks authentication",
)

STARROCKS_PASSWORD = get_string(
    name="STARROCKS_PASSWORD",
    default=None,
    description="Password for StarRocks authentication",
)

VERIFIABLE_CREDENTIAL_SIGNER_URL = get_string(
    name="VERIFIABLE_CREDENTIAL_SIGNER_URL",
    default="",
    description="The URL of the VC Signer service. Used for issuing verifiable credentials.",
)

VERIFIABLE_CREDENTIAL_BEARER_TOKEN = get_string(
    name="VERIFIABLE_CREDENTIAL_BEARER_TOKEN",
    default="",
    description="The bearer token used to authenticate with the VC Signer service.",
)

VERIFIABLE_CREDENTIAL_DID = get_string(
    name="VERIFIABLE_CREDENTIAL_DID",
    default="",
    description="The Decentralized Identifier (DID) used as the issuer for verifiable credentials.",
)

MIT_LEARN_ATTACH_URL = get_string(
    name="MIT_LEARN_ATTACH_URL",
    default=f"{MIT_LEARN_BASE_URL}/enrollmentcode/",
    description="The URL to use for generating contract attachment URLs for B2B.",
)

B2B_IDP_LOGIN_CLIENT_ID = get_string(
    name="B2B_IDP_LOGIN_CLIENT_ID",
    default=None,
    description=(
        "The Keycloak client ID used in the login link for a B2B identity"
        " provider. It is the client of the app partner learners land in."
    ),
)

B2B_IDP_LOGIN_REDIRECT_URI = get_string(
    name="B2B_IDP_LOGIN_REDIRECT_URI",
    default=None,
    description=(
        "Where Keycloak sends the browser after a login through a B2B identity"
        " provider's login link. It is the API gateway login URL of the app"
        " partner learners land in, and a valid redirect URI of"
        " B2B_IDP_LOGIN_CLIENT_ID."
    ),
)

if ECOMMERCE_DEFAULT_PAYMENT_GATEWAY == "None":  # noqa: F405
    ECOMMERCE_DEFAULT_PAYMENT_GATEWAY = MITOL_PAYMENT_GATEWAY_CYBERSOURCE

# User location settings

LOCATION_FORCE_COUNTRY = get_string(
    name="LOCATION_FORCE_COUNTRY",
    default="",
    description="Force the system to resolve a user's location to this country code.",
)

LOCATION_FORCE_PROFILE_COUNTRY = get_bool(
    name="LOCATION_FORCE_PROFILE_COUNTRY",
    default=False,
    description="Force the system to always resolve a user's location to the country set in their profile.",
)
