"""Receivers for the API gateway's signals"""

import base64
import binascii
import json
import logging

from django.dispatch import receiver
from mitol.apigateway.backends import ApisixRemoteUserBackend
from mitol.apigateway.signals import user_synced

from b2b.api import reconcile_user_orgs

log = logging.getLogger(__name__)

ID_TOKEN_HEADER_NAME = "HTTP_X_ID_TOKEN"  # noqa: S105


def _b64decode_json(value: str) -> dict:
    """Decode a base64 (standard or URL-safe, padding optional) JSON value."""

    padded = value + "=" * (-len(value) % 4)
    return json.loads(
        base64.urlsafe_b64decode(padded.replace("+", "-").replace("/", "_"))
    )


def decode_id_token_header(request) -> dict | None:
    """
    Decode the ID token claims APISIX passes along in X-ID-Token.

    APISIX sends the ID token's claims as base64-encoded JSON, the same way it
    sends X-Userinfo. If it's a raw JWT instead, the payload segment is used.
    The signature isn't checked: like X-Userinfo, this header is trusted
    because it comes from APISIX.

    Args:
    - request (HttpRequest): the request

    Returns:
    - dict of ID token claims, or None if the header is missing or unreadable
    """

    header = request.META.get(ID_TOKEN_HEADER_NAME)

    if not header:
        return None

    try:
        segments = header.split(".")
        claims = _b64decode_json(segments[1] if len(segments) == 3 else header)  # noqa: PLR2004
    except (binascii.Error, UnicodeDecodeError, ValueError):
        log.warning("Unable to decode the %s header", ID_TOKEN_HEADER_NAME)
        return None

    return claims if isinstance(claims, dict) else None


def get_session_auth_time(request) -> int | None:
    """
    Get the time the user authenticated for this APISIX session.

    X-Userinfo doesn't carry any session claims, so this comes from the ID
    token. auth_time is when the user authenticated with Keycloak, which stays
    the same for the life of the session; iat is used if it's not there.

    Returns:
    - int, seconds since the epoch, or None if we can't tell
    """

    claims = decode_id_token_header(request)

    if not claims:
        return None

    auth_time = claims.get("auth_time", claims.get("iat"))

    try:
        return int(auth_time) if auth_time is not None else None
    except (TypeError, ValueError):
        return None


@receiver(user_synced, sender=ApisixRemoteUserBackend)
def reconcile_orgs_from_userinfo(
    sender,  # noqa: ARG001
    *,
    request,
    user,
    decoded_headers,
    **kwargs,  # noqa: ARG001
):
    """
    Match the user's organizations to the ones in the gateway's userinfo.

    SCIM should also take care of this, but local deployments won't necessarily
    have it. This runs on every authenticated request, so reconcile_user_orgs
    checks its cache before doing any work.

    If this raises, the error is logged, the user stays logged in, and their
    next request tries again.
    """
    organizations = decoded_headers.get("organization") or {}
    reconcile_user_orgs(
        user,
        [org["id"] for org in organizations.values()],
        session_auth_time=get_session_auth_time(request),
    )
