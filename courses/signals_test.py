"""
Tests for signals
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from mitol.common.utils.datetime import now_in_utc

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
    EnrollmentModeFactory,
    ProgramCertificateFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
    UserFactory,
)
from courses.models import CourseRun, ProgramCertificate, ProgramEnrollment
from courses.signals import (
    capture_previous_upgrade_deadline,
    sync_upgrade_deadline_to_edx_on_save,
)
from ecommerce.api import _get_verified_program_course_run_product_and_discount
from ecommerce.exceptions import VerifiedProgramNoEnrollmentError
from main import features
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def mock_certificate_hubspot_sync_tasks(mocker):
    """Mock certificate HubSpot sync tasks to avoid external API calls in signal tests."""
    return {
        "course_run": mocker.patch(
            "courses.signals.hubspot_tasks.sync_course_run_certificate_with_hubspot.delay"
        ),
        "program": mocker.patch(
            "courses.signals.hubspot_tasks.sync_program_certificate_with_hubspot.delay"
        ),
    }


# pylint: disable=unused-argument
@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("courses.signals.generate_program_certificates_on_completion", autospec=True)
def test_create_course_certificate(generate_program_cert_mock, mock_on_commit, mocker):
    """
    Test that generate_program_certificates_on_completion is called when a
    course certificate is created, and not when it is saved again
    """
    user = UserFactory.create()
    course_run = CourseRunFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course_run.course)
    cert = CourseRunCertificateFactory.create(user=user, course_run=course_run)
    generate_program_cert_mock.assert_called_once_with(user, [program])
    cert.save()
    generate_program_cert_mock.assert_called_once_with(user, [program])


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("courses.signals.generate_program_certificates_on_completion", autospec=True)
def test_create_course_certificate_includes_programs_requiring(
    generate_program_cert_mock, mock_on_commit
):
    """Live programs that require a program containing the course are checked too."""
    user = UserFactory.create()
    course_run = CourseRunFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course_run.course)
    parent = ProgramFactory.create()
    parent.add_program_requirement(program)
    grandparent = ProgramFactory.create()
    grandparent.add_program_requirement(parent)
    ProgramFactory.create(live=False).add_program_requirement(program)

    CourseRunCertificateFactory.create(user=user, course_run=course_run)

    generate_program_cert_mock.assert_called_once_with(
        user, [program, parent, grandparent]
    )


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("courses.signals.generate_program_certificates_on_completion", autospec=True)
def test_generate_program_certificate_if_not_live(
    generate_program_cert_mock, mock_on_commit, mocker
):
    """
    Test that generate_program_certificates_on_completion is not called when a program is not live
    """
    user = UserFactory.create()
    course_run = CourseRunFactory.create()
    program = ProgramFactory.create(live=False)
    program.add_requirement(course_run.course)
    cert = CourseRunCertificateFactory.create(user=user, course_run=course_run)
    generate_program_cert_mock.assert_not_called()
    cert.save()
    generate_program_cert_mock.assert_not_called()


# pylint: disable=unused-argument
@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("courses.signals.generate_program_certificates_on_completion", autospec=True)
def test_generate_program_certificate_not_called(
    generate_program_cert_mock, mock_on_commit, mocker
):
    """
    Test that generate_program_certificates_on_completion is not called when a course
    is not associated with program.
    """
    user = UserFactory.create()
    course = CourseFactory.create()
    course_run = CourseRunFactory.create(course=course)
    cert = CourseRunCertificateFactory.create(user=user, course_run=course_run)
    cert.save()
    generate_program_cert_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Program enrollment and certificate on completing a program without enrolling
# ---------------------------------------------------------------------------


@pytest.fixture
def completion_hooks(mocker, settings):
    """
    Turn on enrollment at program completion, run on_commit callbacks at once,
    and stub out the calls certificate issuance makes to other services.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = True
    mocker.patch(
        "courses.signals.transaction.on_commit",
        side_effect=lambda callback, **_: callback(),
    )
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("courses.api.create_verifiable_credential")
    return mocker.patch("courses.api._verify_exports_compliance_for_enrollment")


def _earn_course_certificate(user, course):
    """Give the user a verified enrollment and a certificate in a new run of the course."""
    run = CourseRunFactory.create(course=course)
    CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    return CourseRunCertificateFactory.create(user=user, course_run=run)


def _has_program_certificate(user, program):
    return ProgramCertificate.all_objects.filter(user=user, program=program).exists()


def test_last_course_certificate_creates_audit_enrollment_and_certificate(
    completion_hooks,
):
    """
    Completing a program with no program enrollment creates an audit enrollment
    and a program certificate, without an export compliance check. A course
    certificate that doesn't complete the program creates neither.
    """
    user = UserFactory.create()
    first_course, last_course = CourseFactory.create_batch(2)
    program = ProgramFactory.create()
    program.add_requirement(first_course)
    program.add_requirement(last_course)

    _earn_course_certificate(user, first_course)

    assert not ProgramEnrollment.all_objects.filter(user=user).exists()
    assert not _has_program_certificate(user, program)

    _earn_course_certificate(user, last_course)

    enrollment = ProgramEnrollment.objects.get(user=user, program=program)
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert _has_program_certificate(user, program)
    completion_hooks.assert_not_called()


@pytest.mark.usefixtures("completion_hooks")
def test_completion_enrollment_is_off_without_the_feature_flag(settings):
    """
    With the flag off, completing a program creates no enrollment or
    certificate for a learner who isn't enrolled in it, and still certifies a
    learner who is.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = False
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course)
    unenrolled, enrolled = UserFactory.create_batch(2)
    ProgramEnrollmentFactory.create(user=enrolled, program=program)

    for user in (unenrolled, enrolled):
        _earn_course_certificate(user, course)

    assert not ProgramEnrollment.all_objects.filter(user=unenrolled).exists()
    assert not _has_program_certificate(unenrolled, program)
    assert _has_program_certificate(enrolled, program)


def test_shared_course_enrolls_only_in_completed_program(completion_hooks):
    """A course in two programs enrolls the learner only in the one it completes."""
    user = UserFactory.create()
    shared_course, other_course = CourseFactory.create_batch(2)
    complete_program = ProgramFactory.create()
    complete_program.add_requirement(shared_course)
    incomplete_program = ProgramFactory.create()
    incomplete_program.add_requirement(shared_course)
    incomplete_program.add_requirement(other_course)

    _earn_course_certificate(user, shared_course)

    assert list(
        ProgramEnrollment.all_objects.filter(user=user).values_list(
            "program", flat=True
        )
    ) == [complete_program.id]
    assert _has_program_certificate(user, complete_program)
    assert not _has_program_certificate(user, incomplete_program)


@pytest.mark.parametrize(
    "program_kwargs",
    [{"live": False}, {"b2b_only": True}, {"certificates_disabled": True}],
)
def test_completion_skips_ineligible_programs(completion_hooks, program_kwargs):
    """Non-live, B2B-only and certificate-disabled programs get no enrollment."""
    user = UserFactory.create()
    course = CourseFactory.create()
    program = ProgramFactory.create(**program_kwargs)
    program.add_requirement(course)

    _earn_course_certificate(user, course)

    assert not ProgramEnrollment.all_objects.filter(user=user).exists()
    assert not _has_program_certificate(user, program)


def test_completion_leaves_inactive_enrollment_alone(completion_hooks):
    """A learner who unenrolled stays unenrolled and gets no certificate."""
    user = UserFactory.create()
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course)
    enrollment = ProgramEnrollmentFactory.create(
        user=user,
        program=program,
        active=False,
        change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )

    _earn_course_certificate(user, course)

    enrollment.refresh_from_db()
    assert enrollment.active is False
    assert enrollment.change_status == ENROLL_CHANGE_STATUS_UNENROLLED
    assert enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE
    assert not _has_program_certificate(user, program)


def test_completion_keeps_existing_enrollment_mode(completion_hooks):
    """An existing enrollment keeps its mode, and still gets the certificate."""
    user = UserFactory.create()
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course)
    ProgramEnrollmentFactory.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )

    _earn_course_certificate(user, course)

    enrollment = ProgramEnrollment.objects.get(user=user, program=program)
    assert enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE
    assert _has_program_certificate(user, program)


def test_completing_required_program_completes_parent(completion_hooks):
    """
    A required program with a paid mode counts through its certificate: issuing
    it enrolls the learner in, and certifies, the program that requires it.
    """
    user = UserFactory.create()
    course = CourseFactory.create()
    paid_mode = EnrollmentModeFactory.create(
        mode_slug="paid-for-test", requires_payment=True
    )
    child = ProgramFactory.create(enrollment_modes=[paid_mode])
    child.add_requirement(course)
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)

    _earn_course_certificate(user, course)

    for program in (child, parent):
        assert ProgramEnrollment.objects.filter(
            user=user, program=program, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
        ).exists()
        assert _has_program_certificate(user, program)


def test_completing_free_required_program_completes_parent(completion_hooks):
    """
    A required program with no paid mode counts through its own requirements,
    so the parent completes even when the child issues no certificate.
    """
    user = UserFactory.create()
    course = CourseFactory.create()
    audit_mode = EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
    audit_mode.requires_payment = False
    audit_mode.save()
    child = ProgramFactory.create(
        certificates_disabled=True, enrollment_modes=[audit_mode]
    )
    child.add_requirement(course)
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)

    _earn_course_certificate(user, course)

    assert not _has_program_certificate(user, child)
    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert _has_program_certificate(user, parent)


def test_completing_non_live_required_program_completes_parent(completion_hooks):
    """
    A required program that isn't live still counts toward its parent through
    its own requirements, so the live parent is checked and completed.
    """
    user = UserFactory.create()
    course = CourseFactory.create()
    audit_mode = EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
    audit_mode.requires_payment = False
    audit_mode.save()
    child = ProgramFactory.create(live=False, enrollment_modes=[audit_mode])
    child.add_requirement(course)
    parent = ProgramFactory.create()
    parent.add_program_requirement(child)

    _earn_course_certificate(user, course)

    assert not ProgramEnrollment.all_objects.filter(user=user, program=child).exists()
    assert ProgramEnrollment.objects.filter(user=user, program=parent).exists()
    assert _has_program_certificate(user, parent)


def _run_with_modes(course, *mode_slugs):
    """Return a new run of the course that offers exactly these enrollment modes."""
    return CourseRunFactory.create(
        course=course,
        enrollment_modes=[
            EnrollmentModeFactory.create(mode_slug=slug) for slug in mode_slugs
        ],
    )


def test_passing_grade_completes_program(completion_hooks):
    """
    A passing grade in a run without the verified mode can be what completes a
    program: no course certificate follows it.
    """
    user = UserFactory.create()
    certificate_course, grade_course = CourseFactory.create_batch(2)
    program = ProgramFactory.create()
    program.add_requirement(certificate_course)
    program.add_requirement(grade_course)
    _earn_course_certificate(user, certificate_course)
    run = _run_with_modes(grade_course, EDX_ENROLLMENT_AUDIT_MODE)
    CourseRunEnrollmentFactory.create(user=user, run=run)
    grade = CourseRunGradeFactory.create(user=user, course_run=run, passed=False)
    assert not ProgramEnrollment.all_objects.filter(user=user).exists()

    grade.passed = True
    grade.save()

    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    assert _has_program_certificate(user, program)


@pytest.mark.parametrize(
    ("flag_on", "passed", "modes", "checked"),
    [
        (True, True, [EDX_ENROLLMENT_AUDIT_MODE], True),
        (False, True, [EDX_ENROLLMENT_AUDIT_MODE], False),
        (True, False, [EDX_ENROLLMENT_AUDIT_MODE], False),
        (
            True,
            True,
            [EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE],
            False,
        ),
    ],
)
def test_only_grades_that_count_check_programs(  # noqa: PLR0913
    completion_hooks, mocker, settings, flag_on, passed, modes, checked
):
    """
    A grade re-checks programs only with the flag on, and only when it counts:
    it is passing, and the run doesn't offer the verified mode.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = flag_on
    generate_mock = mocker.patch(
        "courses.signals.generate_program_certificates_on_completion", autospec=True
    )
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course)

    grade = CourseRunGradeFactory.create(
        course_run=_run_with_modes(course, *modes), passed=passed
    )

    assert generate_mock.call_args_list == (
        [mocker.call(grade.user, [program])] if checked else []
    )


def test_completion_enrollment_grants_no_paid_access(completion_hooks):
    """
    The audit enrollment made on completion doesn't unlock program pricing or
    free verified runs: those need the upgrade mode.
    """
    user = UserFactory.create()
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(course)

    _earn_course_certificate(user, course)

    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    with pytest.raises(VerifiedProgramNoEnrollmentError):
        _get_verified_program_course_run_product_and_discount(
            user, CourseRunFactory.create(course=course), program
        )


def test_program_certificate_cascade_ignores_revoked_and_updates(completion_hooks):
    """Only a newly created, unrevoked program certificate re-checks its parents."""
    with patch(
        "courses.signals.generate_program_certificates_on_completion", autospec=True
    ) as generate_mock:
        child_cert = ProgramCertificateFactory.create(is_revoked=True)
        parent = ProgramFactory.create()
        parent.add_program_requirement(child_cert.program)
        ProgramCertificateFactory.create(is_revoked=True, program=child_cert.program)
        child_cert.save()
        generate_mock.assert_not_called()

        new_cert = ProgramCertificateFactory.create(program=child_cert.program)

        generate_mock.assert_called_once_with(new_cert.user, [parent])

        new_cert.save()

        generate_mock.assert_called_once()


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
def test_sync_course_certificate_with_hubspot_on_save(
    mock_on_commit, mock_certificate_hubspot_sync_tasks
):
    """Test that course certificate HubSpot sync is triggered on create and update."""
    sync_course_cert_mock = mock_certificate_hubspot_sync_tasks["course_run"]
    cert = CourseRunCertificateFactory.create()

    sync_course_cert_mock.assert_called_once_with(cert.id)

    cert.issue_date = cert.issue_date
    cert.save()

    assert sync_course_cert_mock.call_count == 2
    sync_course_cert_mock.assert_called_with(cert.id)


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
def test_sync_program_certificate_with_hubspot_on_save(
    mock_on_commit, mock_certificate_hubspot_sync_tasks
):
    """Test that program certificate HubSpot sync is triggered on create and update."""
    sync_program_cert_mock = mock_certificate_hubspot_sync_tasks["program"]
    cert = ProgramCertificateFactory.create()

    sync_program_cert_mock.assert_called_once_with(cert.id)

    cert.issue_date = cert.issue_date
    cert.save()

    assert sync_program_cert_mock.call_count == 2
    sync_program_cert_mock.assert_called_with(cert.id)


# ---------------------------------------------------------------------------
# Fastly surrogate-key purge signal tests
# ---------------------------------------------------------------------------

LEARN_SERVICE_ID = "test-learn-service-id"


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("cms.tasks.queue_fastly_surrogate_key_purge.delay")
def test_purge_fastly_cache_on_course_save_update(
    mock_purge_delay, mock_on_commit, settings
):
    """
    Updating (re-saving) a Course enqueues a fresh purge each time.
    """
    settings.MIT_LEARN_FASTLY_SERVICE_ID = LEARN_SERVICE_ID

    course = CourseFactory.create()
    mock_purge_delay.assert_called_with(
        f"mitxonline:course:{course.readable_id}", LEARN_SERVICE_ID
    )

    course.title = "Updated Title"
    course.save()

    mock_purge_delay.assert_called_with(
        f"mitxonline:course:{course.readable_id}", LEARN_SERVICE_ID
    )


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("cms.tasks.queue_fastly_surrogate_key_purge.delay")
def test_purge_fastly_cache_on_course_run_save(
    mock_purge_delay, mock_on_commit, settings
):
    """
    Saving a CourseRun enqueues a Fastly surrogate-key purge for the parent
    course: mitxonline:course:<readable_id>.
    """
    settings.MIT_LEARN_FASTLY_SERVICE_ID = LEARN_SERVICE_ID

    course_run = CourseRunFactory.create()
    mock_purge_delay.assert_called_with(
        f"mitxonline:course:{course_run.course.readable_id}", LEARN_SERVICE_ID
    )


@patch(
    "courses.signals.transaction.on_commit",
    side_effect=lambda callback, **_: callback(),
)
@patch("cms.tasks.queue_fastly_surrogate_key_purge.delay")
def test_purge_fastly_cache_on_program_save(mock_purge_delay, mock_on_commit, settings):
    """
    Saving a Program enqueues a Fastly surrogate-key purge for
    mitxonline:program:<readable_id>.
    """
    settings.MIT_LEARN_FASTLY_SERVICE_ID = LEARN_SERVICE_ID

    program = ProgramFactory.create()
    mock_purge_delay.assert_called_with(
        f"mitxonline:program:{program.readable_id}", LEARN_SERVICE_ID
    )


@pytest.fixture
def mock_deadline_sync_task(mocker):
    """
    Patch the deadline sync task's delay and make on_commit fire immediately.

    pytest-django wraps each test in a transaction that is rolled back, so
    on_commit callbacks would otherwise never run.
    """
    mocker.patch(
        "courses.signals.transaction.on_commit", side_effect=lambda callback: callback()
    )
    return mocker.patch("courses.tasks.sync_courserun_upgrade_deadline.delay")


def test_upgrade_deadline_change_queues_edx_sync(mock_deadline_sync_task):
    """Editing upgrade_deadline should queue a push to edX."""
    run = CourseRunFactory.create()
    mock_deadline_sync_task.reset_mock()

    run.upgrade_deadline = now_in_utc() + timedelta(days=45)
    run.save()

    mock_deadline_sync_task.assert_called_once_with(run.id)


def test_unrelated_save_does_not_queue_edx_sync(mock_deadline_sync_task):
    """
    Saving a run without touching upgrade_deadline must not call edX.

    The nightly sync_course_runs task saves every live run, so a signal that
    fired on any save would hammer edX with pointless writes - and each write
    sets expiration_datetime_is_explicit in edX.
    """
    run = CourseRunFactory.create()
    mock_deadline_sync_task.reset_mock()

    run.title = "A new title"
    run.save()

    mock_deadline_sync_task.assert_not_called()


def test_resaving_same_deadline_does_not_queue_edx_sync(mock_deadline_sync_task):
    """Re-assigning the identical deadline is not a change."""
    run = CourseRunFactory.create()
    mock_deadline_sync_task.reset_mock()

    run.upgrade_deadline = run.upgrade_deadline
    run.save()

    mock_deadline_sync_task.assert_not_called()


@pytest.mark.parametrize("upgrade_deadline", [None, now_in_utc() + timedelta(days=10)])
def test_new_run_does_not_queue_edx_sync(mock_deadline_sync_task, upgrade_deadline):
    """
    Creating a run never pushes: a rerun's edX course doesn't exist until the
    clone finishes, and push_edx_modes_from_run sets the deadline then.
    """
    CourseRunFactory.create(upgrade_deadline=upgrade_deadline)

    mock_deadline_sync_task.assert_not_called()


def test_clearing_deadline_queues_edx_sync(mock_deadline_sync_task):
    """
    Clearing the deadline still queues, so the task can report that edX's copy
    cannot be unset through the API and needs a manual fix.
    """
    run = CourseRunFactory.create(upgrade_deadline=now_in_utc() + timedelta(days=10))
    mock_deadline_sync_task.reset_mock()

    run.upgrade_deadline = None
    run.save()

    mock_deadline_sync_task.assert_called_once_with(run.id)


def test_deferred_deadline_does_not_queue_edx_sync(mock_deadline_sync_task):
    """
    A run loaded with upgrade_deadline deferred should be left alone - touching
    the attribute would trigger a refetch and we have nothing to compare.
    """
    run = CourseRunFactory.create()
    mock_deadline_sync_task.reset_mock()

    deferred_run = CourseRun.objects.defer("upgrade_deadline").get(id=run.id)
    deferred_run.title = "Retitled without loading the deadline"
    deferred_run.save()

    mock_deadline_sync_task.assert_not_called()


def test_capture_previous_upgrade_deadline_skips_raw_saves(
    django_assert_num_queries,
):
    """Fixture loading (raw saves) shouldn't query the database for the old value."""
    run = CourseRunFactory.create()

    with django_assert_num_queries(0):
        capture_previous_upgrade_deadline(sender=CourseRun, instance=run, raw=True)


def test_sync_upgrade_deadline_skips_raw_saves(mock_deadline_sync_task):
    """
    Fixture loading (raw saves) never queues a push. pre_save skips raw saves
    too, so the previous value would read as None and look like a change.
    """
    run = CourseRunFactory.create(upgrade_deadline=now_in_utc() + timedelta(days=10))
    mock_deadline_sync_task.reset_mock()

    sync_upgrade_deadline_to_edx_on_save(
        sender=CourseRun, instance=run, created=False, raw=True
    )

    mock_deadline_sync_task.assert_not_called()


def test_save_without_deadline_in_update_fields_skips_lookup(
    mock_deadline_sync_task, django_assert_num_queries
):
    """
    A save limited to other fields can't change the deadline, so neither the
    old-value lookup nor a push happens.
    """
    run = CourseRunFactory.create(upgrade_deadline=now_in_utc() + timedelta(days=10))
    mock_deadline_sync_task.reset_mock()

    with django_assert_num_queries(0):
        capture_previous_upgrade_deadline(
            sender=CourseRun, instance=run, update_fields=frozenset({"title"})
        )

    run.title = "A new title"
    run.save(update_fields=["title"])

    mock_deadline_sync_task.assert_not_called()


def test_revoking_course_certificate_revokes_program_certificate(
    django_capture_on_commit_callbacks,
):
    """Revoking a required course certificate revokes the program certificate."""
    program_cert = ProgramCertificateFactory.create()
    program = program_cert.program
    user = program_cert.user
    course_run = CourseRunFactory.create()
    CourseRunEnrollmentFactory.create(user=user, run=course_run)
    course_cert = CourseRunCertificateFactory.create(user=user, course_run=course_run)
    program.add_requirement(course_run.course)

    with django_capture_on_commit_callbacks(execute=True):
        course_cert.is_revoked = True
        course_cert.save()

    program_cert.refresh_from_db()
    assert program_cert.is_revoked is True


def test_revoking_elective_keeps_program_certificate_when_still_met(
    django_capture_on_commit_callbacks,
):
    """Revoking one elective doesn't revoke the program cert if others suffice."""
    program_cert = ProgramCertificateFactory.create()
    program, user = program_cert.program, program_cert.user
    certs = []
    for _ in range(2):
        run = CourseRunFactory.create()
        CourseRunEnrollmentFactory.create(user=user, run=run)
        certs.append(CourseRunCertificateFactory.create(user=user, course_run=run))
        program.add_elective(run.course)

    with django_capture_on_commit_callbacks(execute=True):
        certs[0].is_revoked = True
        certs[0].save()

    program_cert.refresh_from_db()
    assert program_cert.is_revoked is False


def test_revoking_course_certificate_cascades_to_parent_program(
    django_capture_on_commit_callbacks,
):
    """A parent program certificate is revoked along with the nested one."""
    child_cert = ProgramCertificateFactory.create()
    child, user = child_cert.program, child_cert.user
    parent_cert = ProgramCertificateFactory.create(user=user)
    parent_cert.program.add_program_requirement(child)
    run = CourseRunFactory.create()
    CourseRunEnrollmentFactory.create(user=user, run=run)
    course_cert = CourseRunCertificateFactory.create(user=user, course_run=run)
    child.add_requirement(run.course)

    with django_capture_on_commit_callbacks(execute=True):
        course_cert.is_revoked = True
        course_cert.save()

    child_cert.refresh_from_db()
    parent_cert.refresh_from_db()
    assert child_cert.is_revoked is True
    assert parent_cert.is_revoked is True
