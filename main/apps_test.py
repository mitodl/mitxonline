"""Tests for main.apps"""

import logging

import pytest

from main.apps import configure_template_logging, resolve_template_log_level


@pytest.fixture
def template_logger():
    """Restore the django.template logger level after the test."""
    logger = logging.getLogger("django.template")
    django_logger = logging.getLogger("django")
    original_level = logger.level
    original_django_level = django_logger.level
    yield logger
    logger.setLevel(original_level)
    django_logger.setLevel(original_django_level)


@pytest.mark.parametrize("level", ["INFO", "DEBUG", "WARNING"])
def test_configure_template_logging(settings, template_logger, level):
    """django.template uses DJANGO_TEMPLATE_LOG_LEVEL, not the django logger's level"""
    settings.DJANGO_TEMPLATE_LOG_LEVEL = level
    logging.getLogger("django").setLevel(logging.DEBUG)

    configure_template_logging()

    assert template_logger.getEffectiveLevel() == logging.getLevelName(level)


@pytest.mark.parametrize("value", ["", "bogus", "10"])
def test_configure_template_logging_invalid_level(settings, template_logger, value):
    """An invalid DJANGO_TEMPLATE_LOG_LEVEL falls back to INFO instead of raising"""
    settings.DJANGO_TEMPLATE_LOG_LEVEL = value

    configure_template_logging()

    assert template_logger.getEffectiveLevel() == logging.INFO


def test_template_logging_survives_app_startup(settings):
    """
    The level set in RootConfig.ready() is still in place after every app's
    ready() has run, including mitol-django-observability's dictConfig call.
    """
    assert logging.getLogger("django.template").level == resolve_template_log_level(
        settings.DJANGO_TEMPLATE_LOG_LEVEL
    )
