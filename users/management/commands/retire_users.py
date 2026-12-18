"""
Retire user(s) from MITx Online and user initiate retirement on edX
"""

import sys
from argparse import RawTextHelpFormatter

from django.core.management import BaseCommand

from users.api import fetch_users
from users.retirement import UserRetirementError, retire_user


class Command(BaseCommand):
    """
    Retire user from MITx Online
    """

    help = """
    Retire one or multiple users. Username or email can be used to identify a user.

    For single user use:\n
    `./manage.py retire_users --user=foo` or do \n
    `./manage.py retire_users -u foo` \n or do \n
    `./manage.py retire_users -u foo@email.com` \n or do \n

    For multiple users, add arg `--user` for each user i.e:\n
    `./manage.py retire_users --user=foo --user=bar --user=baz` or do \n
    `./manage.py retire_users --user=foo@email.com --user=bar@email.com --user=baz` or do \n
    `./manage.py retire_users -u foo -u bar -u baz`

    For blocking user(s) use --block option:\n
    `./manage.py retire_users --user=foo@email.com --block` or do \n
    `./manage.py retire_users -u foo@email.com -b` \n or do \n

    For retiring a user who doesn't have an edX account, use the `--no-edx` option to retire user anyway:\n
    ./manage.py retire_users --user=foo@email.com --no-edx \n
    """

    def create_parser(self, prog_name, subcommand):  # pylint: disable=arguments-differ
        """
        Create parser to add new line in help text.
        """
        parser = super().create_parser(prog_name, subcommand)
        parser.formatter_class = RawTextHelpFormatter
        return parser

    def add_arguments(self, parser):
        """Parse arguments"""

        # pylint: disable=expression-not-assigned
        parser.add_argument(
            "-u",
            "--user",
            action="append",
            default=[],
            dest="users",
            help="Single or multiple username(s) or email(s)",
        )

        parser.add_argument(
            "-b",
            "--block",
            action="store_true",
            dest="block_users",
            help="If provided, user's email will be hashed and added to the blocklist",
        )

        parser.add_argument(
            "-e",
            "--no-edx",
            action="store_true",
            dest="no_edx",
            help="If provided, user will be retired even if they do not have an edX account",
        )

    def handle(self, *args, **kwargs):  # noqa: ARG002
        users = kwargs.get("users", [])
        block_users = kwargs.get("block_users")
        no_edx = kwargs.get("no_edx", False)

        if not users:
            self.stderr.write(
                self.style.ERROR(
                    "No user(s) provided. Please provide user(s) using -u or --user."
                )
            )
            sys.exit(1)

        users = fetch_users(kwargs["users"])

        for user in users:
            self.stdout.write(f"Retiring user: {user}")
            try:
                original_email = retire_user(
                    user, block_email=block_users, retire_on_edx=not no_edx
                )
            except UserRetirementError as exc:
                self.stderr.write(self.style.ERROR(str(exc)))
                continue

            self.stdout.write(
                f"Email changed from {original_email} to {user.email} and password is not useable now"
            )
            self.stdout.write(
                self.style.SUCCESS(f"User: '{user}' is retired from MITx Online")
            )
