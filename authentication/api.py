"""Authentication api"""

from importlib import import_module

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY

USERNAME_COLLISION_ATTEMPTS = 10

# ApisixUserMiddleware ends a session on a request without the gateway's
# userinfo header only if a RemoteUserBackend started it. The requests that
# create_user_session is for never go through a gateway login, so their session
# has to name this backend, and AUTHENTICATION_BACKENDS has to list it.
SERVER_SESSION_BACKEND = "django.contrib.auth.backends.ModelBackend"


def create_user_session(user):
    """
    Creates a new session for the user based on the configured session engine

    This is how we log a user in to Open edX from the server (see
    openedx.api.create_edx_auth_token): Open edX sends the session back to our
    /oauth2/authorize as if it were the user's browser.

    Args:
        user(User): the user for which to create a session

    Returns:
        SessionBase: the created session
    """
    SessionStore = import_module(settings.SESSION_ENGINE).SessionStore

    session = SessionStore()

    session[SESSION_KEY] = user._meta.pk.value_to_string(user)  # noqa: SLF001
    session[BACKEND_SESSION_KEY] = SERVER_SESSION_BACKEND
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.save()

    return session
