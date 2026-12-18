"""Tests for user retirement"""

import pytest
from django.urls import reverse

from users.factories import UserFactory
from users.models import BlockList
from users.retirement import (
    UserRetirementError,
    get_retired_email,
    is_retired_email,
    retire_user,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def mock_edx(mocker):
    """Stub out both edX calls; the retire call succeeds for whatever username it gets"""
    calls = []

    def _update_email(user):
        calls.append(("update_email", user.email))

    def _retire(username):
        calls.append(("retire", username))
        return {"successful_user_retirements": [username]}

    update_email = mocker.patch(
        "users.retirement.update_edx_user_email", side_effect=_update_email
    )
    retire = mocker.patch("users.retirement.bulk_retire_edx_users", side_effect=_retire)
    return update_email, retire, calls


def test_retire_user_changes_email_on_edx_before_retiring(mock_edx):
    """The retired email must reach edX before edX retirement is requested"""
    _, _, calls = mock_edx
    user = UserFactory.create(email="learner@example.com", is_active=True)

    original_email = retire_user(user)

    user.refresh_from_db()
    assert original_email == "learner@example.com"
    assert user.email == get_retired_email("learner@example.com")
    assert is_retired_email(user.email)
    assert user.is_active is False
    assert user.has_usable_password() is False
    assert calls == [("update_email", user.email), ("retire", user.edx_username)]
    assert BlockList.objects.count() == 0


def test_retire_user_frees_email_for_new_account(mock_edx):
    """A new account can take the retired user's original email and email-shaped username"""
    user = UserFactory.create(email="learner@example.com", is_active=True)
    retire_user(user)

    user.refresh_from_db()
    assert user.username == user.email
    new_user = UserFactory.create(email="learner@example.com")
    assert new_user.username == "learner@example.com"


def test_retire_user_keeps_non_email_username(mock_edx):
    """A username that isn't the email is left alone"""
    user = UserFactory.create(
        email="learner@example.com", username="learner", is_active=True
    )
    retire_user(user)

    user.refresh_from_db()
    assert user.username == "learner"


def test_retire_user_block_email(mock_edx):
    """block_email adds the original email to the blocklist"""
    user = UserFactory.create(email="learner@example.com", is_active=True)
    retire_user(user, block_email=True)
    assert BlockList.objects.count() == 1


def test_retire_user_skip_edx(mock_edx):
    """retire_on_edx=False doesn't touch edX"""
    update_email, retire, _ = mock_edx
    user = UserFactory.create(is_active=True)

    retire_user(user, retire_on_edx=False)

    user.refresh_from_db()
    assert user.is_active is False
    assert is_retired_email(user.email)
    update_email.assert_not_called()
    retire.assert_not_called()


def test_retire_user_already_inactive(mock_edx):
    """An inactive user isn't retired again"""
    update_email, retire, _ = mock_edx
    user = UserFactory.create(is_active=False)
    email = user.email

    with pytest.raises(UserRetirementError):
        retire_user(user)

    user.refresh_from_db()
    assert user.email == email
    update_email.assert_not_called()
    retire.assert_not_called()


def test_retire_user_edx_email_update_fails(mock_edx):
    """If edX doesn't take the new email, the local email is restored and edX isn't retired"""
    update_email, retire, _ = mock_edx
    update_email.side_effect = Exception("boom")
    user = UserFactory.create(email="learner@example.com", is_active=True)

    with pytest.raises(UserRetirementError):
        retire_user(user)

    user.refresh_from_db()
    assert user.email == "learner@example.com"
    assert user.username == "learner@example.com"
    assert user.is_active is True
    retire.assert_not_called()


def test_retire_user_edx_retirement_fails_then_retry(mock_edx):
    """
    If edX refuses the retirement, the user stays active with the retired email,
    and a retry skips straight to the retirement request.
    """
    update_email, retire, _ = mock_edx
    retire.side_effect = None
    retire.return_value = {"successful_user_retirements": []}
    user = UserFactory.create(email="learner@example.com", is_active=True)

    with pytest.raises(UserRetirementError):
        retire_user(user)

    user.refresh_from_db()
    assert user.is_active is True
    assert user.email == get_retired_email("learner@example.com")
    assert update_email.call_count == 1

    retire.return_value = {"successful_user_retirements": [user.edx_username]}
    retire_user(user)

    user.refresh_from_db()
    assert user.is_active is False
    assert user.email == get_retired_email("learner@example.com")
    assert update_email.call_count == 1
    assert retire.call_count == 2


def _retire_url(user):
    return reverse("admin:users_user_retire", args=[user.pk])


def test_admin_retire_button_shown_for_active_users(admin_client):
    """The change page shows the Retire User button only for active users"""
    active = UserFactory.create(is_active=True)
    inactive = UserFactory.create(is_active=False)

    resp = admin_client.get(reverse("admin:users_user_change", args=[active.pk]))
    assert b"retire_user_link" in resp.content

    resp = admin_client.get(reverse("admin:users_user_change", args=[inactive.pk]))
    assert b"retire_user_link" not in resp.content


def test_admin_retire_confirmation_page(admin_client, mock_edx):
    """GET shows a confirmation page and doesn't retire anyone"""
    update_email, retire, _ = mock_edx
    user = UserFactory.create(is_active=True)

    resp = admin_client.get(_retire_url(user))

    assert resp.status_code == 200
    assert b"Yes, retire this user" in resp.content
    user.refresh_from_db()
    assert user.is_active is True
    update_email.assert_not_called()
    retire.assert_not_called()


def test_admin_retire_post(admin_client, mock_edx):
    """POST retires the user and redirects back to the change page"""
    user = UserFactory.create(email="learner@example.com", is_active=True)

    resp = admin_client.post(_retire_url(user), {"block_email": "1"})

    assert resp.status_code == 302
    assert resp.url == reverse("admin:users_user_change", args=[user.pk])
    user.refresh_from_db()
    assert user.is_active is False
    assert is_retired_email(user.email)
    assert BlockList.objects.count() == 1


def test_admin_retire_post_skip_edx(admin_client, mock_edx):
    """skip_edx retires the user without calling edX"""
    update_email, retire, _ = mock_edx
    user = UserFactory.create(is_active=True)

    admin_client.post(_retire_url(user), {"skip_edx": "1"})

    user.refresh_from_db()
    assert user.is_active is False
    update_email.assert_not_called()
    retire.assert_not_called()


def test_admin_retire_requires_change_permission(client, mock_edx):
    """Staff without change permission on users can't retire anyone"""
    staff = UserFactory.create(is_staff=True)
    user = UserFactory.create(is_active=True)
    client.force_login(staff)

    resp = client.post(_retire_url(user))

    assert resp.status_code == 403
    user.refresh_from_db()
    assert user.is_active is True
