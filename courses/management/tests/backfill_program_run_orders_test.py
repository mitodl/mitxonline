"""Tests for the backfill_program_run_orders command."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.factories import (
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.models import PaidCourseRun, PaidProgram
from ecommerce.factories import OrderFactory
from ecommerce.models import Order, OrderStatus
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE

pytestmark = [pytest.mark.django_db]

MODULE = "courses.management.commands.backfill_program_run_orders"


def _purchased_program_learner(program):
    """Make a learner with an upgraded enrollment and a fulfilled program order."""
    enrollment = ProgramEnrollmentFactory.create(
        program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    PaidProgram.objects.create(
        user=enrollment.user,
        program=program,
        order=OrderFactory.create(
            purchaser=enrollment.user, state=OrderStatus.FULFILLED
        ),
    )
    return enrollment.user


def _run(*, commit):
    out = StringIO()
    call_command("backfill_program_run_orders", commit=commit, stdout=out)
    return out.getvalue()


def test_backfill_program_run_orders(mocker):
    """Only unordered verified enrollments from a program purchase get orders."""
    mock_create = mocker.patch(f"{MODULE}.create_verified_program_course_run_order")
    program = ProgramFactory.create()
    run = CourseRunFactory.create()
    program.add_requirement(run.course)
    other_run = CourseRunFactory.create()

    user = _purchased_program_learner(program)
    target = CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    # Audit enrollment, run outside the program, and an existing order: skipped
    audit_run = CourseRunFactory.create()
    program.add_requirement(audit_run.course)
    CourseRunEnrollmentFactory.create(
        user=user, run=audit_run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    CourseRunEnrollmentFactory.create(
        user=user, run=other_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    ordered_run = CourseRunFactory.create()
    program.add_requirement(ordered_run.course)
    CourseRunEnrollmentFactory.create(
        user=user, run=ordered_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    PaidCourseRun.objects.create(
        user=user,
        course_run=ordered_run,
        order=OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED),
    )

    # A verified enrollment for a learner who never bought the program: skipped
    CourseRunEnrollmentFactory.create(
        run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    assert "1 enrollments need orders" in _run(commit=False)
    mock_create.assert_not_called()

    assert "Created 1 orders, 0 skipped, 0 failed" in _run(commit=True)
    mock_create.assert_called_once_with(target.user, run, program, order_only=True)


def test_backfill_program_run_orders_reports_failures(mocker):
    """A run that can't be ordered is reported, doesn't stop the rest, and fails the command."""
    mocker.patch(
        f"{MODULE}.create_verified_program_course_run_order",
        side_effect=ValueError("no product"),
    )
    program = ProgramFactory.create()
    run = CourseRunFactory.create()
    program.add_requirement(run.course)
    user = _purchased_program_learner(program)
    CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    out = StringIO()
    with pytest.raises(CommandError, match="1 orders could not be created"):
        call_command("backfill_program_run_orders", commit=True, stdout=out)
    assert "Created 0 orders, 0 skipped, 1 failed" in out.getvalue()


@pytest.mark.parametrize(
    "change", ["fulfilled_order", "deactivated", "refunded_program"]
)
def test_backfill_program_run_orders_rechecks_before_creating(mocker, change):
    """An enrollment that stops needing an order after the scan is skipped."""
    mock_create = mocker.patch(f"{MODULE}.create_verified_program_course_run_order")
    program = ProgramFactory.create()
    run = CourseRunFactory.create()
    program.add_requirement(run.course)
    user = _purchased_program_learner(program)
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    # Stand in for an overlapping run that changes things after the scan
    mocker.patch(
        f"{MODULE}.get_unordered_program_run_enrollments",
        return_value=[(enrollment, program)],
    )
    if change == "fulfilled_order":
        PaidCourseRun.objects.create(
            user=user,
            course_run=run,
            order=OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED),
        )
    elif change == "refunded_program":
        Order.objects.filter(paid_programs__user=user).update(
            state=OrderStatus.REFUNDED
        )
    else:
        enrollment.active = False
        enrollment.save()

    assert "Created 0 orders, 1 skipped, 0 failed" in _run(commit=True)
    mock_create.assert_not_called()
