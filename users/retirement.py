"""Retire a user from MITx Online and Open edX"""

import logging
from urllib.parse import urlparse

from django.conf import settings
from user_util import user_util

from authentication.utils import block_user_email
from openedx.api import bulk_retire_edx_users, update_edx_user_email

log = logging.getLogger(__name__)

RETIRED_USER_SALTS = ["mitx-online-retired-email"]
RETIRED_EMAIL_DOMAIN = f"retired.{urlparse(settings.SITE_BASE_URL).netloc}"
RETIRED_EMAIL_FMT = "retired_email_{}@" + RETIRED_EMAIL_DOMAIN


class UserRetirementError(Exception):
    """Raised when a user could not be retired"""


def get_retired_email(email):
    """Convert a user's email to the retired email format"""
    return user_util.get_retired_email(email, RETIRED_USER_SALTS, RETIRED_EMAIL_FMT)


def is_retired_email(email):
    """Return True if the email is already in the retired email format"""
    return email.lower().endswith(f"@{RETIRED_EMAIL_DOMAIN.lower()}")


def retire_user(user, *, block_email=False, retire_on_edx=True):
    """
    Retire a user so their email address can be used by a new account.

    The username is replaced too when it is the same as the email.

    Open edX keeps a hash of the email a user had when they were retired and
    refuses to let that email register again. So the email is replaced with a
    retired placeholder and pushed to edX *before* edX retirement is requested;
    edX then hashes the placeholder and the original address stays free.

    The steps are ordered so a failure can be retried: once the email has been
    replaced it is not replaced again, and the user stays active until edX has
    accepted the retirement request.

    Args:
        user (users.models.User): the user to retire
        block_email (bool): if True, add the original email to the blocklist
        retire_on_edx (bool): if False, skip the edX steps (e.g. for users
            without an edX account)

    Returns:
        str: the user's original email address

    Raises:
        UserRetirementError: if the user is already deactivated or a step failed
    """
    if not user.is_active:
        msg = f"User '{user}' is already deactivated in MITx Online"
        raise UserRetirementError(msg)

    original_email = user.email
    already_retired_email = is_retired_email(original_email)

    original_username = user.username
    if not already_retired_email:
        user.email = get_retired_email(original_email)
        # Keycloak usernames are often the email, and a new account's username
        # comes from Keycloak, so an email-shaped username has to be freed too.
        if original_username.lower() == original_email.lower():
            user.username = user.email
        user.save(update_fields=["email", "username"])

    if retire_on_edx:
        if not already_retired_email:
            # edX reads the new email from MITx Online over OAuth, so this has
            # to run after the email is saved and while the user is still active.
            try:
                update_edx_user_email(user)
            except Exception as exc:
                user.email = original_email
                user.username = original_username
                user.save(update_fields=["email", "username"])
                msg = f"Could not update the email on edX for user '{user}': {exc}"
                raise UserRetirementError(msg) from exc

        if not user.edx_username:
            msg = f"User '{user}' has no edX username, so edX retirement can't be requested"
            raise UserRetirementError(msg)

        resp = bulk_retire_edx_users(user.edx_username)
        if user.edx_username not in resp.get("successful_user_retirements", []):
            msg = f"Could not initiate retirement request on edX for user '{user}'"
            raise UserRetirementError(msg)

    if block_email and not already_retired_email:
        block_user_email(email=original_email)

    user.is_active = False
    user.set_unusable_password()
    user.save()

    log.info("Retired user %s (email was %s)", user.id, original_email)
    return original_email
