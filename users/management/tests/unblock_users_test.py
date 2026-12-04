"""retire user test"""

import hashlib
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import TestCase

from users.factories import UserFactory
from users.management.commands import retire_users, unblock_users
from users.models import BlockList

User = get_user_model()


class TestUnblockUsers(TestCase):
    """
    Tests unblock users management command.
    """

    def setUp(self):
        super().setUp()
        self.RETIRE_USER_COMMAND = retire_users.Command()
        self.UNBLOCK_USER_COMMAND = unblock_users.Command()

    @patch("users.retirement.update_edx_user_email")
    @patch("users.retirement.bulk_retire_edx_users")
    @pytest.mark.django_db
    def test_user_unblocking_with_email(self, mocked_bulk_retire_edx_users, _):  # noqa: PT019
        """Test unblock_users command success with user email"""
        test_email = "test@email.com"

        user = UserFactory.create(email=test_email, is_active=True)
        email = user.email
        hashed_email = hashlib.md5(email.lower().encode("utf-8")).hexdigest()  # noqa: S324
        assert user.is_active is True
        assert "retired_email" not in user.email
        assert BlockList.objects.all().count() == 0

        mocked_bulk_retire_edx_users.return_value = {
            "successful_user_retirements": [user.edx_username]
        }
        self.RETIRE_USER_COMMAND.handle(
            "retire_users", users=[test_email], block_users=True
        )

        user.refresh_from_db()
        assert user.is_active is False
        assert "retired_email" in user.email
        assert BlockList.objects.all().count() == 1
        assert BlockList.objects.filter(hashed_email=hashed_email).count() == 1

        # Now we need to unblock the user from block list.
        self.UNBLOCK_USER_COMMAND.handle("unblock_users", users=[test_email])
        assert BlockList.objects.all().count() == 0
        assert BlockList.objects.filter(hashed_email=hashed_email).count() == 0

    @patch("users.retirement.update_edx_user_email")
    @patch("users.retirement.bulk_retire_edx_users")
    @pytest.mark.django_db
    def test_multiple_success_unblocking_user(
        self,
        mocked_bulk_retire_edx_users,
        _,  # noqa: PT019
    ):
        """Test unblock_users command unblocking emails success with more than one user"""
        test_user_emails = ["foo@email.com", "bar@email.com", "baz@email.com"]
        test_usernames = ["foo", "bar", "baz"]
        mocked_bulk_retire_edx_users.return_value = {
            "successful_user_retirements": test_usernames
        }

        for email, username in zip(test_user_emails, test_usernames):
            user = UserFactory.create(
                email=email, openedx_user__edx_username=username, is_active=True
            )

            assert user.is_active is True
            assert "retired_email" not in user.email
            assert BlockList.objects.all().count() == 0

        self.RETIRE_USER_COMMAND.handle(
            "retire_users", users=test_user_emails, block_users=True
        )
        assert BlockList.objects.all().count() == 3

        # Now we need to unblock the user from block list.
        self.UNBLOCK_USER_COMMAND.handle("unblock_users", users=test_user_emails)
        assert BlockList.objects.all().count() == 0

    @pytest.mark.django_db
    def test_user_unblocking_with_invalid_email(self):
        """Test unblock_users command system exit if not provided a valid email address"""
        test_email = "test.com"
        with self.assertRaises(SystemExit):  # noqa: PT027
            self.UNBLOCK_USER_COMMAND.handle("unblock_users", users=[test_email])

    @pytest.mark.django_db
    def test_user_unblocking_with_no_users(self):
        """Test unblock_users command system exit if not any users provided"""
        with self.assertRaises(SystemExit):  # noqa: PT027
            self.UNBLOCK_USER_COMMAND.handle("unblock_users", users=[])
