"""Tests for the backfill_b2b_program_enrollments command."""

import io

import pytest
from django.core.management import call_command

from b2b.constants import CONTRACT_MEMBERSHIP_MANAGED
from b2b.factories import ContractPageFactory
from b2b.models import ContractProgramItem
from compliance.api import ExportComplianceResult
from compliance.models import ExportComplianceDecision
from courses.factories import (
    CourseFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    ProgramFactory,
)
from courses.models import ProgramEnrollment
from main import features

pytestmark = [pytest.mark.django_db]

COMMAND = "backfill_b2b_program_enrollments"


def _setup_b2b_enrollment(*, add_course_to_program=True, link_contract_program=True):
    """Create a user enrolled in a B2B course run, plus a contract program.

    Returns (enrollment, program).
    """

    contract = ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
    )
    program = ProgramFactory.create()
    course = CourseFactory.create()

    if add_course_to_program:
        program.add_requirement(course)

    if link_contract_program:
        ContractProgramItem.objects.create(
            contract=contract, program=program, sort_order=0
        )

    run = CourseRunFactory.create(course=course, b2b_contracts=[contract])
    enrollment = CourseRunEnrollmentFactory.create(run=run, b2b_contract=contract)

    return enrollment, program


def test_backfill_creates_missing_program_enrollment():
    """An unambiguous B2B enrollment should get a ProgramEnrollment on commit."""

    enrollment, program = _setup_b2b_enrollment()

    call_command(COMMAND, "--commit")

    assert ProgramEnrollment.objects.filter(
        user=enrollment.user, program=program
    ).exists()


def test_backfill_dry_run_creates_nothing():
    """Without --commit, no ProgramEnrollment should be created."""

    enrollment, program = _setup_b2b_enrollment()

    call_command(COMMAND)

    assert not ProgramEnrollment.objects.filter(
        user=enrollment.user, program=program
    ).exists()


def test_backfill_is_idempotent():
    """Running twice should not error or duplicate enrollments."""

    enrollment, program = _setup_b2b_enrollment()

    call_command(COMMAND, "--commit")
    call_command(COMMAND, "--commit")

    assert (
        ProgramEnrollment.all_objects.filter(
            user=enrollment.user, program=program
        ).count()
        == 1
    )


def test_backfill_skips_ambiguous_course():
    """A course in 2+ contract programs should be skipped, not enrolled."""

    contract = ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
    )
    course = CourseFactory.create()
    program_a = ProgramFactory.create()
    program_b = ProgramFactory.create()

    for program in (program_a, program_b):
        program.add_requirement(course)
        ContractProgramItem.objects.create(
            contract=contract, program=program, sort_order=0
        )

    run = CourseRunFactory.create(course=course, b2b_contracts=[contract])
    enrollment = CourseRunEnrollmentFactory.create(run=run, b2b_contract=contract)

    call_command(COMMAND, "--commit")

    assert not ProgramEnrollment.objects.filter(user=enrollment.user).exists()


def test_backfill_skips_course_not_in_any_program():
    """A B2B enrollment whose course maps to no contract program is skipped."""

    enrollment, _program = _setup_b2b_enrollment(link_contract_program=False)

    call_command(COMMAND, "--commit")

    assert not ProgramEnrollment.objects.filter(user=enrollment.user).exists()


def test_backfill_ignores_non_b2b_enrollments():
    """Enrollments without a B2B contract are untouched."""

    program = ProgramFactory.create()
    course = CourseFactory.create()
    program.add_requirement(course)
    run = CourseRunFactory.create(course=course)
    enrollment = CourseRunEnrollmentFactory.create(run=run)

    call_command(COMMAND, "--commit")

    assert not ProgramEnrollment.objects.filter(user=enrollment.user).exists()


def test_backfill_counts_each_program_enrollment_once():
    """Multiple runs mapping to one program collapse to a single enrollment.

    Regression: a user enrolled in several B2B course runs that all belong to
    the same program used to inflate the dry-run "Would create" count (one per
    run) even though a --commit run only ever creates a single ProgramEnrollment.
    The dry-run count must match what --commit actually creates.
    """

    contract = ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_MANAGED,
    )
    program = ProgramFactory.create()
    user = None

    for _ in range(3):
        course = CourseFactory.create()
        program.add_requirement(course)
        ContractProgramItem.objects.get_or_create(
            contract=contract, program=program, defaults={"sort_order": 0}
        )
        run = CourseRunFactory.create(course=course, b2b_contracts=[contract])
        # Reuse the same user across all three runs.
        enrollment = CourseRunEnrollmentFactory.create(
            run=run, b2b_contract=contract, **({"user": user} if user else {})
        )
        user = enrollment.user

    # Dry run: reports a single planned enrollment, not one per course run.
    out = io.StringIO()
    call_command(COMMAND, stdout=out)
    assert "Would create 1 program enrollment(s)." in out.getvalue()
    assert not ProgramEnrollment.objects.filter(user=user, program=program).exists()

    # Commit: creates exactly one ProgramEnrollment, matching the dry-run count.
    out = io.StringIO()
    call_command(COMMAND, "--commit", stdout=out)
    assert "Created 1 program enrollment(s)." in out.getvalue()
    assert ProgramEnrollment.all_objects.filter(user=user, program=program).count() == 1


def test_backfill_skips_export_compliance_check(settings, mocker):
    """The backfill enrolls a learner CyberSource would decline, without checking."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision=ExportComplianceDecision.DECLINED,
            reason_code="DECLINE",
            request_id="req-123",
            raw={},
        ),
    )
    enrollment, program = _setup_b2b_enrollment()

    call_command(COMMAND, "--commit")

    patched_verify.assert_not_called()
    assert ProgramEnrollment.objects.filter(
        user=enrollment.user, program=program
    ).exists()
