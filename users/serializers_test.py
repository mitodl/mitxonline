"""Tests for users.serializers"""

import pytest
import responses
from pytest_lazy_fixtures import lf
from rest_framework import status

from openedx.api import OPENEDX_REGISTRATION_VALIDATION_PATH
from users.models import HIGHEST_EDUCATION_CHOICES, LegalAddress
from users.serializers import (
    LegalAddressSerializer,
    UserSerializer,
)

# pylint:disable=redefined-outer-name

USERNAME = "my-username"


@pytest.fixture
def application(settings):
    """Test data and settings needed for create_edx_user tests"""
    settings.OPENEDX_API_BASE_URL = "http://example.com"


def test_validate_legal_address(valid_address_dict):
    """Test that correct address data validates"""
    serializer = LegalAddressSerializer(data=valid_address_dict)
    assert serializer.is_valid() is True


@pytest.mark.parametrize(
    "field,value,error",  # noqa: PT006
    [
        ["country", "", "This field may not be blank."],  # noqa: PT007
        ["country", None, "This field may not be null."],  # noqa: PT007
    ],
)
def test_validate_required_fields(valid_address_dict, field, value, error):
    """Test that missing required fields causes a validation error"""
    valid_address_dict[field] = value
    serializer = LegalAddressSerializer(data=valid_address_dict)
    assert serializer.is_valid() is False
    assert str(serializer.errors[field][0]) == error


@pytest.mark.parametrize(
    "address_type,error",  # noqa: PT006
    [
        [lf("valid_address_dict"), None],  # noqa: PT007
        [lf("intl_address_dict"), None],  # noqa: PT007
        (
            lf("invalid_address_dict"),
            "Invalid state specified",
        ),
        [lf("address_no_state_dict"), None],  # noqa: PT007
    ],
)
def test_legal_address_validate_state_field(address_type, error):
    """Tests that the LegalAddressSerializer properly validates the state field"""
    serializer = LegalAddressSerializer(data=address_type)
    if error is None:
        assert serializer.is_valid()
    else:
        assert serializer.is_valid() is False
        assert error in serializer.errors["state"]


def test_update_user_serializer(settings, user, valid_address_dict):
    """Test that a UserSerializer can be updated properly"""
    serializer = UserSerializer(
        instance=user,
        data={"legal_address": valid_address_dict},
        partial=True,
    )
    assert serializer.is_valid()
    serializer.save()
    assert isinstance(user.legal_address, LegalAddress)


def test_update_user_serializer_ignores_email_password_is_active(
    user, valid_address_dict
):
    """UserSerializer never writes email, password or is_active"""
    original_email = user.email
    original_password = user.password
    serializer = UserSerializer(
        instance=user,
        data={
            "email": "someone-else@example.com",
            "password": "ignored-password-value",
            "is_active": False,
            "legal_address": valid_address_dict,
        },
        partial=True,
    )
    assert serializer.is_valid(), serializer.errors
    serializer.save()

    user.refresh_from_db()
    assert user.email == original_email
    assert user.password == original_password
    assert user.check_password("ignored-password-value") is False
    assert user.is_active is True


@responses.activate
@pytest.mark.django_db
@pytest.mark.parametrize(
    "new_username, expect_valid, expect_username",  # noqa: PT006
    [
        [f"{USERNAME}-1", True, f"{USERNAME}-1"],  # noqa: PT007
        [" My-Üsérname 1 ", True, "My-Üsérname 1"],  # noqa: PT007
        ["my@username", False, None],  # noqa: PT007
        ["my>username>1", False, None],  # noqa: PT007
    ],
)
def test_username_validation(  # noqa: PLR0913
    user, valid_address_dict, new_username, expect_valid, expect_username, settings
):
    """
    UserSerializer should raise a validation error if the given username has invalid characters.
    The validated username should have whitespace trimmed.
    """
    responses.add(
        responses.POST,
        settings.OPENEDX_API_BASE_URL + OPENEDX_REGISTRATION_VALIDATION_PATH,
        json={"validation_decisions": {"username": "", "email": ""}},
        status=status.HTTP_200_OK,
    )
    serializer = UserSerializer(
        instance=user,
        data={"username": new_username, "legal_address": valid_address_dict},
        partial=True,
    )
    is_valid = serializer.is_valid()
    assert is_valid is expect_valid
    if expect_valid:
        assert serializer.validated_data["edx_username"] == expect_username


@responses.activate
def test_username_validation_connection_error(user, valid_address_dict):
    """
    UserSerializer should raise a validation error if the connection to Open edX fails.
    """
    # no responses registered triggers a connection error
    serializer = UserSerializer(
        instance=user,
        data={"username": "unique-username", "legal_address": valid_address_dict},
        partial=True,
    )
    assert serializer.is_valid() is False
    assert serializer.errors == {
        "non_field_errors": ["Unable to register at this time, please try again later"]
    }


@responses.activate
def test_username_validation_server_error(user, settings, valid_address_dict):
    """
    UserSerializer should raise a validation error if Open edX returns a server error.
    """
    responses.add(
        responses.POST,
        settings.OPENEDX_API_BASE_URL + OPENEDX_REGISTRATION_VALIDATION_PATH,
        json={},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )

    serializer = UserSerializer(
        instance=user,
        data={"username": "unique-username", "legal_address": valid_address_dict},
        partial=True,
    )
    assert serializer.is_valid() is False
    assert serializer.errors == {
        "non_field_errors": ["Unable to register at this time, please try again later"]
    }


@pytest.mark.parametrize("invalid_profile", [True, False])
def test_update_user_serializer_with_profile(
    settings, user, valid_address_dict, user_profile_dict, invalid_profile
):
    """Tests that the UserSerializers works right with a supplied UserProfile"""

    if invalid_profile:
        user_profile_dict["year_of_birth"] = None

    serializer = UserSerializer(
        instance=user,
        data={
            "password": "ignored-password-value",
            "legal_address": valid_address_dict,
            "user_profile": user_profile_dict,
        },
        partial=True,
    )

    if invalid_profile:
        assert not serializer.is_valid()
    else:
        assert serializer.is_valid()
        serializer.save()
        assert isinstance(user.legal_address, LegalAddress)


@pytest.mark.parametrize("test_incomplete_addl_fields", [0, 1, 2])
def test_update_user_serializer_sets_addl_field_flag(
    settings, user, valid_address_dict, user_profile_dict, test_incomplete_addl_fields
):
    """Tests that the UserSerializers works right with a supplied UserProfile"""

    if test_incomplete_addl_fields >= 1:
        user_profile_dict["highest_education"] = HIGHEST_EDUCATION_CHOICES[1][0]

    if test_incomplete_addl_fields == 2:
        user_profile_dict["type_is_student"] = True

    serializer = UserSerializer(
        instance=user,
        data={
            "password": "ignored-password-value",
            "legal_address": valid_address_dict,
            "user_profile": user_profile_dict,
        },
        partial=True,
    )

    assert serializer.is_valid()
    serializer.save()

    user.refresh_from_db()

    if test_incomplete_addl_fields > 1:
        assert user.user_profile.addl_field_flag == True  # noqa: E712
    else:
        assert user.user_profile.addl_field_flag == False  # noqa: E712
