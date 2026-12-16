"""Helpers for tests that send requests the way APISIX does"""

import base64
import json


def b64json(data, *, urlsafe=False):
    """Base64-encode some data as JSON."""

    encoder = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    return encoder(json.dumps(data).encode()).decode()


def userinfo(user):
    """Build the Keycloak userinfo for a user."""

    return {
        "sub": str(user.global_id),
        "preferred_username": user.username,
        "email": user.email,
        "name": user.name,
    }


def userinfo_header(user):
    """Build the X-Userinfo header APISIX sends for a user."""

    return b64json(userinfo(user))
