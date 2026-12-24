"""Tests for the create_completed_program_enrollments management command."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from courses.constants import (
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.management.commands.create_completed_program_enrollments import (
    RESULT_ENROLLED_BY_CASCADE,
    RESULT_ENROLLED_CERTIFIED,
    RESULT_WOULD_ENROLL,
)
from courses.models import (
    ProgramCertificate,
    ProgramEnrollment,
    ProgramEnrollmentAudit,
)
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]

COMMAND = "create_completed_program_enrollments"


@pytest.fixture(autouse=True)
def mock_external_calls(mocker):
    """Stub out the calls certificate issuance makes to other services."""
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("courses.api.create_verifiable_credential")
    mocker.patch("courses.signals.hubspot_tasks")


def _pass_course(user, course):
    """
    Give the user a verified enrollment and a certificate in a new run of the
    course. on_commit callbacks don't run in tests, so, as for a certificate
    imported from edX.org, the course certificate hook never sees it.
    """
    run = CourseRunFactory.create(course=course)
    CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    CourseRunCertificateFactory.create(user=user, course_run=run)


def _program(num_courses=1, **kwargs):
    """Return a program and its required courses."""
    program = ProgramFactory.create(**kwargs)
    courses = CourseFactory.create_batch(num_courses)
    for course in courses:
        program.add_requirement(course)
    return program, courses


def _run(*args):
    out = StringIO()
    call_command(COMMAND, *args, stdout=out, stderr=out)
    return out.getvalue()


def _state():
    """Everything the command can write."""
    return (
        sorted(
            ProgramEnrollment.all_objects.values_list(
                "user_id", "program_id", "enrollment_mode", "active", "change_status"
            )
        ),
        sorted(ProgramCertificate.all_objects.values_list("user_id", "program_id")),
        ProgramEnrollmentAudit.objects.count(),
    )


def test_requires_a_filter():
    """The command refuses to run against every learner and program."""
    with pytest.raises(CommandError, match="at least one --user or --program"):
        call_command(COMMAND)
    with pytest.raises(CommandError, match="at least one --user or --program"):
        call_command(COMMAND, "--dry-run")


def test_unknown_user_or_program():
    """An unknown user or program stops the command before it changes anything."""
    program, _ = _program()
    with pytest.raises(CommandError, match="Could not find a user"):
        call_command(COMMAND, "--user", "nobody@example.com")
    with pytest.raises(CommandError, match="program-v1:NO\\+SUCH"):
        call_command(
            COMMAND, "--program", program.readable_id, "--program", "program-v1:NO+SUCH"
        )


def test_program_enrolls_and_certifies_completed_learners():
    """Each learner who completed the program gets an audit enrollment and a certificate."""
    program, (course,) = _program()
    completed = UserFactory.create_batch(2)
    for user in completed:
        _pass_course(user, course)

    output = _run("--program", program.readable_id)

    for user in completed:
        enrollment = ProgramEnrollment.objects.get(user=user, program=program)
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert ProgramCertificate.objects.filter(user=user, program=program).exists()
        assert (
            f"{user.email} | {program.readable_id}: {RESULT_ENROLLED_CERTIFIED}"
            in output
        )
    assert f"2  {RESULT_ENROLLED_CERTIFIED}" in output


def test_dry_run_writes_nothing_and_reports_each_learner():
    """--dry-run reports who would be enrolled, who is skipped and why, and counts."""
    program, (first_course, second_course) = _program(num_courses=2)
    completed, partway, enrolled, unenrolled = UserFactory.create_batch(4)
    for user in (completed, enrolled, unenrolled):
        _pass_course(user, first_course)
        _pass_course(user, second_course)
    _pass_course(partway, first_course)
    ProgramEnrollmentFactory.create(
        user=enrolled, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    ProgramEnrollmentFactory.create(
        user=unenrolled,
        program=program,
        active=False,
        change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
    )
    before = _state()

    output = _run("--program", program.readable_id, "--dry-run")

    assert _state() == before
    prefix = f" | {program.readable_id}: "
    assert f"{completed.email}{prefix}{RESULT_WOULD_ENROLL}" in output
    assert f"{partway.email}{prefix}has not completed the program" in output
    for user in (enrolled, unenrolled):
        assert f"{user.email}{prefix}already has a program enrollment" in output
    assert "Dry run, nothing was changed:" in output
    assert f"1  {RESULT_WOULD_ENROLL}" in output
    assert "1  has not completed the program" in output
    assert "2  already has a program enrollment (active or inactive)" in output


def test_running_twice_changes_nothing():
    """A second run finds the enrollments the first one made and leaves them."""
    program, (course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(
        program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )

    _run("--program", program.readable_id)
    after_first_run = _state()
    output = _run("--program", program.readable_id)

    assert _state() == after_first_run
    assert f"{user.email} | {program.readable_id}: already has a program" in output
    assert RESULT_ENROLLED_CERTIFIED not in output


def test_existing_enrollments_are_left_alone():
    """An inactive enrollment stays inactive, and an enrollment's mode is kept."""
    program, (course,) = _program()
    unenrolled, upgraded = UserFactory.create_batch(2)
    for user in (unenrolled, upgraded):
        _pass_course(user, course)
    ProgramEnrollmentFactory.create(
        user=unenrolled,
        program=program,
        active=False,
        change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
    )
    ProgramEnrollmentFactory.create(
        user=upgraded, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    before = _state()

    _run("--program", program.readable_id)

    assert _state() == before


def test_user_checks_every_program_they_have_progress_in():
    """--user alone covers the learner's programs, and the programs that require them."""
    complete_program, (course,) = _program()
    incomplete_program, _ = _program(num_courses=2)
    incomplete_program.add_requirement(course)
    unrelated_program, _ = _program()
    user, other_user = UserFactory.create_batch(2)
    _pass_course(user, course)
    _pass_course(other_user, course)

    output = _run("--user", user.email)

    assert list(ProgramEnrollment.all_objects.values_list("user_id", "program_id")) == [
        (user.id, complete_program.id)
    ]
    assert f"{incomplete_program.readable_id}: has not completed" in output
    assert unrelated_program.readable_id not in output
    assert other_user.email not in output


@pytest.mark.parametrize("lookup", ["id", "email", "username"])
def test_user_and_program_filters_combine(lookup):
    """--user with --program checks only those learners in only those programs."""
    program, (course,) = _program()
    other_program, _ = _program()
    other_program.add_requirement(course)
    user, other_user = UserFactory.create_batch(2)
    _pass_course(user, course)
    _pass_course(other_user, course)

    _run("--user", str(getattr(user, lookup)), "--program", program.readable_id)

    assert list(ProgramEnrollment.all_objects.values_list("user_id", "program_id")) == [
        (user.id, program.id)
    ]


@pytest.mark.parametrize(
    ("program_kwargs", "reason"),
    [
        ({"live": False}, "the program is not live"),
        ({"b2b_only": True}, "the program is B2B only"),
        ({"certificates_disabled": True}, "certificates are disabled"),
    ],
)
def test_ineligible_program_is_reported_once(program_kwargs, reason):
    """A program that takes no completion enrollments is skipped without checking learners."""
    program, (course,) = _program(**program_kwargs)
    user = UserFactory.create()
    _pass_course(user, course)

    output = _run("--program", program.readable_id)

    assert f"{program.readable_id}: skipped, {reason}" in output
    assert user.email not in output
    assert not ProgramEnrollment.all_objects.exists()


def test_parent_program_completed_by_a_required_programs_certificate(mocker):
    """
    Issuing a required program's certificate completes the program that
    requires it, and the command reports that enrollment as its own.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    # From here on, run on_commit callbacks at once, as the command does when
    # it isn't inside a test transaction.
    mocker.patch(
        "courses.signals.transaction.on_commit",
        side_effect=lambda callback, **_: callback(),
    )

    output = _run("--program", parent.readable_id, "--program", child.readable_id)

    for program in (child, parent):
        assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
        assert ProgramCertificate.objects.filter(user=user, program=program).exists()
    assert f"{user.email} | {child.readable_id}: {RESULT_ENROLLED_CERTIFIED}" in output
    assert (
        f"{user.email} | {parent.readable_id}: {RESULT_ENROLLED_BY_CASCADE}" in output
    )
