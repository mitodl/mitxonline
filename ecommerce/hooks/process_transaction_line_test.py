"""Tests for the order line hookimpls that create enrollments."""

import logging
from decimal import Decimal

import pytest

from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.factories import (
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from ecommerce.factories import make_purchase
from ecommerce.hooks.process_transaction_line import (
    _create_courserun_enrollment,
    _create_program_enrollment,
)
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("enrollment_created", [True, False])
def test_create_courserun_enrollment_logs_enrollment(
    mocker, caplog, user, enrollment_created
):
    """A created course run enrollment is logged with its order and edX result."""

    run = CourseRunFactory.create()
    line = make_purchase(user, run, Decimal("10.00"))
    enrollments = [CourseRunEnrollmentFactory.build()] if enrollment_created else []
    mocker.patch(
        "courses.api.create_run_enrollments",
        return_value=(enrollments, False),
    )

    with caplog.at_level(logging.INFO):
        _create_courserun_enrollment(line)

    expected = (
        f"Created course run enrollment: order={line.order.reference_number} "
        f"user={user.id} run={run.courseware_id} "
        f"mode={EDX_ENROLLMENT_VERIFIED_MODE} edx_enrolled=False"
    )
    assert (expected in caplog.text) is enrollment_created


@pytest.mark.parametrize("enrollment_created", [True, False])
def test_create_program_enrollment_logs_enrollment(
    mocker, caplog, user, enrollment_created
):
    """A created program enrollment is logged with the course runs it upgraded."""

    program = ProgramFactory.create()
    line = make_purchase(user, program, Decimal("10.00"))
    upgraded = CourseRunEnrollmentFactory.create()
    mocker.patch(
        "courses.api.create_program_enrollments",
        return_value=[ProgramEnrollmentFactory.build()] if enrollment_created else [],
    )
    mocker.patch(
        "courses.api.upgrade_audit_run_enrollments_for_program_purchase",
        return_value=[upgraded],
    )

    with caplog.at_level(logging.INFO):
        _create_program_enrollment(line)

    expected = (
        f"Created program enrollment: order={line.order.reference_number} "
        f"user={user.id} program={program.readable_id} "
        f"mode={PROGRAM_ENROLLMENT_UPGRADE_MODE} "
        f"upgraded_course_runs=['{upgraded.run.courseware_id}']"
    )
    assert (expected in caplog.text) is enrollment_created
