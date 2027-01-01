"""Tests for the create_completed_program_enrollments management command."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError

from courses.api import (
    ProgramCertificateResult,
    ProgramCertificateSkipReason,
    ProgramCompletionEnrollmentStatus,
    enroll_in_completed_program,
    generate_program_certificate,
    generate_program_certificate_with_result,
    get_program_completion_enrollment_status,
)
from courses.constants import (
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    CourseRunGradeFactory,
    ProgramCertificateFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.management.commands.create_completed_program_enrollments import (
    RESULT_CERTIFIED_BY_CASCADE,
    RESULT_ENROLLED_BY_CASCADE,
    RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE,
    RESULT_ENROLLED_BY_CASCADE_REVOKED,
    RESULT_ENROLLED_CERTIFIED,
    RESULT_ENROLLED_HAS_CERTIFICATE,
    RESULT_ENROLLED_NO_CERTIFICATE,
    RESULT_ENROLLED_REVOKED,
    RESULT_INACTIVE_USER,
    RESULT_WOULD_ENROLL,
    RESULT_WOULD_ENROLL_HAS_CERTIFICATE,
    RESULT_WOULD_ENROLL_NO_CERTIFICATE,
    RESULT_WOULD_ENROLL_REVOKED,
)
from courses.models import (
    EnrollmentMode,
    ProgramCertificate,
    ProgramEnrollment,
    ProgramEnrollmentAudit,
    ProgramRequirement,
    ProgramRequirementNodeType,
)
from courses.tasks import generate_program_certificates
from main import features
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]

COMMAND = "create_completed_program_enrollments"
MODULE = f"courses.management.commands.{COMMAND}"


@pytest.fixture(autouse=True)
def completion_enrollment_flag(settings):
    """Turn on the enrollments made when a required program's certificate is issued."""
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = True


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


def _run(*args, commit=True):
    out = StringIO()
    if commit:
        args = (*args, "--commit")
    call_command(COMMAND, *args, stdout=out, stderr=out)
    return out.getvalue()


def _run_cascades(mocker):
    """
    Run on_commit callbacks at once from here on, as they do for the command
    when it isn't inside a test transaction.
    """
    mocker.patch(
        "courses.signals.transaction.on_commit",
        side_effect=lambda callback, **_: callback(),
    )


def _line(user, program, result):
    """The whole line the command prints for a learner and program."""
    return f"{user.email} | {program.readable_id}: {result}"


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
        call_command(COMMAND, "--commit")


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
    assert "Nothing was changed" not in output


def test_dry_run_writes_nothing_and_reports_each_learner():
    """Without --commit, the command reports who would be enrolled, who is skipped and why, and counts."""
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

    output = _run("--program", program.readable_id, commit=False)

    assert _state() == before
    prefix = f" | {program.readable_id}: "
    assert f"{completed.email}{prefix}{RESULT_WOULD_ENROLL}" in output
    assert f"{partway.email}{prefix}has not completed the program" in output
    for user in (enrolled, unenrolled):
        assert f"{user.email}{prefix}already has a program enrollment" in output
    assert "Dry run:" in output.splitlines()
    assert output.endswith("Nothing was changed. Run again with --commit to apply.\n")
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


def test_programs_after_an_ineligible_one_are_processed():
    """An ineligible program doesn't stop the programs named after it."""
    ineligible, _ = _program(b2b_only=True)
    program, (course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)

    lines = _run(
        "--program", ineligible.readable_id, "--program", program.readable_id
    ).splitlines()

    assert lines[0] == f"{ineligible.readable_id}: skipped, the program is B2B only"
    assert lines[1] == _line(user, program, RESULT_ENROLLED_CERTIFIED)


@pytest.mark.parametrize("has_certificate", [True, False])
def test_user_filter_finds_a_program_requiring_a_retired_one(has_certificate):
    """
    --user finds a live program through progress in a retired program it
    requires. Only that program's certificate completes the requirement.
    """
    retired, (course,) = _program(live=False)
    parent = ProgramFactory.create()
    parent.add_program_requirement(retired)
    user = UserFactory.create()
    if has_certificate:
        ProgramCertificateFactory.create(user=user, program=retired)
    else:
        _pass_course(user, course)

    output = _run("--user", user.email)

    expected = (
        RESULT_ENROLLED_CERTIFIED
        if has_certificate
        else ProgramCompletionEnrollmentStatus.NOT_COMPLETE
    )
    assert _line(user, parent, expected) in output.splitlines()
    assert retired.readable_id not in output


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
    _run_cascades(mocker)

    output = _run("--program", parent.readable_id, "--program", child.readable_id)

    for program in (child, parent):
        assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
        assert ProgramCertificate.objects.filter(user=user, program=program).exists()
    assert f"{user.email} | {child.readable_id}: {RESULT_ENROLLED_CERTIFIED}" in output
    assert _line(user, parent, RESULT_ENROLLED_BY_CASCADE) in output.splitlines()


@pytest.mark.parametrize("filter_by", ["user", "program"])
def test_required_program_certificate_holder_is_found(filter_by):
    """
    A learner whose only progress is a certificate for a required program, such
    as one imported from edX.org, is still found by either filter alone.
    """
    child, _ = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    ProgramCertificateFactory.create(user=user, program=child)
    args = (
        ("--user", user.email)
        if filter_by == "user"
        else ("--program", parent.readable_id)
    )

    output = _run(*args)

    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert f"{user.email} | {parent.readable_id}: {RESULT_ENROLLED_CERTIFIED}" in output


def _patch_certificate_generation(mocker, failing_user, outcome):
    """Make certificate generation raise or return the outcome for one learner."""
    real_generate = generate_program_certificate_with_result

    def _generate(user_, program_):
        if user_ != failing_user:
            return real_generate(user_, program_)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mocker.patch(
        f"{MODULE}.generate_program_certificate_with_result",
        side_effect=_generate,
    )


def test_pair_that_raises_is_rolled_back(mocker):
    """
    A pair that raises leaves no enrollment behind, the other learners are
    still processed, and the command exits with an error.
    """
    program, (course,) = _program()
    failing_user, user = sorted(UserFactory.create_batch(2), key=lambda u: u.id)
    for learner in (failing_user, user):
        _pass_course(learner, course)
    _patch_certificate_generation(mocker, failing_user, RuntimeError("boom"))
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(
            COMMAND,
            "--program",
            program.readable_id,
            commit=True,
            stdout=out,
            stderr=out,
        )

    assert not ProgramEnrollment.all_objects.filter(user=failing_user).exists()
    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    assert f"{failing_user.email} | {program.readable_id}: failed" in out.getvalue()
    assert "1  failed" in out.getvalue()


def test_enrollment_is_kept_when_the_certificate_fails_to_save(mocker):
    """
    A certificate that can't be saved leaves the enrollment in place, where the
    nightly certificate job finds it, and doesn't fail the command.
    """
    program, (course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)
    _patch_certificate_generation(
        mocker,
        user,
        ProgramCertificateResult(
            None, created=False, skip_reason=ProgramCertificateSkipReason.SAVE_FAILED
        ),
    )

    output = _run("--program", program.readable_id)

    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    assert (
        f"{user.email} | {program.readable_id}: {RESULT_ENROLLED_NO_CERTIFICATE}: "
        f"{ProgramCertificateSkipReason.SAVE_FAILED}" in output
    )


def test_cascade_enrollment_outside_the_program_filter_is_reported(mocker):
    """An enrollment the certificate cascade makes in a program outside --program is reported."""
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert _line(user, parent, RESULT_ENROLLED_BY_CASCADE) in output.splitlines()
    assert f"  1  {RESULT_ENROLLED_BY_CASCADE}" in output.splitlines()


def test_user_with_parent_and_child_program_certificates():
    """
    --user alone still checks a program the learner holds a certificate for,
    when their only other progress is a certificate for a program it requires.
    """
    child, _ = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    for program in (child, parent):
        ProgramCertificateFactory.create(user=user, program=program)

    output = _run("--user", user.email)

    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert (
        f"{user.email} | {parent.readable_id}: {RESULT_ENROLLED_HAS_CERTIFICATE}"
        in output
    )


def test_requiring_program_is_processed_after_the_program_it_requires(mocker):
    """
    With the requiring program named first, the required program is still
    processed first, so the cascade enrollment is reported once, as such.
    """
    parent = ProgramFactory.create()
    child, (course,) = _program()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)

    output = _run("--program", parent.readable_id, "--program", child.readable_id)

    assert output.index(f"| {child.readable_id}:") < output.index(
        f"| {parent.readable_id}:"
    )
    assert output.count(f"{user.email} | {parent.readable_id}:") == 1
    assert _line(user, parent, RESULT_ENROLLED_BY_CASCADE) in output.splitlines()


@pytest.mark.parametrize("filter_by", ["user", "program"])
def test_requiring_program_is_enrolled_directly_without_the_feature_flag(
    mocker, settings, filter_by
):
    """
    With the flag off, issuing a certificate enrolls no one, and the command
    enrolls the learner in the requiring program itself.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = False
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)
    args = (
        ("--user", user.email)
        if filter_by == "user"
        else ("--program", parent.readable_id, "--program", child.readable_id)
    )

    output = _run(*args)

    for program in (child, parent):
        assert (
            f"{user.email} | {program.readable_id}: {RESULT_ENROLLED_CERTIFIED}"
            in output
        )


def test_cascade_enrollment_without_certificate_is_reported_as_such(mocker):
    """A cascade enrollment whose certificate wasn't issued says so."""
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    parent.page.certificate_page.delete()
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert not ProgramCertificate.all_objects.filter(program=parent).exists()
    assert (
        _line(user, parent, RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE)
        in output.splitlines()
    )


def test_repeated_filters_are_processed_once():
    """The same learner given by email and by id, and the same program twice, is one pair."""
    program, (course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)

    output = _run(
        *("--user", user.email, "--user", str(user.id)),
        *("--program", program.readable_id, "--program", program.readable_id),
    )

    assert output.count(f"{user.email} | {program.readable_id}:") == 1
    assert f"1  {RESULT_ENROLLED_CERTIFIED}" in output


def test_every_user_given_is_processed():
    """Each --user is checked, in each --program."""
    programs, users = [], UserFactory.create_batch(2)
    for _ in range(2):
        program, (course,) = _program()
        programs.append(program)
        for user in users:
            _pass_course(user, course)

    lines = _run(
        *(arg for user in users for arg in ("--user", user.email)),
        *(arg for program in programs for arg in ("--program", program.readable_id)),
    ).splitlines()

    for user in users:
        for program in programs:
            assert _line(user, program, RESULT_ENROLLED_CERTIFIED) in lines


def test_cascade_enrollment_with_revoked_certificate_is_reported_as_such(mocker):
    """No certificate will follow for a learner whose certificate is revoked, so say so."""
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramCertificateFactory.create(user=user, program=parent, is_revoked=True)
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert (
        _line(user, parent, RESULT_ENROLLED_BY_CASCADE_REVOKED) in output.splitlines()
    )


def test_failed_cascade_is_reported(mocker):
    """
    A learner the cascade failed to enroll in a requiring program is reported
    as failed, and the command exits with an error.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)

    def _raise_for_parent(user_, program_):
        if program_ == parent:
            raise RuntimeError("boom")  # noqa: EM101
        return enroll_in_completed_program(user_, program_)

    for module in ("courses.api", MODULE):
        mocker.patch(
            f"{module}.enroll_in_completed_program", side_effect=_raise_for_parent
        )
    log_mock = mocker.patch(f"{MODULE}.log")
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(
            COMMAND, "--program", child.readable_id, commit=True, stdout=out, stderr=out
        )

    lines = out.getvalue().splitlines()
    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in lines
    (failure,) = [line for line in lines if f"| {parent.readable_id}:" in line]
    assert failure.startswith(_line(user, parent, "failed: "))
    assert failure.endswith(
        f"Retry with --user={user.id} --program={parent.readable_id} --commit"
    )
    log_mock.exception.assert_called_once()
    assert "  1  failed" in lines


def test_requiring_program_that_cannot_be_checked_is_reported(mocker):
    """
    When evaluating the requiring program is what broke the cascade, each
    learner is reported as failed, and the run still finishes with its counts.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    # A "Minimum # of" group with no number can't be evaluated
    ProgramRequirement.objects.filter(
        program=parent, node_type=ProgramRequirementNodeType.OPERATOR
    ).update(
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF.value, operator_value=None
    )
    users = UserFactory.create_batch(2)
    for user in users:
        _pass_course(user, course)
    _run_cascades(mocker)
    out = StringIO()

    with pytest.raises(CommandError, match="2 learner and program pairs failed"):
        call_command(
            COMMAND, "--program", child.readable_id, commit=True, stdout=out, stderr=out
        )

    lines = out.getvalue().splitlines()
    for user in users:
        assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in lines
        (failure,) = [
            line for line in lines if line.startswith(_line(user, parent, ""))
        ]
        assert failure.startswith(_line(user, parent, "failed: TypeError: "))
        assert failure.endswith(
            f"Retry with --user={user.id} --program={parent.readable_id} --commit"
        )
    assert f"  2  {RESULT_ENROLLED_CERTIFIED}" in lines
    assert "  2  failed" in lines


@pytest.mark.parametrize("flag_on", [True, False])
@pytest.mark.parametrize("parent_in_filter", [True, False])
def test_failed_certificate_for_an_enrolled_learner_is_reported(
    mocker, settings, parent_in_filter, flag_on
):
    """
    A learner already enrolled in the requiring program, whose certificate for
    it raised, is reported as failed and left to the nightly certificate job.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = flag_on
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    ProgramRequirement.objects.filter(
        program=parent, node_type=ProgramRequirementNodeType.OPERATOR
    ).update(
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF.value, operator_value=None
    )
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    args = ["--program", child.readable_id]
    if parent_in_filter:
        args += ["--program", parent.readable_id]
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(COMMAND, *args, commit=True, stdout=out, stderr=out)

    lines = out.getvalue().splitlines()
    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in lines
    (failure,) = [line for line in lines if line.startswith(_line(user, parent, ""))]
    assert failure.startswith(_line(user, parent, "failed: TypeError: "))
    assert failure.endswith("the nightly certificate job retries the certificate")
    assert "  1  failed" in lines


def test_certificate_the_cascade_failed_to_issue_is_retried(mocker):
    """A one-off error in the cascade doesn't cost an enrolled learner the certificate."""
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    # Only the cascade looks this name up in courses.api
    mocker.patch(
        "courses.api.generate_program_certificate", side_effect=RuntimeError("boom")
    )

    output = _run("--program", child.readable_id)

    assert ProgramCertificate.objects.filter(user=user, program=parent).exists()
    assert _line(user, parent, RESULT_CERTIFIED_BY_CASCADE) in output.splitlines()


def test_program_completed_by_a_retried_certificate_is_reported(mocker):
    """
    A retried certificate can complete the program requiring it, so that one is
    checked afterwards, even when it is the older of the two.
    """
    grandparent = ProgramFactory.create()
    parent = ProgramFactory.create()
    child, (course,) = _program()
    parent.add_program_requirement(child)
    grandparent.add_program_requirement(parent)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    # Only the cascade looks this name up in courses.api
    mocker.patch(
        "courses.api.generate_program_certificate", side_effect=RuntimeError("boom")
    )

    lines = _run("--program", child.readable_id).splitlines()

    assert _line(user, parent, RESULT_CERTIFIED_BY_CASCADE) in lines
    assert _line(user, grandparent, RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE) in lines


@pytest.mark.parametrize("enrolled", [True, False])
def test_requiring_program_that_is_incomplete_is_not_a_failure(mocker, enrolled):
    """A requiring program the learner hasn't completed is left out of the report."""
    child, (course,) = _program()
    parent, _ = _program()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    if enrolled:
        ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in output.splitlines()
    assert parent.readable_id not in output


def test_cascades_from_each_of_a_learners_programs_are_reported(mocker):
    """The programs requiring any program certified for a learner are reported."""
    user = UserFactory.create()
    children, parents = [], []
    for _ in range(2):
        child, (course,) = _program()
        parent = ProgramFactory.create()
        parent.add_program_requirement(child)
        _pass_course(user, course)
        children.append(child)
        parents.append(parent)
    _run_cascades(mocker)

    lines = _run(
        *(arg for child in children for arg in ("--program", child.readable_id))
    ).splitlines()

    for parent in parents:
        assert _line(user, parent, RESULT_ENROLLED_BY_CASCADE) in lines


def test_earlier_enrollment_is_reported_after_another_program_is_certified(mocker):
    """
    A program the learner was already enrolled in says so, even when this run
    issued them a certificate for a different one.
    """
    program, (course,) = _program()
    enrolled_program, (other_course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)
    _pass_course(user, other_course)
    ProgramEnrollmentFactory.create(user=user, program=enrolled_program)
    _run_cascades(mocker)

    lines = _run(
        "--program", program.readable_id, "--program", enrolled_program.readable_id
    ).splitlines()

    assert _line(user, program, RESULT_ENROLLED_CERTIFIED) in lines
    assert (
        _line(
            user, enrolled_program, ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
        )
        in lines
    )


def test_requiring_program_left_out_with_the_flag_off_is_not_a_failure(
    mocker, settings
):
    """With the flag off the cascade enrolls no one, so there is nothing to report."""
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = False
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in output.splitlines()
    assert parent.readable_id not in output


@pytest.mark.parametrize("parent_in_filter", [True, False])
def test_certificate_issued_by_the_cascade_is_reported(mocker, parent_in_filter):
    """A learner already enrolled in the requiring program can get its certificate."""
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    args = ["--program", child.readable_id]
    if parent_in_filter:
        args += ["--program", parent.readable_id]

    output = _run(*args)

    assert ProgramCertificate.objects.filter(user=user, program=parent).exists()
    assert _line(user, parent, RESULT_CERTIFIED_BY_CASCADE) in output.splitlines()


@pytest.mark.parametrize("parent_in_filter", [True, False])
def test_earlier_enrollment_in_a_requiring_program_is_not_the_cascades(
    mocker, parent_in_filter
):
    """
    A requiring program the learner already finished is not this run's doing:
    it is reported only when asked for, as an existing enrollment.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    ProgramCertificateFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    args = ["--program", child.readable_id]
    if parent_in_filter:
        args += ["--program", parent.readable_id]

    lines = _run(*args).splitlines()

    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in lines
    assert [line for line in lines if parent.readable_id in line] == (
        [_line(user, parent, ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS)]
        if parent_in_filter
        else []
    )


@pytest.mark.parametrize(
    ("certificate", "has_page", "previewed", "result"),
    [
        (None, True, RESULT_WOULD_ENROLL, RESULT_ENROLLED_CERTIFIED),
        (
            None,
            False,
            f"{RESULT_WOULD_ENROLL_NO_CERTIFICATE}: "
            f"{ProgramCertificateSkipReason.NO_CERTIFICATE_PAGE}",
            f"{RESULT_ENROLLED_NO_CERTIFICATE}: "
            f"{ProgramCertificateSkipReason.NO_CERTIFICATE_PAGE}",
        ),
        (
            {"is_revoked": False},
            True,
            RESULT_WOULD_ENROLL_HAS_CERTIFICATE,
            RESULT_ENROLLED_HAS_CERTIFICATE,
        ),
        (
            {"is_revoked": False},
            False,
            RESULT_WOULD_ENROLL_HAS_CERTIFICATE,
            RESULT_ENROLLED_HAS_CERTIFICATE,
        ),
        (
            {"is_revoked": True},
            True,
            RESULT_WOULD_ENROLL_REVOKED,
            RESULT_ENROLLED_REVOKED,
        ),
    ],
)
def test_dry_run_matches_the_real_run(certificate, has_page, previewed, result):
    """A run without --commit says what the real run then does about the certificate."""
    program, (course,) = _program()
    user = UserFactory.create()
    _pass_course(user, course)
    if certificate is not None:
        ProgramCertificateFactory.create(user=user, program=program, **certificate)
    if not has_page:
        program.page.certificate_page.unpublish()

    dry_run = _run("--program", program.readable_id, commit=False)
    real_run = _run("--program", program.readable_id)

    assert _line(user, program, previewed) in dry_run.splitlines()
    assert _line(user, program, result) in real_run.splitlines()


@pytest.mark.parametrize("dry_run", [True, False])
def test_error_is_logged_and_the_rest_are_processed(mocker, dry_run):
    """One pair that raises is logged, and the others are still reported."""
    program, (course,) = _program()
    failing_user, user = sorted(UserFactory.create_batch(2), key=lambda u: u.id)
    for learner in (failing_user, user):
        _pass_course(learner, course)
    name, real = (
        (
            "get_program_completion_enrollment_status",
            get_program_completion_enrollment_status,
        )
        if dry_run
        else ("enroll_in_completed_program", enroll_in_completed_program)
    )

    def _raise_for_one(user_, program_):
        if user_ == failing_user:
            raise RuntimeError("boom")  # noqa: EM101
        return real(user_, program_)

    mocker.patch(f"{MODULE}.{name}", side_effect=_raise_for_one)
    log_mock = mocker.patch(f"{MODULE}.log")
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(
            COMMAND,
            "--program",
            program.readable_id,
            commit=not dry_run,
            stdout=out,
            stderr=out,
        )

    lines = out.getvalue().splitlines()
    assert _line(failing_user, program, "failed: RuntimeError: boom") in lines
    expected = RESULT_WOULD_ENROLL if dry_run else RESULT_ENROLLED_CERTIFIED
    assert _line(user, program, expected) in lines
    log_mock.exception.assert_called_once()


@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize("filter_by", ["user", "program"])
def test_deactivated_learner_is_skipped(filter_by, commit):
    """A deactivated learner, such as a retired one, gets nothing."""
    program, (course,) = _program()
    user = UserFactory.create(is_active=False)
    _pass_course(user, course)
    value = user.email if filter_by == "user" else program.readable_id

    output = _run(f"--{filter_by}", value, commit=commit)

    assert _line(user, program, RESULT_INACTIVE_USER) in output.splitlines()
    assert not ProgramEnrollment.all_objects.exists()


@pytest.mark.parametrize("filter_by", ["user", "program"])
def test_learner_with_only_grades_in_a_required_program_is_found(filter_by):
    """
    A passing grade in an audit-only run counts, and so does a course that only
    a required program contains.
    """
    audit_mode = EnrollmentMode.objects.get(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
    child, (course,) = _program(enrollment_modes=[audit_mode])
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    run = CourseRunFactory.create(course=course, enrollment_modes=[audit_mode])
    CourseRunEnrollmentFactory.create(user=user, run=run)
    CourseRunGradeFactory.create(user=user, course_run=run, passed=True)
    value = user.email if filter_by == "user" else parent.readable_id

    output = _run(f"--{filter_by}", value)

    assert _line(user, parent, RESULT_ENROLLED_CERTIFIED) in output.splitlines()


def test_user_filter_processes_required_programs_first(mocker):
    """
    --user alone also takes a required program before the program requiring it,
    even when the learner passed a course of each and the latter is older.
    """
    parent, (parent_course,) = _program()
    child, (child_course,) = _program()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    for course in (parent_course, child_course):
        _pass_course(user, course)
    _run_cascades(mocker)

    lines = _run("--user", user.email).splitlines()

    assert lines[:2] == [
        _line(user, child, RESULT_ENROLLED_CERTIFIED),
        _line(user, parent, RESULT_ENROLLED_BY_CASCADE),
    ]


@pytest.mark.parametrize("flag_on", [True, False])
def test_requiring_program_is_checked_for_a_learner_who_had_the_certificate(
    mocker, settings, flag_on
):
    """
    A learner who already had the required program's certificate is enrolled in
    the program requiring it, as if this run had issued that certificate.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = flag_on
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramCertificateFactory.create(user=user, program=child)
    _run_cascades(mocker)

    lines = _run("--program", child.readable_id).splitlines()

    assert _line(user, child, RESULT_ENROLLED_HAS_CERTIFICATE) in lines
    assert (_line(user, parent, RESULT_ENROLLED_BY_CASCADE) in lines) is flag_on
    for model in (ProgramEnrollment, ProgramCertificate):
        assert model.objects.filter(user=user, program=parent).exists() is flag_on


def test_certificate_that_cannot_be_saved_for_an_enrolled_learner_is_reported(mocker):
    """
    A certificate write that fails is returned rather than raised, and is still
    reported as failed for a learner already enrolled in the requiring program.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    real_get_or_create = ProgramCertificate.all_objects.get_or_create

    def _fail_for_parent(**kwargs):
        if kwargs["program"] == parent:
            raise IntegrityError
        return real_get_or_create(**kwargs)

    mocker.patch.object(
        ProgramCertificate.all_objects, "get_or_create", side_effect=_fail_for_parent
    )
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(
            COMMAND, "--program", child.readable_id, commit=True, stdout=out, stderr=out
        )

    assert (
        _line(
            user,
            parent,
            f"failed: {ProgramCertificateSkipReason.SAVE_FAILED}. Already enrolled, "
            "so the nightly certificate job retries the certificate",
        )
        in out.getvalue().splitlines()
    )


def test_enrollment_is_kept_when_the_requiring_programs_certificate_raises(mocker):
    """
    A learner enrolled in a requiring program whose certificate then raises is
    reported as failed but stays enrolled, so the nightly job issues it.
    """
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    ProgramCertificateFactory.create(user=user, program=child)

    def _raise_for_parent(user_, program_):
        if program_ == parent:
            raise RuntimeError("boom")  # noqa: EM101
        return generate_program_certificate_with_result(user_, program_)

    mocker.patch(
        f"{MODULE}.generate_program_certificate_with_result",
        side_effect=_raise_for_parent,
    )
    out = StringIO()

    with pytest.raises(CommandError, match="1 learner and program pair failed"):
        call_command(
            COMMAND, "--program", child.readable_id, commit=True, stdout=out, stderr=out
        )

    assert (
        _line(
            user,
            parent,
            "failed: RuntimeError: boom. Already enrolled, so the nightly "
            "certificate job retries the certificate",
        )
        in out.getvalue().splitlines()
    )
    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()

    generate_program_certificates()

    assert ProgramCertificate.objects.filter(user=user, program=parent).exists()


@pytest.mark.parametrize("flag_on", [True, False])
def test_named_program_is_checked_after_an_unnamed_one_it_requires(
    mocker, settings, flag_on
):
    """
    When the cascade fails once in a program left out of --program, that is put
    right before reaching the named program that requires it.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = flag_on
    child, (course,) = _program()
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)
    grandparent = ProgramFactory.create()
    grandparent.add_program_requirement(parent)
    user = UserFactory.create()
    _pass_course(user, course)
    if not flag_on:
        ProgramEnrollmentFactory.create(user=user, program=parent)
    _run_cascades(mocker)
    failures = iter([RuntimeError("boom")])

    # Without the flag the learner is enrolled, so it is the certificate that fails
    name, real = (
        ("enroll_in_completed_program", enroll_in_completed_program)
        if flag_on
        else ("generate_program_certificate", generate_program_certificate)
    )

    def _fail_once_for_parent(user_, program_):
        if program_ == parent and (error := next(failures, None)):
            raise error
        return real(user_, program_)

    mocker.patch(f"courses.api.{name}", side_effect=_fail_once_for_parent)

    lines = _run(
        "--program", child.readable_id, "--program", grandparent.readable_id
    ).splitlines()

    parent_result, grandparent_result = (
        (RESULT_ENROLLED_BY_CASCADE, RESULT_ENROLLED_BY_CASCADE)
        if flag_on
        else (RESULT_CERTIFIED_BY_CASCADE, RESULT_ENROLLED_CERTIFIED)
    )
    assert lines[:3] == [
        _line(user, child, RESULT_ENROLLED_CERTIFIED),
        _line(user, parent, parent_result),
        _line(user, grandparent, grandparent_result),
    ]


@pytest.mark.parametrize("reason", ["inactive enrollment", "b2b only"])
def test_requiring_program_that_takes_no_enrollment_is_not_a_failure(mocker, reason):
    """A learner who completed a requiring program but can't be enrolled in it didn't fail."""
    child, (course,) = _program()
    parent = ProgramFactory.create(b2b_only=reason == "b2b only")
    parent.add_program_requirement(child)
    user = UserFactory.create()
    _pass_course(user, course)
    if reason == "inactive enrollment":
        ProgramEnrollmentFactory.create(
            user=user,
            program=parent,
            active=False,
            change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
        )
    _run_cascades(mocker)

    output = _run("--program", child.readable_id)

    assert _line(user, child, RESULT_ENROLLED_CERTIFIED) in output.splitlines()
    assert parent.readable_id not in output
