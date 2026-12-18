"""Tests of what reaches Mailgun when email goes through Anymail's real backend"""

import re
from urllib.parse import parse_qs

import pytest
import responses
from django.core import mail
from mitol.mail.api import get_message_sender

from b2b.mail import (
    ENROLLMENT_CODE_ASSINGMENT_TAG,
    EnrollmentCodeAssignmentMessage,
    send_email_helper,
)
from mail.api import EmailMetadata, build_message
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]

MAILGUN_BACKEND = "anymail.backends.mailgun.EmailBackend"
MESSAGES_URL = "https://api.mailgun.net/v3/mail.example.com/messages"
CODE_EMAIL_ARGS = ("CODE1", "https://learn.example.com/CODE1", "Org", "Contract")


@pytest.fixture(autouse=True)
def mailgun_settings(settings):
    """Send through Mailgun, as production does"""
    settings.MITOL_MAIL_CONNECTION_BACKEND = MAILGUN_BACKEND
    settings.ANYMAIL = {
        "MAILGUN_API_KEY": "test-key",
        "MAILGUN_SENDER_DOMAIN": "mail.example.com",
    }
    settings.MITOL_MAIL_FROM_EMAIL = "MIT Learn <learn@mail.example.com>"
    settings.MITOL_MAIL_REPLY_TO_ADDRESS = "MIT Learn Support <support@example.com>"
    settings.MITOL_MAIL_RECIPIENT_OVERRIDE = None


@pytest.fixture
def mailgun():
    """Mailgun's send endpoint, accepting every message"""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        # premailer fetches the email templates' stylesheet to inline it
        mock.get(re.compile(r"https://fonts\.googleapis\.com/.*"), body="")
        yield mock.post(
            MESSAGES_URL,
            json={"id": "<abc.123@mail.example.com>", "message": "Queued. Thank you."},
        )


def posted_fields(mailgun):
    """The form fields of the one request made to Mailgun"""
    (call,) = mailgun.calls
    return parse_qs(call.request.body, keep_blank_values=True)


def test_enrollment_code_email(mailgun):
    """The message is tagged, and Mailgun's id comes back to match its webhooks to"""
    message_id = send_email_helper("learner@example.com", *CODE_EMAIL_ARGS)

    assert message_id == "abc.123@mail.example.com"
    fields = posted_fields(mailgun)
    assert "CODE1" in fields.pop("html")[0]
    assert "CODE1" in fields.pop("text")[0]
    assert fields.pop("subject")[0]
    assert fields == {
        "from": ["MIT Learn <learn@mail.example.com>"],
        "to": ["learner@example.com"],
        "h:Reply-To": ["MIT Learn Support <support@example.com>"],
        "h:X-Mailgun-Tag": [ENROLLMENT_CODE_ASSINGMENT_TAG],
    }


def test_enrollment_code_email_quoted_address(mailgun):
    """Anymail may normalize the address, and Mailgun's id still comes back"""
    message_id = send_email_helper('"john.doe"@example.com', *CODE_EMAIL_ARGS)

    assert message_id == "abc.123@mail.example.com"
    assert posted_fields(mailgun)["to"] == ["john.doe@example.com"]


def test_enrollment_code_email_rejected(mailgun):
    """A message Mailgun rejects isn't reported as sent"""
    mailgun.status = 400

    assert send_email_helper("learner@example.com", *CODE_EMAIL_ARGS) is None
    assert mailgun.call_count == 1


@pytest.mark.parametrize(
    ("email", "expected_to"),
    [
        ("x@müller.de", "x@xn--mller-kva.de"),
        # IDNA 2003 turned this into strasse.de, which is another domain.
        ("x@straße.de", "x@xn--strae-oqa.de"),
    ],
)
def test_non_ascii_domain(mailgun, email, expected_to):
    """A non-ASCII recipient domain is encoded with IDNA 2008"""
    assert send_email_helper(email, *CODE_EMAIL_ARGS) == "abc.123@mail.example.com"
    assert posted_fields(mailgun)["to"] == [expected_to]


@pytest.mark.parametrize(
    ("name", "expected_to"),
    [
        ("Ada Lovelace", "Ada Lovelace <ada@example.com>"),
        ("Lovelace, Ada", '"Lovelace, Ada" <ada@example.com>'),
        ("Zoë Müller", "=?utf-8?b?Wm/DqyBNw7xsbGVy?= <ada@example.com>"),
        # Long enough for email header folding, which would add a line break.
        (
            f"Ada {'Lovelace ' * 12}King",
            f"Ada {'Lovelace ' * 12}King <ada@example.com>",
        ),
    ],
)
def test_learner_name_in_recipient(mailgun, name, expected_to):
    """A learner's display name is sent in a form Mailgun accepts"""
    user = UserFactory.create(name=name, email="ada@example.com")

    with get_message_sender(EnrollmentCodeAssignmentMessage) as sender:
        sender.build_message(user, {}).send()

    assert posted_fields(mailgun)["to"] == [expected_to]


def test_metadata(mailgun, mocker):
    """build_message's tags and user variables are sent as Mailgun's own fields"""
    mocker.patch(
        "mail.api.render_email_templates",
        return_value=("subject", "body", "<p>body</p>"),
    )

    build_message(
        mail.get_connection(MAILGUN_BACKEND),
        "my_template",
        "learner@example.com",
        {},
        metadata=EmailMetadata(tags=["t1", "t2"], user_variables={"k1": "v1"}),
    ).send()

    fields = posted_fields(mailgun)
    assert fields["o:tag"] == ["t1", "t2"]
    assert fields["v:k1"] == ["v1"]
