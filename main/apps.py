"""
Django app
"""

import logging

from django.apps import AppConfig


class RootConfig(AppConfig):
    """AppConfig for this project"""

    name = "main"

    def ready(self):
        from mitol.common import envs  # noqa: PLC0415
        from mitol.olposthog.features import configure  # noqa: PLC0415

        from main.cybersource_compat import (  # noqa: PLC0415
            apply_cybersource_urllib3_compat,
        )

        envs.validate()
        configure()
        apply_cybersource_urllib3_compat()
        configure_template_logging()


def configure_template_logging():
    """
    Pin the django.template logger to DJANGO_TEMPLATE_LOG_LEVEL.

    mitol-django-observability calls dictConfig from its own ready(), which
    resets django.template to inherit the django logger's level. That app is
    listed after this one, so configure structlog now (the call is idempotent,
    making the later one a no-op) and then set the level so it sticks.
    """
    from django.conf import settings  # noqa: PLC0415
    from mitol.observability.logging import configure_structlog  # noqa: PLC0415

    configure_structlog()
    logging.getLogger("django.template").setLevel(
        resolve_template_log_level(settings.DJANGO_TEMPLATE_LOG_LEVEL)
    )


def resolve_template_log_level(value):
    """
    Return the numeric log level for a DJANGO_TEMPLATE_LOG_LEVEL value.

    An empty or unknown value logs a warning and returns INFO, since a bad value
    for a log-noise setting shouldn't stop the app from starting.
    """
    level = logging.getLevelName(value)
    if not isinstance(level, int):
        logging.getLogger(__name__).warning(
            "Invalid DJANGO_TEMPLATE_LOG_LEVEL %r, using INFO", value
        )
        level = logging.INFO
    return level
