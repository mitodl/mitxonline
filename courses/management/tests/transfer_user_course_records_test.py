"""Tests for transfer_user_course_records command."""

import pytest
from django.core.management import call_command

from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.factories import ProgramEnrollmentFactory, ProgramFactory
from courses.models import PaidProgram, ProgramEnrollment
from ecommerce.factories import make_purchase
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]


def _transfer(source_user, destination_user):
    call_command(
        "transfer_user_course_records",
        from_email=source_user.email,
        to_email=destination_user.email,
    )


@pytest.mark.parametrize(
    ("source_mode", "destination_mode", "expected_mode"),
    [
        (
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            EDX_ENROLLMENT_AUDIT_MODE,
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
        ),
        (
            EDX_ENROLLMENT_AUDIT_MODE,
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
        ),
        (
            EDX_ENROLLMENT_AUDIT_MODE,
            EDX_ENROLLMENT_AUDIT_MODE,
            EDX_ENROLLMENT_AUDIT_MODE,
        ),
        (
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            "verified",
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
        ),
    ],
)
def test_merge_program_enrollment_mode(source_mode, destination_mode, expected_mode):
    """Merging program enrollments keeps the upgraded mode from either account."""
    source_user, destination_user = UserFactory.create_batch(2)
    program = ProgramFactory.create()
    ProgramEnrollmentFactory.create(
        user=source_user, program=program, enrollment_mode=source_mode
    )
    destination_enrollment = ProgramEnrollmentFactory.create(
        user=destination_user, program=program, enrollment_mode=destination_mode
    )

    _transfer(source_user, destination_user)

    destination_enrollment.refresh_from_db()
    assert destination_enrollment.enrollment_mode == expected_mode
    assert not ProgramEnrollment.all_objects.filter(user=source_user).exists()


def test_transfer_program_purchase(user):
    """An upgraded program enrollment moves with its order and PaidProgram."""
    destination_user = UserFactory.create()
    program = ProgramFactory.create()
    enrollment = ProgramEnrollmentFactory.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    line = make_purchase(user, program, 100)
    paid_program = PaidProgram.objects.create(
        user=user, program=program, order=line.order
    )

    _transfer(user, destination_user)

    enrollment.refresh_from_db()
    line.order.refresh_from_db()
    paid_program.refresh_from_db()
    assert enrollment.user == destination_user
    assert enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE
    assert line.order.purchaser == destination_user
    assert paid_program.user == destination_user
