"""Authentication Apps"""

from django.apps import AppConfig


class AuthenticationConfig(AppConfig):
    """Authentication AppConfig"""

    name = "authentication"

    def ready(self):
        """Connect the gateway signal receivers"""
        from authentication import receivers  # noqa: F401, PLC0415
