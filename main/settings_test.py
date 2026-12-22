"""
Validate that our settings functions work
"""

import re
import sys
from types import SimpleNamespace

import pytest
import tomllib
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.db.utils import load_backend
from mitol.common import envs


@pytest.fixture(autouse=True)
def settings_sandbox(monkeypatch):
    """Cleanup settings after a test"""

    monkeypatch.delenv("MITX_ONLINE_DB_DISABLE_SSL", raising=False)
    monkeypatch.delenv("CSRF_COOKIE_DOMAIN", raising=False)
    monkeypatch.delenv("CSRF_TRUSTED_ORIGINS", raising=False)
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "main.settings")
    monkeypatch.setenv("MAILGUN_SENDER_DOMAIN", "mailgun.fake.domain")
    monkeypatch.setenv("MAILGUN_KEY", "fake_mailgun_key")
    monkeypatch.setenv("MITX_ONLINE_BASE_URL", "http://localhost:8013")

    def _get():
        return vars(sys.modules["main.settings"])

    def _patch(overrides):
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)

        return _reload()

    def _reload():
        """
        Reload settings module with cleanup to restore it.

        Returns:
            dict: dictionary of the newly reloaded settings ``vars``
        """
        envs.env.reload()
        return _get()

    yield SimpleNamespace(
        patch=_patch,
        reload=_reload,
        get=_get,
    )

    _reload()


def test_s3_settings(settings_sandbox):
    """Verify that we enable and configure S3 with a variable"""
    # Unset, we don't do S3
    settings_vars = settings_sandbox.patch({"MITX_ONLINE_USE_S3": "False"})

    assert settings_vars.get("STORAGES", {}).get("default", {}).get("BACKEND") is None

    with pytest.raises(ImproperlyConfigured):
        settings_sandbox.patch({"MITX_ONLINE_USE_S3": "True"})

    # Verify it all works with it enabled and configured 'properly'
    settings_vars = settings_sandbox.patch(
        {
            "MITX_ONLINE_USE_S3": "True",
            "AWS_ACCESS_KEY_ID": "1",
            "AWS_SECRET_ACCESS_KEY": "2",
            "AWS_STORAGE_BUCKET_NAME": "3",
        }
    )
    assert (
        settings_vars.get("STORAGES", {}).get("default", {}).get("BACKEND")
        == "storages.backends.s3boto3.S3Boto3Storage"
    )
    assert settings_vars["AWS_S3_CUSTOM_DOMAIN"] is None

    settings_vars = settings_sandbox.patch(
        {
            "MITX_ONLINE_USE_S3": "True",
            "AWS_ACCESS_KEY_ID": "1",
            "AWS_SECRET_ACCESS_KEY": "2",
            "AWS_STORAGE_BUCKET_NAME": "3",
            "AWS_S3_CUSTOM_DOMAIN": "mitxonline.example.com/media",
        }
    )
    assert settings_vars["AWS_S3_CUSTOM_DOMAIN"] == "mitxonline.example.com/media"


def test_admin_settings(settings_sandbox, settings):
    """Verify that we configure email with environment variable"""

    settings_vars = settings_sandbox.patch({"MITX_ONLINE_ADMIN_EMAIL": ""})
    assert settings_vars["ADMINS"] == ()

    test_admin_email = "cuddle_bunnies@example.com"
    settings_vars = settings_sandbox.patch(
        {"MITX_ONLINE_ADMIN_EMAIL": test_admin_email}
    )
    assert (("Admins", test_admin_email),) == settings_vars["ADMINS"]

    # Manually set ADMIN to our test setting and verify e-mail
    # goes where we expect
    settings.ADMINS = (("Admins", test_admin_email),)
    mail.mail_admins("Test", "message")
    assert test_admin_email in mail.outbox[0].to


def test_csrf_cookie_domain(settings_sandbox):
    """Verify that we can configure CSRF_COOKIE_DOMAIN with a var"""
    # Test the default
    settings_vars = settings_sandbox.reload()
    assert settings_vars.get("CSRF_COOKIE_DOMAIN") is None

    # Verify the env var works
    settings_vars = settings_sandbox.patch({"CSRF_COOKIE_DOMAIN": "some.domain.com"})
    assert settings_vars.get("CSRF_COOKIE_DOMAIN") == "some.domain.com"


def test_csrf_trusted_origins(settings_sandbox):
    """Verify that we can configure CSRF_TRUSTED_ORIGINS with a var"""
    # Test the default
    settings_vars = settings_sandbox.reload()
    assert settings_vars.get("CSRF_TRUSTED_ORIGINS") == []

    # Verify the env var works
    settings_vars = settings_sandbox.patch(
        {
            "CSRF_TRUSTED_ORIGINS": "some.domain.com, some.other.domain.org",
        }
    )
    assert settings_vars.get("CSRF_TRUSTED_ORIGINS") == [
        "some.domain.com",
        "some.other.domain.org",
    ]


def test_mitol_apigateway_allowed_redirect_hosts(settings_sandbox):
    """Verify that we can configure MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS with a var"""
    # Test the default
    settings_vars = settings_sandbox.reload()
    assert settings_vars.get("MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS") == [
        "localhost",
        "mitxonline.odl.local",
    ]

    # Verify the env var works
    settings_vars = settings_sandbox.patch(
        {
            "MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS": "some.domain.com, some.other.domain.org",
        }
    )
    assert settings_vars.get("MITOL_APIGATEWAY_ALLOWED_REDIRECT_HOSTS") == [
        "some.domain.com",
        "some.other.domain.org",
    ]


def test_db_ssl_enable(monkeypatch, settings_sandbox):
    """Verify that we can enable/disable database SSL with a var"""
    # Check default state is SSL on
    settings_vars = settings_sandbox.reload()
    assert settings_vars["DATABASES"]["default"]["OPTIONS"] == {"sslmode": "require"}

    # Check enabling the setting explicitly
    settings_vars = settings_sandbox.patch({"MITX_ONLINE_DB_DISABLE_SSL": "True"})
    assert settings_vars["DATABASES"]["default"]["OPTIONS"] == {}

    # Disable it
    settings_vars = settings_sandbox.patch({"MITX_ONLINE_DB_DISABLE_SSL": "False"})
    assert settings_vars["DATABASES"]["default"]["OPTIONS"] == {"sslmode": "require"}


def test_database_url_parsing(settings_sandbox):
    """DATABASE_URL is parsed into the default database's connection settings"""
    settings_vars = settings_sandbox.patch(
        {
            # The query string is dropped: OPTIONS is replaced by the SSL setting
            "DATABASE_URL": "postgres://mxo:p%40ss@db.example.com:5433/mitxonline?connect_timeout=5",  # pragma: allowlist secret
            "MITX_ONLINE_DB_CONN_MAX_AGE": "60",
        }
    )
    database = settings_vars["DATABASES"]["default"]
    assert load_backend(database["ENGINE"]).DatabaseWrapper.vendor == "postgresql"
    assert {
        key: database[key]
        for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT", "CONN_MAX_AGE")
    } == {
        "NAME": "mitxonline",
        "USER": "mxo",
        "PASSWORD": "p@ss",  # pragma: allowlist secret
        "HOST": "db.example.com",
        "PORT": 5433,
        "CONN_MAX_AGE": 60,
    }
    assert database["OPTIONS"] == {"sslmode": "require"}


def test_database_url_default(monkeypatch, settings_sandbox):
    """Without a DATABASE_URL the default database is db.sqlite3 in the project root"""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MITX_ONLINE_DB_CONN_MAX_AGE", raising=False)
    settings_vars = settings_sandbox.reload()
    database = settings_vars["DATABASES"]["default"]
    assert {
        key: database[key]
        for key in ("ENGINE", "NAME", "USER", "HOST", "PORT", "CONN_MAX_AGE")
    } == {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": f"{settings_vars['BASE_DIR']}/db.sqlite3",
        "USER": "",
        "HOST": "",
        "PORT": "",
        "CONN_MAX_AGE": 0,
    }


@pytest.mark.skip("Not fully implemented")
def test_bump_my_version_format(settings):
    """Verify VERSION is in sync with pyproject.toml and matches a version format."""
    with open("pyproject.toml", "rb") as f:  # noqa: PTH123
        pyproject = tomllib.load(f)
    version_pattern = pyproject["tool"]["bumpversion"]["parse"]
    package_version = pyproject["project"]["version"]
    assert package_version == settings.VERSION
    semver_pattern = r"[0-9]+\.[0-9]+\.[0-9]+"
    assert re.fullmatch(version_pattern, settings.VERSION) or re.fullmatch(
        semver_pattern, settings.VERSION
    ), f'VERSION "{settings.VERSION}" does not match calver or semver format'


def test_export_compliance_manual_approval_months_default(
    settings_sandbox, monkeypatch
):
    """A manual approval lasts six months unless the environment says otherwise"""
    monkeypatch.delenv("EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS", raising=False)
    settings_vars = settings_sandbox.reload()
    assert settings_vars["EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS"] == 6


@pytest.mark.parametrize("months", ["0", "-1"])
def test_export_compliance_manual_approval_months_minimum(settings_sandbox, months):
    """An approval period under one month is rejected at startup"""
    with pytest.raises(ImproperlyConfigured):
        settings_sandbox.patch({"EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS": months})

    # Restore a valid value so the sandbox's teardown reload succeeds.
    settings_vars = settings_sandbox.patch(
        {"EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS": "1"}
    )
    assert settings_vars["EXPORT_COMPLIANCE_MANUAL_APPROVAL_MONTHS"] == 1
