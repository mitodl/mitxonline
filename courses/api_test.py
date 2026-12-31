"""Courses API tests"""

import logging
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.parse import quote
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import factory
import faker
import pytest
import responses
import reversion
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from edx_api.course_detail import CourseDetail, CourseMode, CourseModes
from mitol.common.utils.datetime import now_in_utc
from requests import ConnectionError as RequestsConnectionError
from requests import HTTPError
from rest_framework import status

from b2b.api import create_b2b_enrollment
from b2b.constants import CONTRACT_MEMBERSHIP_CODE
from b2b.factories import (
    ContractPageFactory,
    OrganizationIndexPageFactory,
    OrganizationPageFactory,
)
from cms.factories import (
    CertificatePageFactory,
    CourseIndexPageFactory,
    CoursePageFactory,
)
from cms.models import CertificatePage, CoursePage, ProgramPage
from compliance.api import ExportComplianceResult, verify_user_with_exports
from compliance.exceptions import (
    ExportComplianceCheckError,
    ExportComplianceDataError,
    ExportComplianceError,
)
from compliance.factories import ExportComplianceLogFactory
from compliance.models import ExportComplianceDecision
from courses.api import (
    VERIFIABLE_CREDENTIAL_STATUS_DISABLED,
    VERIFIABLE_CREDENTIAL_STATUS_DISABLED_NO_CRITERIA,
    VERIFIABLE_CREDENTIAL_STATUS_ENABLED,
    VERIFIABLE_CREDENTIAL_STATUS_NO_CRITERIA,
    ProgramCertificateSkipReason,
    ProgramCompletionEnrollmentStatus,
    _export_compliance_check_skipped,
    _has_earned_program_cert,
    _unresolved_decline_blocks_skipped_check,
    check_course_modes,
    check_enrollment_eligibility,
    create_local_enrollment,
    create_program_enrollments,
    create_run_enrollments,
    create_verifiable_credential,
    deactivate_run_enrollment,
    defer_enrollment,
    downgrade_learner,
    downgrade_program_enrollment_and_verified_runs,
    enroll_in_completed_program,
    explain_program_requirements,
    generate_course_run_certificates,
    generate_missing_program_certificates,
    generate_openedx_course_url,
    generate_program_certificate,
    generate_program_certificate_with_result,
    generate_program_certificates_on_completion,
    get_certificate_grade_eligible_runs,
    get_eligible_program_certificate_candidates,
    get_program_completion_enrollment_status,
    get_verifiable_credentials_payload,
    import_courserun_from_edx,
    manage_course_run_certificate_access,
    manage_program_certificate_access,
    override_user_grade,
    partner_schools_for_program,
    process_course_run_grade_certificate,
    pull_course_modes,
    reconcile_verified_program_enrollments,
    rerun_course_run,
    revoke_program_certificates_if_requirements_unmet,
    skip_export_compliance_check,
    summarize_verifiable_credential_certificate_statuses,
    sync_course_mode,
    sync_course_runs,
    undo_program_course_run_verification,
    upgrade_audit_run_enrollments_for_program_purchase,
)
from courses.constants import (
    ALL_ENROLL_CHANGE_STATUSES,
    COURSE_VARIANT_INDUSTRY,
    COURSE_VARIANT_LENGTH,
    ENROLL_CHANGE_STATUS_DEFERRED,
    ENROLL_CHANGE_STATUS_REFUNDED,
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.exceptions import CountryBlockedError
from courses.factories import (
    BlockedCountryFactory,
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    CourseRunGradeFactory,
    DepartmentFactory,
    EnrollmentModeFactory,
    PartnerSchoolFactory,
    PartnerSchoolProgramFactory,
    ProgramCertificateFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
    program_with_empty_requirements,  # noqa: F401
    program_with_requirements,  # noqa: F401
    program_with_tracks,  # noqa: F401
)

# pylint: disable=redefined-outer-name
from courses.models import (
    CourseRunCertificate,
    CourseRunEnrollment,
    CourseRunEnrollmentAudit,
    EnrollmentMode,
    PaidCourseRun,
    PaidProgram,
    ProgramCertificate,
    ProgramEnrollment,
    ProgramEnrollmentAudit,
    ProgramRequirement,
    ProgramRequirementNodeType,
    VerifiableCredential,
)
from ecommerce.constants import (
    REDEMPTION_TYPE_INTERNAL,
    REDEMPTION_TYPE_UNLIMITED,
    TRANSACTION_TYPE_REFUND,
)
from ecommerce.factories import (
    DiscountFactory,
    DiscountRedemptionFactory,
    InternalDiscountFactory,
    LineFactory,
    OrderFactory,
    ProductFactory,
)
from ecommerce.models import Basket, Order, OrderStatus
from main import features
from main.constants import USER_MSG_TYPE_B2B_ENROLL_SUCCESS
from main.test_utils import MockHttpError
from openedx.constants import (
    EDX_DEFAULT_ENROLLMENT_MODE,
    EDX_ENROLLMENT_AUDIT_MODE,
    EDX_ENROLLMENT_VERIFIED_MODE,
)
from openedx.exceptions import (
    EdxApiEnrollErrorException,
    NoEdxApiAuthError,
    UnknownEdxApiEnrollException,
)
from users.factories import UserFactory

pytestmark = pytest.mark.django_db
FAKE = faker.Factory.create()


@pytest.fixture
def dates():
    """Fixture that provides several dates"""
    now = now_in_utc()
    return SimpleNamespace(
        future_60_days=now + timedelta(days=60),
        future_30_days=now + timedelta(days=30),
        future_10_days=now + timedelta(days=10),
        now=now,
        past_10_days=now - timedelta(days=10),
        past_30_days=now - timedelta(days=30),
        past_60_days=now - timedelta(days=60),
    )


@pytest.fixture
def course():
    """Course object fixture"""
    return CourseFactory.create()


@pytest.fixture
def passed_grade_with_enrollment(user):
    """Fixture to produce a passed CourseRunGrade"""
    paid_enrollment = CourseRunEnrollmentFactory.create(
        user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    return CourseRunGradeFactory.create(
        course_run=paid_enrollment.run,
        user=paid_enrollment.user,
        grade=0.50,
        passed=True,
    )


@pytest.fixture
def courses_api_logs(mocker):
    """Logger fixture for tasks"""
    return mocker.patch("courses.api.log")


@pytest.fixture
def default_mode_records():
    """Returns the default modes we expect."""

    return [
        EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE),
        EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_VERIFIED_MODE),
    ]


def _mock_edx_course_detail(coursekey, settings):
    """Make a fake course detail record for the given key."""

    fake_date = FAKE.date_time(tzinfo=ZoneInfo(settings.TIME_ZONE))

    return {
        "blocks_url": f"http://192.168.33.10:8000/api/courses/v1/blocks/?course_id={quote(coursekey)}",
        "effort": "7 hours",
        "end": str(fake_date + timedelta(days=90)),
        "enrollment_start": str(fake_date - timedelta(days=45)),
        "enrollment_end": None,
        "id": coursekey,
        "media": {
            "course_image": {
                "uri": "/asset-v1:edX+DemoX+Demo_Course+type@asset+block@images_course_image.jpg"
            },
            "course_video": {"uri": None},
        },
        "name": FAKE.words(nb=3),
        "number": "DemoX",
        "org": "edX",
        "short_description": "",
        "start": str(fake_date - timedelta(days=30)),
        "start_display": (fake_date - timedelta(days=30)).strftime("%B %w, %Y"),
        "start_type": "timestamp",
        "course_id": coursekey,
        "overview": "<h2>About This Course</h2>\n   <p>Include your long course description here. The long course description should contain 150-400 words.</p>\n",
        "pacing": "self",
    }


@pytest.mark.parametrize(
    "enrollment_mode", [EDX_DEFAULT_ENROLLMENT_MODE, EDX_ENROLLMENT_VERIFIED_MODE]
)
def test_create_local_enrollment_new(user, enrollment_mode):
    """
    create_local_enrollment should create a new CourseRunEnrollment with edx_enrolled=True
    and the specified mode, without calling the edX API.
    """
    run = CourseRunFactory.create()

    enrollment, created = create_local_enrollment(user, run, mode=enrollment_mode)

    assert created is True
    assert enrollment.user == user
    assert enrollment.run == run
    assert enrollment.active is True
    assert enrollment.edx_enrolled is True
    assert enrollment.enrollment_mode == enrollment_mode
    assert enrollment.change_status is None


@pytest.mark.parametrize(
    ("existing_active", "existing_edx_enrolled"),
    [
        (False, False),
        (True, True),
    ],
)
def test_create_local_enrollment_existing_enrollment(
    user,
    existing_active,
    existing_edx_enrolled,
):
    """create_local_enrollment should be idempotent and reactivate when needed."""
    run = CourseRunFactory.create()
    existing = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        active=existing_active,
        edx_enrolled=existing_edx_enrolled,
    )

    enrollment, created = create_local_enrollment(user, run)

    assert created is False
    assert enrollment.id == existing.id
    assert enrollment.active is True
    assert enrollment.edx_enrolled is True


def test_create_local_enrollment_writes_audit_on_creation(user):
    """
    create_local_enrollment should write a CourseRunEnrollmentAudit row when a
    brand-new enrollment is created. Without this, the very first event in an
    enrollment's lifecycle would be missing from the audit table.
    """
    run = CourseRunFactory.create()

    enrollment, created = create_local_enrollment(user, run)

    assert created is True
    audit_rows = CourseRunEnrollmentAudit.objects.filter(enrollment=enrollment)
    assert audit_rows.count() == 1
    audit_row = audit_rows.first()
    assert audit_row.acting_user is None
    assert audit_row.data_after["id"] == enrollment.id
    assert audit_row.data_after["active"] is True
    assert audit_row.data_after["edx_enrolled"] is True


@pytest.mark.parametrize(
    "enrollment_mode", [EDX_DEFAULT_ENROLLMENT_MODE, EDX_ENROLLMENT_VERIFIED_MODE]
)
def test_create_run_enrollments(
    mocker, user, enrollment_mode, django_capture_on_commit_callbacks
):
    """
    create_run_enrollments should call the edX API to create enrollments, create or reactivate local
    enrollment records, and notify enrolled users via email

    In addition, there should be a ProgramEnrollment for the program that the
    course belongs to.
    """
    num_runs = 3
    runs = CourseRunFactory.create_batch(num_runs)
    # Create an existing deactivate enrollment to test that it gets reactivated
    CourseRunEnrollmentFactory.create(
        user=user,
        run=runs[0],
        change_status=ENROLL_CHANGE_STATUS_REFUNDED,
        active=False,
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    successful_enrollments, edx_request_success = create_run_enrollments(
        user, runs, mode=enrollment_mode
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        runs,
        mode=enrollment_mode,
    )

    with django_capture_on_commit_callbacks(execute=True):
        assert patched_send_enrollment_email.call_count == num_runs
        assert edx_request_success is True
        assert len(successful_enrollments) == num_runs
        enrollments = CourseRunEnrollment.objects.order_by("run__id").all()
        for run, enrollment in zip(runs, enrollments):
            assert enrollment.change_status is None
            assert enrollment.active is True
            assert enrollment.edx_enrolled is True
            assert enrollment.edx_emails_subscription is True
            assert enrollment.run == run
            assert enrollment.enrollment_mode == enrollment_mode
            patched_send_enrollment_email.assert_any_call(enrollment)


def test_create_run_enrollments_writes_audit_on_creation(mocker, user):
    """
    create_run_enrollments should write a CourseRunEnrollmentAudit row for every
    newly-created enrollment.
    """
    runs = CourseRunFactory.create_batch(2)
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    successful_enrollments, edx_request_success = create_run_enrollments(user, runs)

    assert edx_request_success is True
    assert len(successful_enrollments) == len(runs)
    for enrollment in successful_enrollments:
        audit_rows = CourseRunEnrollmentAudit.objects.filter(enrollment=enrollment)
        assert audit_rows.count() == 1, (
            f"expected exactly one audit row for the newly-created enrollment {enrollment.id}, "
            f"found {audit_rows.count()}"
        )
        audit_row = audit_rows.first()
        assert audit_row.acting_user is None
        assert audit_row.data_after["id"] == enrollment.id
        assert audit_row.data_after["active"] is True


@pytest.mark.parametrize("is_active", [True, False])
def test_create_run_enrollments_upgrade(
    mocker,
    user,
    is_active,
    program_with_empty_requirements,  # noqa: F811
):
    """
    create_run_enrollments should call the edX API to create/update enrollments, and set the enrollment mode properly
    in the event of an upgrade e.g a user moving from Audit to Verified mode
    """
    test_enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        change_status=ENROLL_CHANGE_STATUS_REFUNDED,
        active=is_active,
        edx_enrolled=True,
    )
    program_with_empty_requirements.add_requirement(test_enrollment.run.course)
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    _, edx_request_success = create_run_enrollments(
        user, runs=[test_enrollment.run], mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        [test_enrollment.run],
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )

    patched_send_enrollment_email.assert_called_once()
    assert edx_request_success is True
    test_enrollment.refresh_from_db()
    assert test_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert not ProgramEnrollment.objects.filter(
        user=user, program=program_with_empty_requirements
    ).exists()


def test_create_run_enrollments_multiple_programs(
    mocker,
    user,
    program_with_empty_requirements,  # noqa: F811
):
    """
    create_run_enrollments should enroll the user into any Programs which have the CourseRun's Course defined as a requirement or elective.

    In addition, tests to make sure a ProgramEnrollment is created for the course.
    """
    test_enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        change_status=ENROLL_CHANGE_STATUS_REFUNDED,
        active=True,
        edx_enrolled=True,
    )
    program_with_empty_requirements.add_requirement(test_enrollment.run.course)
    program2 = ProgramFactory.create()
    root_node = program2.requirements_root

    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF,
        operator_value=1,
        title="Elective Courses",
    )
    program2.add_requirement(test_enrollment.run.course)
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")  # noqa: F841
    patched_send_enrollment_email = mocker.patch(  # noqa: F841
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    create_run_enrollments(
        user, runs=[test_enrollment.run], mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    assert not ProgramEnrollment.objects.filter(
        user=user, program=program_with_empty_requirements
    ).exists()
    assert not ProgramEnrollment.objects.filter(user=user, program=program2).exists()


@pytest.mark.parametrize(
    "exception_cls", [NoEdxApiAuthError, HTTPError, RequestsConnectionError]
)
def test_create_run_enrollments_api_fail(mocker, user, exception_cls):
    """
    create_run_enrollments should log a message and still create local enrollment records when certain exceptions
    are raised if a flag is set to true

    In addition, a ProgramEnrollment should also be created.
    """
    patched_edx_enroll = mocker.patch(
        "courses.api.enroll_in_edx_course_runs", side_effect=exception_cls
    )
    patched_log_exception = mocker.patch("courses.api.log.exception")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    run = CourseRunFactory.create()
    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        [run],
        keep_failed_enrollments=True,
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        [run],
        mode=EDX_DEFAULT_ENROLLMENT_MODE,
    )
    patched_log_exception.assert_called_once()
    patched_send_enrollment_email.assert_not_called()
    assert len(successful_enrollments) == 1
    assert edx_request_success is False


@pytest.mark.parametrize("keep_failed_enrollments", [True, False])
@pytest.mark.parametrize(
    "exception_cls,inner_exception",  # noqa: PT006
    [
        [EdxApiEnrollErrorException, MockHttpError()],  # noqa: PT007
        [UnknownEdxApiEnrollException, Exception()],  # noqa: PT007
    ],
)
def test_create_run_enrollments_enroll_api_fail(  # noqa: PLR0913
    mocker,
    user,
    keep_failed_enrollments,
    exception_cls,
    inner_exception,
    program_with_empty_requirements,  # noqa: F811
):
    """
    create_run_enrollments should log a message and still create local enrollment records when an enrollment exception
    is raised if a flag is set to true
    """
    num_runs = 3
    runs = CourseRunFactory.create_batch(num_runs)
    patched_edx_enroll = mocker.patch(
        "courses.api.enroll_in_edx_course_runs",
        side_effect=exception_cls(user, runs[2], inner_exception),
    )
    patched_log_exception = mocker.patch("courses.api.log.exception")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )

    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        runs,
        keep_failed_enrollments=keep_failed_enrollments,
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        runs,
        mode=EDX_DEFAULT_ENROLLMENT_MODE,
    )
    patched_log_exception.assert_called_once()
    patched_send_enrollment_email.assert_not_called()
    expected_enrollments = 0 if not keep_failed_enrollments else num_runs
    assert len(successful_enrollments) == expected_enrollments
    assert edx_request_success is False


def test_create_run_enrollments_creation_fail(mocker, user):
    """
    create_run_enrollments should log a message and send an admin email if there's an error during the
    creation of local enrollment records
    """
    runs = CourseRunFactory.create_batch(2)
    enrollment = CourseRunEnrollmentFactory.create(run=runs[1])
    mocker.patch(
        "courses.api.CourseRunEnrollment.all_objects.get_or_create",
        side_effect=[Exception(), (enrollment, True)],
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    patched_log_exception = mocker.patch("courses.api.log.exception")
    patched_mail_api = mocker.patch("courses.api.mail_api")

    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        runs,
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        runs,
        mode=EDX_DEFAULT_ENROLLMENT_MODE,
    )
    patched_log_exception.assert_called_once()
    patched_mail_api.send_course_run_enrollment_email.assert_not_called()
    patched_mail_api.send_enrollment_failure_message.assert_called_once()
    assert successful_enrollments == [enrollment]
    assert edx_request_success is True


@pytest.mark.parametrize(
    "mode",
    [
        EDX_ENROLLMENT_AUDIT_MODE,
        EDX_ENROLLMENT_VERIFIED_MODE,
    ],
)
def test_create_program_enrollments_creation(user, mode):
    """
    create_program_enrollments should create local enrollment records for a user with no
    existing program enrollments.
    """
    num_programs = 2
    programs = ProgramFactory.create_batch(num_programs)

    successful_enrollments = create_program_enrollments(
        user, programs, enrollment_mode=mode
    )
    assert len(successful_enrollments) == num_programs
    enrollments = ProgramEnrollment.objects.filter(user=user).order_by("program__id")
    assert len(enrollments) == len(programs)
    for program, enrollment in zip(programs, enrollments):
        assert enrollment.change_status is None
        assert enrollment.active is True
        assert enrollment.program == program
        assert enrollment.enrollment_mode == mode


def test_create_program_enrollments_writes_audit_on_creation(user):
    """
    create_program_enrollments should write a ProgramEnrollmentAudit row for
    every newly-created enrollment.
    """
    programs = ProgramFactory.create_batch(2)

    successful_enrollments = create_program_enrollments(user, programs)

    assert len(successful_enrollments) == len(programs)
    for enrollment in successful_enrollments:
        audit_rows = ProgramEnrollmentAudit.objects.filter(enrollment=enrollment)
        assert audit_rows.count() == 1, (
            f"expected exactly one audit row for the newly-created enrollment {enrollment.id}, "
            f"found {audit_rows.count()}"
        )
        audit_row = audit_rows.first()
        assert audit_row.acting_user is None
        assert audit_row.data_after["id"] == enrollment.id
        assert audit_row.data_after["active"] is True


@pytest.mark.parametrize("active", [True, False])
def test_reconcile_leaves_legacy_verified_program_enrollment_alone(
    mocker, user, active
):
    """
    With no upgraded enrollment, a legacy "verified" row keeps its mode rather
    than being rewritten to audit, but is still reactivated if inactive.
    """
    mocker.patch("courses.api._verify_exports_compliance_for_enrollment")
    legacy_program, other_program = ProgramFactory.create_batch(2)
    legacy = ProgramEnrollmentFactory.create(
        user=user,
        program=legacy_program,
        enrollment_mode="verified",
        active=active,
        change_status=None if active else ENROLL_CHANGE_STATUS_UNENROLLED,
    )

    reconcile_verified_program_enrollments(
        user, "course-v1:a+b+c", legacy_program, [], [legacy_program, other_program]
    )

    legacy.refresh_from_db()
    assert legacy.enrollment_mode == "verified"
    assert legacy.active
    assert (
        ProgramEnrollment.objects.get(user=user, program=other_program).enrollment_mode
        == EDX_ENROLLMENT_AUDIT_MODE
    )


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("change_status", [None, *ALL_ENROLL_CHANGE_STATUSES])
def test_create_program_enrollments_reactivation(user, active, change_status):
    """
    create_program_enrollments should reactivate existing enrollments when change_status
    is not None, irrespective of active=True/False.
    """
    program = ProgramFactory.create()
    ProgramEnrollmentFactory.create(
        user=user,
        program=program,
        change_status=change_status,
        active=active,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
    )

    successful_enrollments = create_program_enrollments(
        user,
        [program],
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
    )

    assert len(successful_enrollments) == 1
    enrollment = ProgramEnrollment.all_objects.get(user=user, program=program)
    expected_active = True if change_status is not None else active
    assert enrollment.change_status is None
    assert enrollment.active is expected_active


def test_create_program_enrollments_creation_fail(mocker, user):
    """
    create_program_enrollments should log a message and send an admin email if there's an error during the
    creation of local enrollment records
    """
    programs = ProgramFactory.create_batch(2)
    # Use .create() (not .build()) so the enrollment has a primary key.
    # `create_program_enrollments` now calls `enrollment.save_and_log(None)`
    # when get_or_create reports created=True, which writes an audit row
    # via a ForeignKey to the enrollment and therefore requires a saved PK.
    enrollment = ProgramEnrollmentFactory.create(user=user, program=programs[1])
    mocker.patch(
        "courses.api.ProgramEnrollment.all_objects.get_or_create",
        side_effect=[Exception(), (enrollment, True)],
    )
    patched_log_exception = mocker.patch("courses.api.log.exception")
    patched_mail_api = mocker.patch("courses.api.mail_api")

    successful_enrollments = create_program_enrollments(
        user,
        programs,
    )
    patched_log_exception.assert_called_once()
    patched_mail_api.send_enrollment_failure_message.assert_called_once()
    assert successful_enrollments == [enrollment]


class TestUpgradeAuditRunEnrollmentsForProgramPurchase:
    """Tests for upgrade_audit_run_enrollments_for_program_purchase"""

    @pytest.fixture
    def program_setup(self, user, program_with_empty_requirements):  # noqa: F811
        """Set up a program with a course run the user is enrolled in."""
        program = program_with_empty_requirements
        run = CourseRunFactory.create()
        program.add_requirement(run.course)
        return SimpleNamespace(program=program, run=run, user=user)

    def test_upgrades_audit_enrollment(self, mocker, program_setup):
        """Eligible audit-track enrollments are upgraded to verified."""
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert len(result) == 1
        enrollment = result[0]
        enrollment.refresh_from_db()
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE

    def test_skips_country_blocked_run(self, mocker, program_setup):
        """A blocked course is left on audit instead of failing the whole upgrade."""
        BlockedCountryFactory.create(
            course=program_setup.run.course,
            country=program_setup.user.legal_address.country,
        )
        enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []
        enrollment.refresh_from_db()
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE

    def test_skips_verified_enrollment(self, mocker, program_setup):
        """Existing verified-track enrollments are left unchanged."""
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_skips_inactive_enrollment(self, mocker, program_setup):
        """Inactive audit enrollments are not upgraded."""
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=False,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_skips_past_upgrade_deadline(self, mocker, program_setup, dates):
        """Runs whose upgrade deadline has passed are skipped."""
        program_setup.run.upgrade_deadline = dates.past_10_days
        program_setup.run.save()
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_upgrades_when_no_upgrade_deadline(self, mocker, program_setup):
        """Runs with no upgrade deadline are eligible."""
        program_setup.run.upgrade_deadline = None
        program_setup.run.save()
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert len(result) == 1

    def test_skips_non_live_run(self, mocker, program_setup):
        """Runs that are not live are skipped."""
        program_setup.run.live = False
        program_setup.run.save()
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_skips_audit_only_run(self, mocker, program_setup):
        """Runs without a verified enrollment mode are skipped."""
        from courses.factories import EnrollmentModeFactory  # noqa: PLC0415

        program_setup.run.enrollment_modes.set(
            [EnrollmentModeFactory(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)]
        )
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_upgrades_only_program_courses(self, mocker, user, program_setup):
        """Only runs belonging to the purchased program's courses are upgraded."""
        unrelated_run = CourseRunFactory.create()
        CourseRunEnrollmentFactory.create(
            user=user,
            run=unrelated_run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            user, program_setup.program
        )

        assert result == []

    def test_returns_empty_when_no_enrollments(self, mocker, program_setup):
        """Returns empty list when user has no course run enrollments in the program."""
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == []

    def test_mixed_enrollments_upgrades_only_audit(
        self,
        mocker,
        user,
        program_with_empty_requirements,  # noqa: F811
    ):
        """When the user has a mix of audit and verified enrollments, only audit ones are upgraded."""
        program = program_with_empty_requirements
        audit_run = CourseRunFactory.create()
        verified_run = CourseRunFactory.create()
        program.add_requirement(audit_run.course)
        program.add_requirement(verified_run.course)

        CourseRunEnrollmentFactory.create(
            user=user,
            run=audit_run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )
        verified_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=verified_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        result = upgrade_audit_run_enrollments_for_program_purchase(user, program)

        assert len(result) == 1
        assert result[0].run == audit_run
        verified_enrollment.refresh_from_db()
        assert verified_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE

    @pytest.mark.parametrize("run_has_product", [True, False])
    def test_upgrade_creates_program_order(
        self, mocker, program_setup, run_has_product
    ):
        """
        Each upgrade is backed by a fulfilled zero-value order redeeming the
        program's discount, unless the run can't be purchased, in which case
        the enrollment is upgraded without one.
        """
        mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
        with reversion.create_revision():
            ProductFactory.create(purchasable_object=program_setup.program)
            if run_has_product:
                ProductFactory.create(purchasable_object=program_setup.run)
        ProgramEnrollmentFactory.create(
            user=program_setup.user,
            program=program_setup.program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == [enrollment]
        enrollment.refresh_from_db()
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        paid_run = PaidCourseRun.objects.filter(
            user=program_setup.user, course_run=program_setup.run
        ).first()
        if not run_has_product:
            assert paid_run is None
            return
        assert paid_run.order.state == OrderStatus.FULFILLED
        assert paid_run.order.total_price_paid == 0
        assert (
            paid_run.order.discounts.get().redeemed_discount.discount_code.startswith(
                program_setup.program.readable_id
            )
        )

    def test_inactive_program_product_does_not_interrupt_paid_order_fulfillment(
        self, mocker, program_setup
    ):
        """An inactive program product falls back to the orderless enrollment upgrade."""
        mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
        with reversion.create_revision():
            program_product = ProductFactory.create(
                purchasable_object=program_setup.program
            )
            ProductFactory.create(purchasable_object=program_setup.run)
        program_product.is_active = False
        program_product.save()
        ProgramEnrollmentFactory.create(
            user=program_setup.user,
            program=program_setup.program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            active=True,
        )

        result = upgrade_audit_run_enrollments_for_program_purchase(
            program_setup.user, program_setup.program
        )

        assert result == [enrollment]
        enrollment.refresh_from_db()
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert not PaidCourseRun.objects.filter(
            user=program_setup.user, course_run=program_setup.run
        ).exists()
        assert not Order.objects.filter(purchaser=program_setup.user).exists()


class TestDowngradeProgramEnrollmentAndVerifiedRuns:
    """Tests for downgrade_program_enrollment_and_verified_runs"""

    @pytest.fixture
    def program_setup(self, user, program_with_empty_requirements):  # noqa: F811
        """Set up a program with a verified program enrollment and one course run."""
        program = program_with_empty_requirements
        run = CourseRunFactory.create()
        program.add_requirement(run.course)
        program_enrollment = ProgramEnrollmentFactory.create(
            user=user,
            program=program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        return SimpleNamespace(
            program=program,
            run=run,
            user=user,
            program_enrollment=program_enrollment,
        )

    @staticmethod
    def _paid_course_run(
        user,
        run,
        *,
        total_price_paid,
        discount_code=None,
        redemption_type=REDEMPTION_TYPE_INTERNAL,
    ):
        """
        Create a fulfilled PaidCourseRun for run/user at the given amount.

        If discount_code is given, the order redeems a Discount with that
        code (used to simulate program-linked vs. unrelated $0 orders). The
        discount is internal, like a program's, unless redemption_type says
        otherwise.
        """
        order = OrderFactory.create(
            purchaser=user,
            state=OrderStatus.FULFILLED,
            total_price_paid=total_price_paid,
        )
        if discount_code is not None:
            discount = InternalDiscountFactory.create(
                discount_code=discount_code, redemption_type=redemption_type
            )
            DiscountRedemptionFactory.create(
                redeemed_by=user,
                redeemed_discount=discount,
                redeemed_order=order,
            )
        return PaidCourseRun.objects.create(user=user, course_run=run, order=order)

    def test_downgrades_verified_program_enrollment(self, mocker, program_setup):
        """A verified ProgramEnrollment is downgraded to audit."""
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        downgraded_enrollment, _ = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_enrollment == program_setup.program_enrollment
        program_setup.program_enrollment.refresh_from_db()
        assert (
            program_setup.program_enrollment.enrollment_mode
            == EDX_ENROLLMENT_AUDIT_MODE
        )
        assert (
            program_setup.program_enrollment.change_status
            == ENROLL_CHANGE_STATUS_REFUNDED
        )
        assert program_setup.program_enrollment.active is True

    def test_downgrades_auto_upgraded_run_enrollment(self, mocker, program_setup):
        """
        A course-run enrollment verified only via the free program-purchase
        auto-upgrade (no PaidCourseRun at all) is downgraded.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == [run_enrollment]
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert run_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
        assert run_enrollment.active is True

    def test_unenrolls_run_without_audit_track(self, mocker, program_setup):
        """A verified run with no audit mode is unenrolled, not downgraded."""
        program_setup.run.enrollment_modes.filter(
            mode_slug=EDX_ENROLLMENT_AUDIT_MODE
        ).delete()
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        mocker.patch("courses.api.unenroll_edx_course_run")
        mocker.patch("courses.api.mail_api.send_course_run_unenrollment_email")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.active is False
        assert run_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED

    def test_unenrolled_run_without_audit_track_refunds_program_order(
        self, mocker, program_setup
    ):
        """The $0 program order is refunded when the run is unenrolled, too."""
        program_setup.run.enrollment_modes.filter(
            mode_slug=EDX_ENROLLMENT_AUDIT_MODE
        ).delete()
        CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        mocker.patch("courses.api.unenroll_edx_course_run")
        mocker.patch("courses.api.mail_api.send_course_run_unenrollment_email")

        downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.REFUNDED

    @pytest.mark.parametrize("has_audit_track", [True, False])
    def test_program_order_refund_rolls_back_with_enrollment_change(
        self, mocker, program_setup, has_audit_track
    ):
        """
        The $0 program order is refunded in the same transaction as the
        enrollment change. If it committed first, checkout could sell the run
        again and the enrollment change would then hit the new purchase.
        """
        if not has_audit_track:
            program_setup.run.enrollment_modes.filter(
                mode_slug=EDX_ENROLLMENT_AUDIT_MODE
            ).delete()
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        failing_target = (
            "courses.api.create_run_enrollments"
            if has_audit_track
            else "courses.api.deactivate_run_enrollment"
        )
        mocker.patch(failing_target, side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            downgrade_program_enrollment_and_verified_runs(
                program_setup.user, program_setup.program
            )

        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.FULFILLED
        assert not paid_run.order.transactions.filter(
            transaction_type=TRANSACTION_TYPE_REFUND
        ).exists()
        assert PaidCourseRun.fulfilled_paid_course_run_exists(
            program_setup.user, program_setup.run
        )
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE

    def test_downgrades_run_in_nested_program(self, mocker, program_setup):
        """Runs in programs nested in the purchased program are downgraded too."""
        nested_program = ProgramFactory.create()
        nested_run = CourseRunFactory.create()
        nested_program.add_requirement(nested_run.course)
        program_setup.program.add_program_requirement(nested_program)
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=nested_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == [run_enrollment]
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE

    @pytest.fixture
    def nested_setup(self, program_setup):
        """Add a nested program, with one run, under the purchased program."""
        nested_program = ProgramFactory.create()
        nested_run = CourseRunFactory.create()
        nested_program.add_requirement(nested_run.course)
        program_setup.program.add_program_requirement(nested_program)
        program_setup.nested_program = nested_program
        program_setup.nested_run = nested_run
        return program_setup

    def test_downgrades_nested_program_enrollment(self, mocker, nested_setup):
        """An upgraded nested ProgramEnrollment is downgraded to audit."""
        nested_enrollment = ProgramEnrollmentFactory.create(
            user=nested_setup.user,
            program=nested_setup.nested_program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.program
        )

        nested_enrollment.refresh_from_db()
        assert nested_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert nested_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
        assert nested_enrollment.active is True

    def test_deactivates_nested_program_enrollment_without_audit_track(
        self, mocker, nested_setup
    ):
        """An upgraded nested ProgramEnrollment with no audit mode is deactivated."""
        nested_setup.nested_program.enrollment_modes.filter(
            mode_slug=EDX_ENROLLMENT_AUDIT_MODE
        ).delete()
        nested_enrollment = ProgramEnrollmentFactory.create(
            user=nested_setup.user,
            program=nested_setup.nested_program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.program
        )

        nested_enrollment.refresh_from_db()
        assert nested_enrollment.active is False
        assert nested_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED

    def test_preserves_independently_purchased_nested_program(
        self, mocker, nested_setup
    ):
        """A nested program bought separately stays upgraded."""
        nested_enrollment = ProgramEnrollmentFactory.create(
            user=nested_setup.user,
            program=nested_setup.nested_program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )
        PaidProgram.objects.create(
            user=nested_setup.user,
            program=nested_setup.nested_program,
            order=OrderFactory.create(
                purchaser=nested_setup.user, state=OrderStatus.FULFILLED
            ),
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.program
        )

        nested_enrollment.refresh_from_db()
        assert nested_enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE

    def test_preserves_run_in_independently_purchased_nested_program(
        self, mocker, nested_setup
    ):
        """
        Refunding the parent leaves runs of a separately bought nested
        program verified, even when their only order is a $0 program-linked one.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=nested_setup.user,
            run=nested_setup.nested_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            nested_setup.user,
            nested_setup.nested_run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{nested_setup.nested_program.readable_id}-{uuid4()}",
        )
        PaidProgram.objects.create(
            user=nested_setup.user,
            program=nested_setup.nested_program,
            order=OrderFactory.create(
                purchaser=nested_setup.user, state=OrderStatus.FULFILLED
            ),
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert run_enrollment.active is True
        # The nested program still entitles the learner, so its order stays.
        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.FULFILLED

    def test_preserves_run_covered_by_paid_parent_program(self, mocker, nested_setup):
        """Refunding a nested program leaves its runs verified while a paid parent covers them."""
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=nested_setup.user,
            run=nested_setup.nested_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        PaidProgram.objects.create(
            user=nested_setup.user,
            program=nested_setup.program,
            order=OrderFactory.create(
                purchaser=nested_setup.user, state=OrderStatus.FULFILLED
            ),
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.nested_program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE

    def test_downgrades_nested_program_zero_value_run(self, mocker, nested_setup):
        """A $0 order redeeming the nested program's discount is program-linked."""
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=nested_setup.user,
            run=nested_setup.nested_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        self._paid_course_run(
            nested_setup.user,
            nested_setup.nested_run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{nested_setup.nested_program.readable_id}-{uuid4()}",
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            nested_setup.user, nested_setup.program
        )

        assert downgraded_runs == [run_enrollment]

    def test_downgrade_skips_export_compliance_check(self, mocker, program_setup):
        """A declined export check doesn't block downgrading the enrollment."""
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        verify = mocker.patch(
            "courses.api._verify_exports_compliance_for_enrollment",
            side_effect=ExportComplianceError(program_setup.user, "DENY", "100"),
        )

        downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        verify.assert_not_called()
        program_setup.program_enrollment.refresh_from_db()
        assert program_setup.program_enrollment.enrollment_mode == (
            EDX_ENROLLMENT_AUDIT_MODE
        )

    def test_run_downgrade_skips_export_compliance_check(
        self, settings, mocker, program_setup
    ):
        """
        A declined export check doesn't block downgrading the program's
        verified course-run enrollments either.
        """
        settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        ExportComplianceLogFactory.create(
            user=program_setup.user, decision=ExportComplianceDecision.DECLINED
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
        patched_verify = mocker.patch("courses.api.verify_user_with_exports")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        patched_verify.assert_not_called()
        assert downgraded_runs == [run_enrollment]
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE

    def test_downgrades_zero_value_verified_run_enrollment(
        self, mocker, django_capture_on_commit_callbacks, program_setup
    ):
        """
        A course-run enrollment backed by a PaidCourseRun whose order was
        fulfilled at $0 by redeeming *this program's* internal enrollment-code
        discount (create_verified_program_course_run_enrollment's
        program-linked checkout) is still downgraded - a PaidCourseRun
        existing is not, by itself, proof of an independent purchase.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
        mock_refund_email = mocker.patch(
            "ecommerce.models.send_order_refund_email.delay"
        )

        with django_capture_on_commit_callbacks(execute=True):
            _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
                program_setup.user, program_setup.program
            )

        assert downgraded_runs == [run_enrollment]
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert run_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
        assert run_enrollment.active is True
        # The $0 program order is refunded, so the learner can buy the run,
        # but the PaidCourseRun stays as the record of what the order paid for.
        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.REFUNDED
        refund = paid_run.order.transactions.get(
            transaction_type=TRANSACTION_TYPE_REFUND
        )
        assert refund.amount == 0
        assert (
            refund.reason == f"Program {program_setup.program.readable_id} was refunded"
        )
        assert PaidCourseRun.objects.filter(pk=paid_run.pk).exists()
        assert not PaidCourseRun.fulfilled_paid_course_run_exists(
            program_setup.user, program_setup.run
        )
        # The program refund emails the learner; the $0 order doesn't too.
        mock_refund_email.assert_not_called()

    def test_preserves_independently_purchased_run_enrollment(
        self, mocker, program_setup
    ):
        """
        A course-run enrollment backed by a PaidCourseRun whose order was
        genuinely paid (total_price_paid > 0) is left verified.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user, program_setup.run, total_price_paid=Decimal("100.00")
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert run_enrollment.change_status is None
        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.FULFILLED
        assert PaidCourseRun.objects.filter(pk=paid_run.pk).exists()

    def test_preserves_zero_value_run_enrollment_with_unrelated_discount(
        self, mocker, program_setup
    ):
        """
        A course-run enrollment backed by a PaidCourseRun whose order was
        fulfilled at $0 by redeeming some other discount (not this program's
        internal enrollment code) is left verified - it wasn't upgraded
        because of this program purchase, so it shouldn't be downgraded
        because of this program's refund.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code="UNRELATED-FLEXIBLE-PRICING-DISCOUNT",
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.FULFILLED

    @pytest.fixture
    def shared_run_setup(self, program_setup):
        """
        Two unrelated programs that both cover program_setup.run. The learner
        bought both, and enrolled in the run through a $0 order funded by the
        first program.
        """
        other_program = ProgramFactory.create()
        other_program.add_requirement(program_setup.run.course)
        user = program_setup.user
        program_order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
        PaidProgram.objects.create(
            user=user, program=program_setup.program, order=program_order
        )
        other_program_order = OrderFactory.create(
            purchaser=user, state=OrderStatus.FULFILLED
        )
        PaidProgram.objects.create(
            user=user, program=other_program, order=other_program_order
        )
        ProgramEnrollmentFactory.create(
            user=user,
            program=other_program,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        )
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        funded_run = self._paid_course_run(
            user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        return SimpleNamespace(
            **vars(program_setup),
            other_program=other_program,
            program_order=program_order,
            other_program_order=other_program_order,
            run_enrollment=run_enrollment,
            funded_order=funded_run.order,
        )

    def test_refunding_both_programs_covering_run_releases_funded_order(
        self, mocker, shared_run_setup
    ):
        """
        Refunding the program that funded the $0 order leaves the run alone
        while the other program covers it. Refunding the other program then
        treats that order as orphaned, not as an independent purchase: the run
        is downgraded, the order is refunded and the learner can buy the run
        on their own.
        """
        setup = shared_run_setup
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        Order.objects.filter(pk=setup.program_order.pk).update(
            state=OrderStatus.REFUNDED
        )
        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            setup.user, setup.program
        )

        assert downgraded_runs == []
        setup.run_enrollment.refresh_from_db()
        assert setup.run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        setup.funded_order.refresh_from_db()
        assert setup.funded_order.state == OrderStatus.FULFILLED

        Order.objects.filter(pk=setup.other_program_order.pk).update(
            state=OrderStatus.REFUNDED
        )
        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            setup.user, setup.other_program
        )

        assert downgraded_runs == [setup.run_enrollment]
        setup.run_enrollment.refresh_from_db()
        assert setup.run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        setup.funded_order.refresh_from_db()
        assert setup.funded_order.state == OrderStatus.REFUNDED
        assert not PaidCourseRun.fulfilled_paid_course_run_exists(setup.user, setup.run)

    def test_program_funded_order_kept_while_its_program_is_paid(
        self, mocker, shared_run_setup
    ):
        """
        Refunding the program that didn't fund the $0 order leaves the order
        and the run alone: the funding program is still paid for.
        """
        setup = shared_run_setup
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        Order.objects.filter(pk=setup.other_program_order.pk).update(
            state=OrderStatus.REFUNDED
        )

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            setup.user, setup.other_program
        )

        assert downgraded_runs == []
        setup.run_enrollment.refresh_from_db()
        assert setup.run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        setup.funded_order.refresh_from_db()
        assert setup.funded_order.state == OrderStatus.FULFILLED

    def test_program_funded_order_kept_while_parent_of_its_program_is_paid(
        self, mocker, program_setup
    ):
        """
        A $0 order funded by a program the learner didn't buy, but which is
        nested in a program they did buy, is still backed by a purchase.
        Refunding an unrelated program that covers the run leaves it alone,
        even when the course has left the parent's tree.
        """
        user = program_setup.user
        parent_program = ProgramFactory.create()
        parent_program.add_program_requirement(program_setup.program)
        PaidProgram.objects.create(
            user=user,
            program=parent_program,
            order=OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED),
        )
        other_program = ProgramFactory.create()
        other_program.add_requirement(program_setup.run.course)
        # The run's course was dropped from the funding program, so no paid
        # program covers it any more; only the order's program link remains.
        program_setup.program.get_requirements_root().get_descendants().filter(
            course=program_setup.run.course
        ).delete()
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        funded_run = self._paid_course_run(
            user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program_setup.program.readable_id}-{uuid4()}",
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            user, other_program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        funded_run.order.refresh_from_db()
        assert funded_run.order.state == OrderStatus.FULFILLED

    def test_standalone_order_keeps_run_with_orphaned_program_order(
        self, mocker, shared_run_setup
    ):
        """
        A standalone purchase of the run keeps it verified even when the
        program-funded order beside it has lost both programs. The orphaned
        order is left as it is, since no access is taken away.
        """
        setup = shared_run_setup
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        standalone_run = self._paid_course_run(
            setup.user, setup.run, total_price_paid=Decimal("100.00")
        )
        Order.objects.filter(
            pk__in=[setup.program_order.pk, setup.other_program_order.pk]
        ).update(state=OrderStatus.REFUNDED)

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            setup.user, setup.other_program
        )

        assert downgraded_runs == []
        setup.run_enrollment.refresh_from_db()
        assert setup.run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        standalone_run.order.refresh_from_db()
        assert standalone_run.order.state == OrderStatus.FULFILLED

    @pytest.mark.parametrize(
        ("code_suffix", "redemption_type"),
        [
            # Bulk-generated with the readable_id and a dash as the prefix, so
            # it has the program code's shape, but learners can redeem it.
            ("-{uuid}", REDEMPTION_TYPE_UNLIMITED),
            # Internal, but not a code create_verified_program_discount makes.
            ("-SPRING", REDEMPTION_TYPE_INTERNAL),
            ("{uuid}", REDEMPTION_TYPE_INTERNAL),
            # Another program's code, whose readable_id starts with this one's.
            ("-2-{uuid}", REDEMPTION_TYPE_INTERNAL),
            ("2-{uuid}", REDEMPTION_TYPE_INTERNAL),
            # The program's code with something after it.
            ("-{uuid}-extra", REDEMPTION_TYPE_INTERNAL),
        ],
    )
    def test_preserves_zero_value_run_enrollment_with_lookalike_program_code(
        self, mocker, program_setup, code_suffix, redemption_type
    ):
        """
        A $0 order whose discount code only starts with the program's
        readable_id isn't the program's. Its run stays verified and the order
        stays fulfilled.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        paid_run = self._paid_course_run(
            program_setup.user,
            program_setup.run,
            total_price_paid=Decimal("0.00"),
            discount_code=program_setup.program.readable_id
            + code_suffix.format(uuid=uuid4()),
            redemption_type=redemption_type,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert run_enrollment.active is True
        paid_run.order.refresh_from_db()
        assert paid_run.order.state == OrderStatus.FULFILLED
        assert PaidCourseRun.objects.filter(pk=paid_run.pk).exists()

    @pytest.mark.parametrize(
        "is_b2b_enrollment",
        [
            True,
            False,
        ],
    )
    def test_preserves_b2b_run_enrollment(
        self, mocker, program_setup, is_b2b_enrollment
    ):
        """A verified enrollment in a B2B-contracted run is left alone if it's B2B."""
        contract = ContractPageFactory.create()
        program_setup.run.b2b_contracts.add(contract)
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
            b2b_contract=contract if is_b2b_enrollment else None,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        if is_b2b_enrollment:
            assert downgraded_runs == []
            run_enrollment.refresh_from_db()
            assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
            assert run_enrollment.change_status is None
        else:
            assert run_enrollment in downgraded_runs
            run_enrollment.refresh_from_db()
            assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
            assert run_enrollment.change_status is not None

    def test_leaves_inactive_program_enrollment_alone(self, mocker, program_setup):
        """
        An already-inactive ProgramEnrollment (learner unenrolled entirely
        before the refund) is not reactivated/downgraded.
        """
        program_setup.program_enrollment.active = False
        program_setup.program_enrollment.change_status = ENROLL_CHANGE_STATUS_UNENROLLED
        program_setup.program_enrollment.save()
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        downgraded_enrollment, _ = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_enrollment is None
        program_setup.program_enrollment.refresh_from_db()
        assert program_setup.program_enrollment.active is False
        assert (
            program_setup.program_enrollment.enrollment_mode
            == PROGRAM_ENROLLMENT_UPGRADE_MODE
        )
        assert (
            program_setup.program_enrollment.change_status
            == ENROLL_CHANGE_STATUS_UNENROLLED
        )

    def test_leaves_inactive_run_enrollment_alone(self, mocker, program_setup):
        """
        An already-inactive CourseRunEnrollment (learner unenrolled from the
        course before the refund) is not reactivated/downgraded.
        """
        run_enrollment = CourseRunEnrollmentFactory.create(
            user=program_setup.user,
            run=program_setup.run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=False,
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            program_setup.user, program_setup.program
        )

        assert downgraded_runs == []
        run_enrollment.refresh_from_db()
        assert run_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert run_enrollment.change_status is None

    def test_mixed_runs_downgrades_only_the_unpaid_ones(
        self,
        mocker,
        user,
        program_with_empty_requirements,  # noqa: F811
    ):
        """
        Of three verified course-run enrollments in the same program - one
        independently paid for, one auto-upgraded for free, and one verified
        via a $0 program-linked order - only the latter two downgrade.
        """
        program = program_with_empty_requirements
        paid_run = CourseRunFactory.create()
        free_run = CourseRunFactory.create()
        zero_value_run = CourseRunFactory.create()
        program.add_requirement(paid_run.course)
        program.add_requirement(free_run.course)
        program.add_requirement(zero_value_run.course)
        ProgramEnrollmentFactory.create(
            user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
        )

        paid_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=paid_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        free_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=free_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        zero_value_enrollment = CourseRunEnrollmentFactory.create(
            user=user,
            run=zero_value_run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        )
        self._paid_course_run(user, paid_run, total_price_paid=Decimal("100.00"))
        self._paid_course_run(
            user,
            zero_value_run,
            total_price_paid=Decimal("0.00"),
            discount_code=f"{program.readable_id}-{uuid4()}",
        )
        mocker.patch("courses.api.enroll_in_edx_course_runs")
        mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

        _, downgraded_runs = downgrade_program_enrollment_and_verified_runs(
            user, program
        )

        assert {enrollment.run for enrollment in downgraded_runs} == {
            free_run,
            zero_value_run,
        }
        paid_enrollment.refresh_from_db()
        free_enrollment.refresh_from_db()
        zero_value_enrollment.refresh_from_db()
        assert paid_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        assert free_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert zero_value_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert paid_enrollment.change_status is None
        assert free_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
        assert zero_value_enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED


def test_create_run_enrollments_verifies_exports_for_verified_mode(
    mocker, user, django_capture_on_commit_callbacks
):
    """Verified course enrollments should require an accepted export check."""
    run = CourseRunFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with django_capture_on_commit_callbacks(execute=True):
        successful_enrollments, edx_request_success = create_run_enrollments(
            user, [run], mode=EDX_ENROLLMENT_VERIFIED_MODE
        )

    patched_verify.assert_called_once_with(user, run)
    patched_edx_enroll.assert_called_once_with(
        user,
        [run],
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )
    assert edx_request_success is True
    assert len(successful_enrollments) == 1


def test_create_run_enrollments_verifies_exports_for_audit_mode(mocker, user):
    """Audit course enrollments should also require an accepted export check."""
    run = CourseRunFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    create_run_enrollments(user, [run], mode=EDX_ENROLLMENT_AUDIT_MODE)

    patched_verify.assert_called_once_with(user, run)
    patched_edx_enroll.assert_called_once()


def test_create_run_enrollments_rejects_nonaccepted_exports(mocker, user):
    """Verified course enrollments should fail closed when exports are not accepted."""
    run = CourseRunFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="REJECT",
            reason_code=102,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")

    with pytest.raises(
        ExportComplianceError, match="Export compliance check did not accept"
    ):
        create_run_enrollments(user, [run], mode=EDX_ENROLLMENT_VERIFIED_MODE)

    patched_verify.assert_called_once_with(user, run)
    patched_edx_enroll.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_create_run_enrollments_skips_exports_check_when_feature_disabled(
    settings, mocker, user
):
    """The export compliance check should be skipped entirely when the feature flag is off."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = False
    run = CourseRunFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="REJECT",
            reason_code=102,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")

    successful_enrollments, _ = create_run_enrollments(
        user, [run], mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    patched_verify.assert_not_called()
    patched_edx_enroll.assert_called_once()
    assert len(successful_enrollments) == 1


# [True] pins the bypass; [False] pins that the warning still fires.
@pytest.mark.parametrize("compliance_enabled", [True, False])
def test_create_run_enrollments_skips_exports_check_when_requested(
    settings, mocker, caplog, user, compliance_enabled
):
    """skip_compliance_check=True bypasses the check and logs the warning."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = compliance_enabled
    run = CourseRunFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="REJECT",
            reason_code=102,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with caplog.at_level(logging.WARNING, logger="courses.api"):
        successful_enrollments, _ = create_run_enrollments(
            user, [run], mode=EDX_ENROLLMENT_AUDIT_MODE, skip_compliance_check=True
        )

    patched_verify.assert_not_called()
    patched_edx_enroll.assert_called_once()
    assert len(successful_enrollments) == 1
    assert any(
        record.name == "courses.api"
        and record.levelno == logging.WARNING
        and record.getMessage()
        == f"Skipping export compliance check for user={user.id} run={run.courseware_id}"
        for record in caplog.records
    )


def test_skip_export_compliance_check_context(settings, mocker, caplog, user):
    """
    Inside skip_export_compliance_check(), run and program enrollments skip the
    check and log it. Afterwards, the check runs again.
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    run, other_run = CourseRunFactory.create_batch(2)
    program = ProgramFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="REJECT", reason_code=102, request_id="req-123", raw={}
        ),
    )
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with (
        caplog.at_level(logging.WARNING, logger="courses.api"),
        skip_export_compliance_check(),
    ):
        run_enrollments, _ = create_run_enrollments(
            user, [run], mode=EDX_ENROLLMENT_AUDIT_MODE
        )
        program_enrollments = create_program_enrollments(user, [program])

    patched_verify.assert_not_called()
    assert len(run_enrollments) == 1
    assert len(program_enrollments) == 1
    assert (
        f"Skipping export compliance check for user={user.id} courseware_object={run}"
        in caplog.messages
    )

    with pytest.raises(ExportComplianceError):
        create_run_enrollments(user, [other_run], mode=EDX_ENROLLMENT_AUDIT_MODE)
    patched_verify.assert_called_once()


def test_skip_export_compliance_check_resets_after_error():
    """The skip ends with the block, even when the block raises."""
    with pytest.raises(RuntimeError), skip_export_compliance_check():
        raise RuntimeError

    assert _export_compliance_check_skipped.get() is False
    assert _unresolved_decline_blocks_skipped_check.get() is False


@pytest.mark.parametrize("block_unresolved_decline", [True, False])
def test_skip_export_compliance_check_unresolved_decline(
    settings, mocker, user, block_unresolved_decline
):
    """
    With block_unresolved_decline, an unresolved DECLINED still blocks run and
    program enrollments, from the stored log and without calling CyberSource.
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    decline = ExportComplianceLogFactory.create(
        user=user, decision=ExportComplianceDecision.DECLINED, reason_code="DECL"
    )
    run = CourseRunFactory.create()
    program = ProgramFactory.create()
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with skip_export_compliance_check(
        block_unresolved_decline=block_unresolved_decline
    ):
        if block_unresolved_decline:
            with pytest.raises(ExportComplianceError) as exc_info:
                create_run_enrollments(user, [run], mode=EDX_ENROLLMENT_AUDIT_MODE)
            assert exc_info.value.decision == decline.decision
            assert exc_info.value.reason_code == "DECL"
            with pytest.raises(ExportComplianceError):
                create_program_enrollments(user, [program])
        else:
            create_run_enrollments(user, [run], mode=EDX_ENROLLMENT_AUDIT_MODE)
            create_program_enrollments(user, [program])

    patched_verify.assert_not_called()
    assert CourseRunEnrollment.objects.filter(user=user, run=run).exists() is (
        not block_unresolved_decline
    )


def test_create_run_enrollments_skip_enrollment_emails(
    mocker, user, django_capture_on_commit_callbacks
):
    """skip_enrollment_emails=True suppresses both the new-enrollment email
    and the reactivation email, without affecting the enrollments created.
    """
    new_run, reactivated_run = CourseRunFactory.create_batch(2)
    CourseRunEnrollmentFactory.create(
        user=user,
        run=reactivated_run,
        change_status=ENROLL_CHANGE_STATUS_REFUNDED,
        active=False,
    )
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    patched_subscribe_emails = mocker.patch(
        "courses.tasks.subscribe_edx_course_emails.delay"
    )

    with django_capture_on_commit_callbacks(execute=True):
        successful_enrollments, edx_request_success = create_run_enrollments(
            user, [new_run, reactivated_run], skip_enrollment_emails=True
        )

    assert edx_request_success is True
    assert len(successful_enrollments) == 2
    patched_send_enrollment_email.assert_not_called()
    patched_subscribe_emails.assert_not_called()


def test_create_run_enrollments_raises_for_blocked_country(mocker, user):
    """create_run_enrollments should raise CountryBlockedError before calling edX when the user's country is blocked."""
    run = CourseRunFactory.create()
    BlockedCountryFactory.create(course=run.course, country=user.legal_address.country)
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")

    with pytest.raises(CountryBlockedError):
        create_run_enrollments(user, [run])

    patched_edx_enroll.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_create_run_enrollments_raises_when_later_run_blocked(mocker, user):
    """Every run is screened, not just the first one."""
    run1, run2 = CourseRunFactory.create_batch(2)
    BlockedCountryFactory.create(course=run2.course, country=user.legal_address.country)
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")

    with pytest.raises(CountryBlockedError):
        create_run_enrollments(user, [run1, run2])

    patched_edx_enroll.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=user).exists()


def test_create_run_enrollments_skips_country_check_when_requested(
    mocker, user, django_capture_on_commit_callbacks
):
    """skip_country_block_check bypasses the country block."""
    run = CourseRunFactory.create()
    BlockedCountryFactory.create(course=run.course, country=user.legal_address.country)
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with django_capture_on_commit_callbacks(execute=True):
        successful_enrollments, _ = create_run_enrollments(
            user, [run], skip_country_block_check=True
        )

    assert len(successful_enrollments) == 1


def test_downgrade_learner_skips_country_block(mocker, user):
    """
    Downgrades must still work for a learner whose country is blocked
    or who can't be export-compliance screened, and never send an enrollment
    email.
    """
    run = CourseRunFactory.create()
    BlockedCountryFactory.create(course=run.course, country=user.legal_address.country)
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    patched_create = mocker.patch(
        "courses.api.create_run_enrollments", return_value=([enrollment], True)
    )

    downgrade_learner(enrollment)

    assert patched_create.call_args.kwargs["skip_country_block_check"] is True
    assert patched_create.call_args.kwargs["skip_compliance_check"] is True
    assert patched_create.call_args.kwargs["skip_enrollment_emails"] is True


def test_country_blocked_error_message(user):
    """The exception stringifies to a readable message."""
    course = CourseFactory.create()
    message = str(CountryBlockedError(user, course))
    assert course.readable_id in message
    assert str(user.id) in message


def test_create_run_enrollments_allows_when_country_not_blocked(
    mocker, user, django_capture_on_commit_callbacks
):
    """create_run_enrollments should proceed normally when no countries are blocked for the course."""
    run = CourseRunFactory.create()
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    with django_capture_on_commit_callbacks(execute=True):
        successful_enrollments, edx_request_success = create_run_enrollments(
            user, [run]
        )

    assert edx_request_success is True
    assert len(successful_enrollments) == 1


def test_create_program_enrollments_verifies_exports_for_verified_mode(mocker, user):
    """Verified program enrollments should require an accepted export check."""
    program = ProgramFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )

    successful_enrollments = create_program_enrollments(
        user,
        [program],
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )

    patched_verify.assert_called_once_with(user, program)
    assert len(successful_enrollments) == 1
    assert successful_enrollments[0].program == program


def test_create_program_enrollments_verifies_exports_for_default_mode(mocker, user):
    """Default program enrollments should also require an accepted export check."""
    program = ProgramFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )

    successful_enrollments = create_program_enrollments(
        user,
        [program],
    )

    patched_verify.assert_called_once_with(user, program)
    assert len(successful_enrollments) == 1
    assert successful_enrollments[0].program == program


def test_create_program_enrollments_rejects_nonaccepted_exports(mocker, user):
    """Verified program enrollments should fail closed when exports are not accepted."""
    program = ProgramFactory.create()
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="REVIEW",
            reason_code=480,
            request_id="req-123",
            raw={},
        ),
    )

    with pytest.raises(
        ExportComplianceError, match="Export compliance check did not accept"
    ):
        create_program_enrollments(
            user,
            [program],
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )

    patched_verify.assert_called_once_with(user, program)
    assert not ProgramEnrollment.objects.filter(user=user, program=program).exists()


def _courseware_object(kind):
    """Build the courseware object for an eligibility test."""
    return CourseRunFactory.create() if kind == "run" else ProgramFactory.create()


@pytest.mark.parametrize("courseware_kind", ["run", "program"])
def test_check_enrollment_eligibility_accepted(mocker, user, courseware_kind):
    """An accepted compliance decision means the user may enroll."""
    courseware_object = _courseware_object(courseware_kind)
    patched_verify = mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )

    eligibility = check_enrollment_eligibility(user, courseware_object)

    assert eligibility.enrollable is True
    assert eligibility.reason_code is None
    patched_verify.assert_called_once_with(user, courseware_object)


@pytest.mark.parametrize("courseware_kind", ["run", "program"])
def test_check_enrollment_eligibility_rejected(mocker, user, courseware_kind):
    """A non-accepted compliance decision blocks enrollment with CS_700."""
    courseware_object = _courseware_object(courseware_kind)
    mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="DECLINED",
            reason_code=102,
            request_id="req-123",
            raw={},
        ),
    )

    eligibility = check_enrollment_eligibility(user, courseware_object)

    assert eligibility.enrollable is False
    assert eligibility.reason_code == ExportComplianceError.error_code
    assert eligibility.reason_code == "CS_700"


def test_check_enrollment_eligibility_missing_profile_data(mocker, user):
    """A profile too incomplete to run the check gets its own code, not CS_700."""
    run = CourseRunFactory.create()
    mocker.patch(
        "courses.api.verify_user_with_exports",
        side_effect=ExportComplianceDataError(
            user, ["postal_code", "administrative_area"]
        ),
    )

    eligibility = check_enrollment_eligibility(user, run)

    assert eligibility.enrollable is False
    assert eligibility.reason_code == ExportComplianceDataError.error_code
    assert eligibility.reason_code == "CS_701"
    assert eligibility.missing_fields == ["postal_code", "state"]


def test_check_enrollment_eligibility_unrecognized_failure_fails_closed(mocker, user):
    """An unrecognized compliance failure blocks enrollment without a code."""
    run = CourseRunFactory.create()
    mocker.patch(
        "courses.api.verify_user_with_exports",
        side_effect=ExportComplianceCheckError("something new"),
    )

    eligibility = check_enrollment_eligibility(user, run)

    assert eligibility.enrollable is False
    assert eligibility.reason_code is None


def test_check_enrollment_eligibility_skips_check_when_feature_disabled(
    settings, mocker, user
):
    """With the flag off the user is eligible and CyberSource is never consulted."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = False
    run = CourseRunFactory.create()
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")

    eligibility = check_enrollment_eligibility(user, run)

    assert eligibility.enrollable is True
    assert eligibility.reason_code is None
    patched_verify.assert_not_called()


def test_check_enrollment_eligibility_reuses_cached_log(
    mocker, user, export_compliance_keypair
):
    """A cached compliance log answers the question without calling CyberSource."""
    run = CourseRunFactory.create()
    ExportComplianceLogFactory.create(
        user=user,
        courseware_object=run,
        decision=ExportComplianceDecision.DECLINED,
        reason_code="MATCH-DPL",
    )
    # Unpatch the autouse mock so the real cache lookup in compliance.api runs.
    mocker.patch("courses.api.verify_user_with_exports", verify_user_with_exports)
    patched_client = mocker.patch("compliance.api.get_cybersource_client")

    eligibility = check_enrollment_eligibility(user, run)

    assert eligibility.enrollable is False
    assert eligibility.reason_code == "CS_700"
    patched_client.assert_not_called()


def test_check_enrollment_eligibility_does_not_enroll(mocker, user):
    """The check must never create an enrollment as a side effect."""
    run = CourseRunFactory.create()
    mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision="COMPLETED",
            reason_code=100,
            request_id="req-123",
            raw={},
        ),
    )
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")

    assert check_enrollment_eligibility(user, run).enrollable is True

    patched_edx_enroll.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


class TestDeactivateEnrollments:
    """Test cases for functions that deactivate enrollments"""

    @pytest.fixture
    def patches(self, mocker):  # pylint: disable=missing-docstring
        edx_unenroll = mocker.patch("courses.api.unenroll_edx_course_run")
        send_unenrollment_email = mocker.patch(
            "courses.api.mail_api.send_course_run_unenrollment_email"
        )
        log_exception = mocker.patch("courses.api.log.exception")
        return SimpleNamespace(
            edx_unenroll=edx_unenroll,
            send_unenrollment_email=send_unenrollment_email,
            log_exception=log_exception,
        )

    def test_deactivate_run_enrollment(self, patches):
        """
        deactivate_run_enrollment should attempt to unenroll a user in a course run in edX and set the
        local enrollment record to inactive
        """
        enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)

        returned_enrollment = deactivate_run_enrollment(
            enrollment, change_status=ENROLL_CHANGE_STATUS_REFUNDED
        )
        patches.edx_unenroll.assert_called_once_with(enrollment)
        patches.send_unenrollment_email.assert_called_once_with(enrollment)
        enrollment.refresh_from_db()
        assert enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
        assert enrollment.active is False
        assert enrollment.edx_enrolled is False
        assert enrollment.edx_emails_subscription is False
        assert returned_enrollment == enrollment

    @pytest.mark.parametrize("keep_failed_enrollments", [True, False])
    def test_deactivate_run_enrollment_api_fail(self, patches, keep_failed_enrollments):
        """
        If a flag is provided, deactivate_run_enrollment should set local enrollment record to inactive even if the API call fails
        """
        enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
        patches.edx_unenroll.side_effect = Exception

        deactivate_run_enrollment(
            enrollment,
            change_status=ENROLL_CHANGE_STATUS_REFUNDED,
            keep_failed_enrollments=keep_failed_enrollments,
        )
        patches.edx_unenroll.assert_called_once_with(enrollment)
        patches.send_unenrollment_email.assert_not_called()
        patches.log_exception.assert_called_once()
        enrollment.refresh_from_db()
        assert enrollment.active is not keep_failed_enrollments


@pytest.mark.parametrize("keep_failed_enrollments", [True, False])
@pytest.mark.parametrize("edx_enroll_succeeds", [True, False])
@pytest.mark.parametrize("edx_downgrade_succeeds", [True, False])
@pytest.mark.parametrize("has_audit_enrollment_already", [True, False])
def test_defer_enrollment(  # noqa: PLR0913
    mocker,
    course,
    keep_failed_enrollments,
    edx_enroll_succeeds,
    edx_downgrade_succeeds,
    has_audit_enrollment_already,
):
    """
    defer_enrollment should downgrade current enrollment to audit and create a verified enrollment in another
    course run, and update PaidCourseRun to the new run
    """
    course_runs = CourseRunFactory.create_batch(3, course=course)
    existing_enrollment = CourseRunEnrollmentFactory.create(run=course_runs[0])
    fulfilled_order = OrderFactory.create(state=OrderStatus.FULFILLED)
    paid_course_run = PaidCourseRun.objects.create(
        user=existing_enrollment.user, course_run=course_runs[0], order=fulfilled_order
    )

    new_enrollment = CourseRunEnrollmentFactory.create(run=course_runs[1])
    audit_enrollment = None
    if has_audit_enrollment_already:
        audit_enrollment = CourseRunEnrollmentFactory.create(
            user=existing_enrollment.user,
            run=course_runs[1],
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        )
    return_values = [
        ([new_enrollment] if edx_enroll_succeeds else [], edx_enroll_succeeds),
        (
            [existing_enrollment] if edx_downgrade_succeeds else [],
            edx_downgrade_succeeds,
        ),
    ]
    patched_deactivate_run_enrollment = mocker.patch(
        "courses.api.deactivate_run_enrollment",
        return_value=audit_enrollment,
    )
    with patch(
        "courses.api.create_run_enrollments", autospec=True
    ) as patched_create_enrollments:
        patched_create_enrollments.side_effect = return_values

        if keep_failed_enrollments or (edx_enroll_succeeds and edx_downgrade_succeeds):
            returned_from_enrollment, returned_to_enrollment = defer_enrollment(
                existing_enrollment.user,
                existing_enrollment.run.courseware_id,
                course_runs[1].courseware_id,
                keep_failed_enrollments=keep_failed_enrollments,
            )
            assert patched_create_enrollments.call_count == 2
            assert returned_from_enrollment == (
                existing_enrollment if edx_downgrade_succeeds else None
            )
            assert returned_to_enrollment == (
                new_enrollment if edx_enroll_succeeds else None
            )
            patched_create_enrollments.assert_has_calls(
                [
                    call(
                        user=existing_enrollment.user,
                        runs=[course_runs[1]],
                        change_status=None,
                        keep_failed_enrollments=keep_failed_enrollments,
                        mode=EDX_ENROLLMENT_VERIFIED_MODE,
                        skip_compliance_check=True,
                        skip_country_block_check=True,
                    ),
                    call(
                        user=existing_enrollment.user,
                        runs=[existing_enrollment.run],
                        change_status=ENROLL_CHANGE_STATUS_DEFERRED,
                        keep_failed_enrollments=keep_failed_enrollments,
                        mode=EDX_ENROLLMENT_AUDIT_MODE,
                        skip_compliance_check=True,
                        skip_country_block_check=True,
                    ),
                ]
            )
            paid_course_run.refresh_from_db()
            assert paid_course_run.course_run == course_runs[1]
        else:
            with pytest.raises(Exception):  # noqa: B017, PT011
                defer_enrollment(
                    existing_enrollment.user,
                    existing_enrollment.run.courseware_id,
                    course_runs[1].courseware_id,
                    keep_failed_enrollments=keep_failed_enrollments,
                )

        if has_audit_enrollment_already:
            assert patched_deactivate_run_enrollment.call_count == 1
        else:
            assert patched_deactivate_run_enrollment.call_count == 0


def test_defer_enrollment_skips_live_compliance_check(settings, mocker, course):
    """
    A support-initiated deferral goes through for a learner whose profile can't
    be screened yet, and never calls CyberSource (hq#13766).
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    from_run, to_run = CourseRunFactory.create_batch(2, course=course)
    existing_enrollment = CourseRunEnrollmentFactory.create(
        run=from_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    user = existing_enrollment.user
    user.legal_address.street_address_1 = ""
    user.legal_address.save()
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    _, to_enrollment = defer_enrollment(
        user, from_run.courseware_id, to_run.courseware_id, force=True
    )

    patched_verify.assert_not_called()
    assert to_enrollment.run == to_run
    assert to_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE


@pytest.mark.parametrize("compliance_enabled", [True, False])
@pytest.mark.parametrize(
    "compliance_decision",
    [ExportComplianceDecision.DECLINED, ExportComplianceDecision.INVALID_REQUEST],
)
def test_defer_enrollment_ignores_export_compliance(
    settings, mocker, course, compliance_enabled, compliance_decision
):
    """A deferral goes through whatever is on file for export compliance, flag on or off."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = compliance_enabled
    from_run, to_run = CourseRunFactory.create_batch(2, course=course)
    existing_enrollment = CourseRunEnrollmentFactory.create(
        run=from_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    user = existing_enrollment.user
    ExportComplianceLogFactory.create(user=user, decision=compliance_decision)
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    _, to_enrollment = defer_enrollment(
        user, from_run.courseware_id, to_run.courseware_id, force=True
    )

    patched_verify.assert_not_called()
    assert to_enrollment.run == to_run
    assert to_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    existing_enrollment.refresh_from_db()
    assert existing_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert existing_enrollment.change_status == ENROLL_CHANGE_STATUS_DEFERRED


@pytest.mark.parametrize("active", [True, False])
def test_defer_enrollment_without_target_ignores_prior_decline(
    settings, mocker, course, active
):
    """
    With no target run, a declined learner's enrollment is downgraded to audit,
    and an inactive one is reactivated, as for any other learner.
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    existing_enrollment = CourseRunEnrollmentFactory.create(
        run=CourseRunFactory.create(course=course),
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        active=active,
    )
    user = existing_enrollment.user
    ExportComplianceLogFactory.create(
        user=user, decision=ExportComplianceDecision.DECLINED
    )
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    deferred_enrollment, _ = defer_enrollment(
        user, existing_enrollment.run.courseware_id, None
    )

    patched_verify.assert_not_called()
    assert deferred_enrollment.active is True
    assert deferred_enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    # Reactivating clears change_status (CourseRunEnrollment.reactivate_and_save).
    assert deferred_enrollment.change_status == (
        ENROLL_CHANGE_STATUS_DEFERRED if active else None
    )


def _screenable_user(user):
    """Give the user a complete legal address, so a live export check can run."""
    user.legal_address.country = "US"
    user.legal_address.street_address_1 = "77 Massachusetts Ave"
    user.legal_address.city = "Cambridge"
    user.legal_address.state = "US-MA"
    user.legal_address.postal_code = "02139"
    user.legal_address.save()
    return user


def _mock_cybersource_decline(mocker):
    """Run the real export check against a CyberSource client that declines."""
    mocker.patch("courses.api.verify_user_with_exports", wraps=verify_user_with_exports)
    client = mocker.Mock()
    client.validate_export_compliance.return_value = SimpleNamespace(
        status=ExportComplianceDecision.DECLINED,
        id="live-request-id",
        export_compliance_information=SimpleNamespace(info_codes=[]),
        error_information=None,
        message=None,
    )
    mocker.patch("compliance.api.get_cybersource_client", return_value=client)
    return client


@pytest.mark.parametrize("self_service_target", ["deferred_to_run", "other_run"])
def test_learner_skipped_by_deferral_is_screened_at_next_enrollment(
    settings, mocker, export_compliance_keypair, course, self_service_target
):
    """
    A deferral (e.g. from the deferrals Google Sheet) skips the export check
    and records no result, so the learner's next self-service enrollment, in
    the deferred-to run or any other, runs a live check and can be blocked.
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    from_run, to_run, other_run = CourseRunFactory.create_batch(3, course=course)
    existing_enrollment = CourseRunEnrollmentFactory.create(
        run=from_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    user = _screenable_user(existing_enrollment.user)
    client = _mock_cybersource_decline(mocker)
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    defer_enrollment(user, from_run.courseware_id, to_run.courseware_id, force=True)

    client.validate_export_compliance.assert_not_called()
    assert not user.export_compliance_logs.exists()

    target = to_run if self_service_target == "deferred_to_run" else other_run
    with pytest.raises(ExportComplianceError):
        create_run_enrollments(user, [target], mode=EDX_ENROLLMENT_AUDIT_MODE)

    client.validate_export_compliance.assert_called_once()
    log = user.export_compliance_logs.get()
    assert log.decision == ExportComplianceDecision.DECLINED
    assert log.courseware_object == target


def test_defer_enrollment_validation(mocker, user):
    """
    defer_enrollment should raise an exception if the 'from' or 'to' course runs are invalid
    """
    courses = CourseFactory.create_batch(2)
    enrollments = CourseRunEnrollmentFactory.create_batch(
        3,
        user=user,
        active=factory.Iterator([False, True, True]),
        run__course=factory.Iterator([courses[0], courses[0], courses[1]]),
    )
    unenrollable_run = CourseRunFactory.create(
        enrollment_end=now_in_utc() - timedelta(days=1)
    )
    patched_create_enrollments = mocker.patch(
        "courses.api.create_run_enrollments",
        return_value=([enrollments[0].run.courseware_id], True),
    )
    mocker.patch(
        "courses.api.deactivate_run_enrollment",
        return_value=enrollments[1],
    )

    with pytest.raises(ValidationError):
        # Deferring to the same course run should raise a validation error
        defer_enrollment(
            user, enrollments[0].run.courseware_id, enrollments[0].run.courseware_id
        )
    patched_create_enrollments.assert_not_called()

    with pytest.raises(ValidationError):
        # Deferring to a course run that is outside of its enrollment period should raise a validation error
        defer_enrollment(
            user, enrollments[0].run.courseware_id, unenrollable_run.courseware_id
        )
    patched_create_enrollments.assert_not_called()

    with pytest.raises(ValidationError):
        # Deferring from an inactive enrollment should raise a validation error
        defer_enrollment(
            user, enrollments[0].run.courseware_id, enrollments[1].run.courseware_id
        )
    patched_create_enrollments.assert_not_called()

    with pytest.raises(ValidationError):
        # Deferring to a course run in a different course should raise a validation error
        defer_enrollment(
            user, enrollments[1].run.courseware_id, enrollments[2].run.courseware_id
        )
    patched_create_enrollments.assert_not_called()

    # The last two cases should not raise an exception if the 'force' flag is set to True
    defer_enrollment(
        user,
        enrollments[0].run.courseware_id,
        enrollments[1].run.courseware_id,
        keep_failed_enrollments=True,
        force=True,
    )
    assert patched_create_enrollments.call_count == 2
    patched_create_enrollments.assert_has_calls(
        [
            call(
                user=user,
                runs=[enrollments[1].run],
                change_status=None,
                keep_failed_enrollments=True,
                mode=EDX_ENROLLMENT_VERIFIED_MODE,
                skip_compliance_check=True,
                skip_country_block_check=True,
            ),
            call(
                user=user,
                runs=[enrollments[0].run],
                change_status=ENROLL_CHANGE_STATUS_DEFERRED,
                keep_failed_enrollments=True,
                mode=EDX_ENROLLMENT_AUDIT_MODE,
                skip_compliance_check=True,
                skip_country_block_check=True,
            ),
        ]
    )

    defer_enrollment(
        user,
        enrollments[1].run.courseware_id,
        enrollments[2].run.courseware_id,
        force=True,
    )
    assert patched_create_enrollments.call_count == 4


@pytest.mark.parametrize(
    "mocked_api_response, expect_success",  # noqa: PT006
    [
        [  # noqa: PT007
            [
                CourseDetail(
                    {
                        "id": "course-v1:edX+DemoX+2020_T1",
                        "start": "2019-01-01T00:00:00Z",
                        "end": "2020-02-01T00:00:00Z",
                        "enrollment_start": "2019-01-01T00:00:00Z",
                        "enrollment_end": "2020-02-01T00:00:00Z",
                        "name": "Demonstration Course",
                        "pacing": "self",
                    }
                ),
                CourseDetail(
                    {
                        "id": "course-v1:MITx+6.00.1x+3T2015",
                        "start": "2015-09-15T05:00:00Z",
                        "end": "2015-12-31T05:00:00Z",
                        "enrollment_start": "2015-09-01T00:00:00Z",
                        "enrollment_end": None,
                        "name": "Introduction to Computer Science",
                        "pacing": "instructor",
                    }
                ),
            ],
            True,
        ],
        [  # noqa: PT007
            [
                CourseDetail(
                    {
                        "id": "course-v1:edX+DemoX+2020_T1",
                        "start": "2021-01-01T00:00:00Z",
                        "end": "2020-02-01T00:00:00Z",
                        "enrollment_start": None,
                        "enrollment_end": None,
                        "name": None,
                    }
                )
            ],
            False,
        ],
        [HTTPError(response=Mock(status_code=404)), False],  # noqa: PT007
        [HTTPError(response=Mock(status_code=400)), False],  # noqa: PT007
        [ConnectionError(), False],  # noqa: PT007
    ],
)
def test_sync_course_runs(settings, mocker, mocked_api_response, expect_success):
    """
    Test that sync_course_runs fetches data from edX course list API.
    Should fail on API responding with an error, as well as trying to set
    the course run title to None
    """
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105

    mock_client = Mock()
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )

    if isinstance(mocked_api_response, list):
        mock_client.get_courses.return_value = mocked_api_response
    else:
        mock_client.get_courses.side_effect = mocked_api_response

    course_run1 = CourseRunFactory.create(courseware_id="course-v1:edX+DemoX+2020_T1")
    course_run2 = CourseRunFactory.create(courseware_id="course-v1:MITx+6.00.1x+3T2015")

    success_count, failure_count = sync_course_runs([course_run1, course_run2])

    if expect_success:
        course_run1.refresh_from_db()
        course_run2.refresh_from_db()
        assert success_count == 2
        assert failure_count == 0

        assert course_run1.title == mocked_api_response[0].name
        assert course_run1.start_date == mocked_api_response[0].start
        assert course_run1.end_date == mocked_api_response[0].end
        assert course_run1.enrollment_start == mocked_api_response[0].enrollment_start
        assert course_run1.enrollment_end == mocked_api_response[0].enrollment_end
        assert course_run1.is_self_paced == mocked_api_response[0].is_self_paced()

        assert course_run2.title == mocked_api_response[1].name
        assert course_run2.start_date == mocked_api_response[1].start
        assert course_run2.end_date == mocked_api_response[1].end
        assert course_run2.enrollment_start == mocked_api_response[1].enrollment_start
        assert course_run2.enrollment_end == mocked_api_response[1].enrollment_end
        assert course_run2.is_self_paced == mocked_api_response[1].is_self_paced()
    else:
        assert success_count == 0
        # An API error fails the whole batch, so both runs count as failures
        assert failure_count == (2 if isinstance(mocked_api_response, Exception) else 1)


@patch("courses.signals.transaction.on_commit", side_effect=lambda callback: callback())
@patch("cms.tasks.queue_fastly_surrogate_key_purge.delay")
def test_sync_course_runs_skips_unchanged(
    mock_purge_delay, mock_on_commit, settings, mocker
):
    """
    A run whose edX values match what's already stored is not re-saved, so it
    triggers no additional full-column UPDATE and no additional Fastly purge.
    """
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105

    course_run = CourseRunFactory.create(courseware_id="course-v1:MITx+6.00.1x+3T2015")
    course_detail = CourseDetail(
        {
            "id": "course-v1:MITx+6.00.1x+3T2015",
            "start": "2015-09-15T05:00:00Z",
            "end": "2015-12-31T05:00:00Z",
            "enrollment_start": "2015-09-01T00:00:00Z",
            "enrollment_end": None,
            "name": "Introduction to Computer Science",
            "pacing": "instructor",
        }
    )

    mock_client = Mock()
    mock_client.get_courses.return_value = [course_detail]
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )

    # Ignore any purges enqueued by the factory setup above so we only measure
    # purges caused by the sync calls themselves.
    mock_purge_delay.reset_mock()

    # First pass writes the edX values and enqueues exactly one purge.
    success_count, failure_count = sync_course_runs([course_run])
    assert (success_count, failure_count) == (1, 0)
    assert mock_purge_delay.call_count == 1

    # Second pass with identical edX data is a no-op: no save, no new purge.
    mock_purge_delay.reset_mock()
    success_count, failure_count = sync_course_runs([course_run])
    assert (success_count, failure_count) == (0, 0)
    assert mock_purge_delay.call_count == 0


def _course_list_http_error(
    status_code, retry_after=None, wait_in_body=None, body=None
):
    """
    Build the HTTPError the edX course list client raises for a failed request.
    edX reports a throttle's wait in the body's developer_message, not the
    Retry-After header.
    """
    headers = {"Retry-After": retry_after} if retry_after else {}
    response = Mock(status_code=status_code, headers=headers)
    if body is not None:
        response.json.return_value = body
    elif wait_in_body is None:
        response.json.side_effect = ValueError
    else:
        # DRF uses ngettext, so a 1-second wait reads "1 second."
        unit = "second" if wait_in_body == 1 else "seconds"
        response.json.return_value = {
            "developer_message": f"Request was throttled. Expected available in {wait_in_body} {unit}."
        }
    return HTTPError(response=response)


def _course_detail(courseware_id, name="Synced title"):
    """Build a CourseDetail the edX course list API would return for a run"""
    return CourseDetail(
        {
            "id": courseware_id,
            "start": "2015-09-15T05:00:00Z",
            "end": "2015-12-31T05:00:00Z",
            "enrollment_start": None,
            "enrollment_end": None,
            "name": name,
        }
    )


def _fake_get_courses(*results):
    """
    Build a side_effect for CourseList.get_courses that returns each result in
    turn. The real method is a generator, so an error is raised while the
    results are iterated, not when it's called.
    """
    results = iter(results)

    def get_courses(course_keys, **kwargs):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        yield from result

    return get_courses


@pytest.mark.parametrize(
    ("retry_after", "wait_in_body", "body", "expected_wait"),
    [
        ("7", None, None, 7),
        (None, 12, None, 12),
        (None, 1, None, 1),
        (None, 3600, None, 60),
        (None, None, None, 60),
        (None, None, ["not", "a", "dict"], 60),
        ("3600", None, None, 60),
        ("²", None, None, 60),
        ("soon", None, None, 60),
    ],
)
def test_sync_course_runs_retries_rate_limited_batch(  # noqa: PLR0913
    settings, mocker, retry_after, wait_in_body, body, expected_wait
):
    """
    A batch that edX rate-limits (429) is retried after waiting as long as edX
    asks, capped at one throttle window, or a full window when edX doesn't say,
    and then syncs.
    """
    settings.OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES = 3
    settings.OPENEDX_COURSE_LIST_THROTTLE_WAIT_SECONDS = 60
    mock_sleep = mocker.patch("time.sleep")
    course_run = CourseRunFactory.create(courseware_id="course-v1:MITx+6.00.1x+3T2015")
    mock_client = Mock()
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )
    mock_client.get_courses.side_effect = _fake_get_courses(
        _course_list_http_error(429, retry_after, wait_in_body, body),
        [_course_detail(course_run.courseware_id)],
    )

    assert sync_course_runs([course_run]) == (1, 0)

    mock_sleep.assert_called_once_with(expected_wait)
    assert mock_client.get_courses.call_count == 2
    first_call, retry_call = mock_client.get_courses.call_args_list
    assert first_call.kwargs["course_keys"] == [course_run.courseware_id]
    assert retry_call.kwargs["course_keys"] == first_call.kwargs["course_keys"]
    course_run.refresh_from_db()
    assert course_run.title == "Synced title"


def test_sync_course_runs_without_retries(settings, mocker):
    """
    With retries turned off, each batch is still requested once and a
    rate-limited batch counts as a failure
    """
    settings.OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES = 0
    mock_sleep = mocker.patch("time.sleep")
    course_run = CourseRunFactory.create(courseware_id="course-v1:MITx+6.00.1x+3T2015")
    mock_client = Mock()
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )
    mock_client.get_courses.side_effect = _fake_get_courses(
        _course_list_http_error(429)
    )

    assert sync_course_runs([course_run]) == (0, 1)

    assert mock_client.get_courses.call_count == 1
    mock_sleep.assert_not_called()


@pytest.mark.parametrize("status_code", [401, 403])
def test_sync_course_runs_falls_back_to_static_token_on_auth_error(
    settings, mocker, caplog, status_code
):
    """
    If edX rejects the client-credentials JWT, e.g. because its app is owned by a
    non-staff user, the sync switches to the static service worker token, logs
    an error, and uses that token for this and every later batch
    """
    mocker.patch("courses.api.COURSE_LIST_BATCH_SIZE", 1)
    runs = [
        CourseRunFactory.create(courseware_id="course-v1:MITx+FIRST+1T2026"),
        CourseRunFactory.create(courseware_id="course-v1:MITx+SECOND+1T2026"),
    ]
    jwt_client, static_client = Mock(), Mock()
    jwt_client.get_courses.side_effect = _fake_get_courses(
        _course_list_http_error(status_code)
    )
    static_client.get_courses.side_effect = _fake_get_courses(
        *[[_course_detail(run.courseware_id)] for run in runs]
    )
    mocker.patch(
        "courses.api.get_edx_api_course_list_client",
        side_effect=lambda *, use_jwt=True: (
            (jwt_client, True) if use_jwt else (static_client, False)
        ),
    )

    with caplog.at_level(logging.ERROR, logger="courses.api"):
        assert sync_course_runs(runs) == (2, 0)

    assert jwt_client.get_courses.call_count == 1
    assert [
        c.kwargs["course_keys"] for c in static_client.get_courses.call_args_list
    ] == [[run.courseware_id] for run in runs]
    assert any("static service worker token" in r.getMessage() for r in caplog.records)


def test_sync_course_runs_static_token_also_rejected(settings, mocker, caplog):
    """
    If the static token is rejected too, every batch counts as failed, and the
    sync switches tokens only once instead of retrying the JWT for each batch
    """
    mocker.patch("courses.api.COURSE_LIST_BATCH_SIZE", 1)
    runs = [
        CourseRunFactory.create(courseware_id="course-v1:MITx+FIRST+1T2026"),
        CourseRunFactory.create(courseware_id="course-v1:MITx+SECOND+1T2026"),
    ]
    jwt_client, static_client = Mock(), Mock()
    jwt_client.get_courses.side_effect = _fake_get_courses(
        *[_course_list_http_error(403) for _ in runs]
    )
    static_client.get_courses.side_effect = _fake_get_courses(
        *[_course_list_http_error(403) for _ in runs]
    )
    mock_get_client = mocker.patch(
        "courses.api.get_edx_api_course_list_client",
        side_effect=lambda *, use_jwt=True: (
            (jwt_client, True) if use_jwt else (static_client, False)
        ),
    )

    with caplog.at_level(logging.ERROR, logger="courses.api"):
        assert sync_course_runs(runs) == (0, 2)

    assert mock_get_client.call_count == 2
    assert jwt_client.get_courses.call_count == 1
    assert static_client.get_courses.call_count == 2
    assert sum("client-credentials JWT" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("status_code", [401, 403])
def test_sync_course_runs_static_token_rejected_without_jwt(
    settings, mocker, caplog, status_code
):
    """
    When no JWT is in use (none configured, or it couldn't be obtained), a
    401/403 for the static token fails the batch without a token switch: one
    request per batch and no log blaming the JWT
    """
    mocker.patch("courses.api.COURSE_LIST_BATCH_SIZE", 1)
    runs = [
        CourseRunFactory.create(courseware_id="course-v1:MITx+FIRST+1T2026"),
        CourseRunFactory.create(courseware_id="course-v1:MITx+SECOND+1T2026"),
    ]
    static_client = Mock()
    static_client.get_courses.side_effect = _fake_get_courses(
        *[_course_list_http_error(status_code) for _ in runs]
    )
    mock_get_client = mocker.patch(
        "courses.api.get_edx_api_course_list_client",
        return_value=(static_client, False),
    )

    with caplog.at_level(logging.ERROR, logger="courses.api"):
        assert sync_course_runs(runs) == (0, 2)

    assert mock_get_client.call_count == 1
    assert static_client.get_courses.call_count == 2
    assert not any("client-credentials JWT" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "first_batch_error",
    [
        _course_list_http_error(429),
        _course_list_http_error(500),
        ConnectionError(),
        KeyError("start"),
    ],
)
def test_sync_course_runs_continues_after_failed_batch(
    settings, mocker, caplog, first_batch_error
):
    """
    When one batch of course keys fails, even after retrying a 429, every run in
    it counts as a failure, all of its keys are logged once with a traceback,
    and the batches after it are still fetched and synced.
    """
    settings.OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES = 2
    mock_sleep = mocker.patch("time.sleep")
    first_batch = CourseRunFactory.build_batch(100)
    for index, run in enumerate(first_batch):
        run.courseware_id = f"course-v1:MITx+FIRST.{index}+1T2026"
    second_batch_run = CourseRunFactory.create(
        courseware_id="course-v1:MITx+SECOND.0+1T2026"
    )
    course_detail = _course_detail(second_batch_run.courseware_id)

    def get_courses(course_keys, **kwargs):
        # Like edx-api-client: one request per 100 keys, yielded lazily
        for start in range(0, len(course_keys), 100):
            if second_batch_run.courseware_id not in course_keys[start : start + 100]:
                raise first_batch_error
            yield course_detail

    mock_client = Mock()
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )
    mock_client.get_courses.side_effect = get_courses

    with caplog.at_level(logging.WARNING, logger="courses.api"):
        assert sync_course_runs([*first_batch, second_batch_run]) == (1, 100)

    batch_error_logs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(batch_error_logs) == 1
    assert batch_error_logs[0].exc_info is not None
    assert all(
        run.courseware_id in batch_error_logs[0].getMessage() for run in first_batch
    )
    # The failed batch's keys were already logged, so they aren't reported
    # again as courses edX sent no data for
    assert not any("No data received" in r.getMessage() for r in caplog.records)

    second_batch_run.refresh_from_db()
    assert second_batch_run.title == "Synced title"
    is_rate_limited = getattr(first_batch_error, "response", None) is not None and (
        first_batch_error.response.status_code == 429
    )
    assert mock_sleep.call_count == (2 if is_rate_limited else 0)


@pytest.mark.parametrize(
    "mocked_api_response, expect_success",  # noqa: PT006
    [
        [  # noqa: PT007
            [
                CourseMode(
                    {
                        "expiration_datetime": "2019-01-01T00:00:00Z",
                        "mode_slug": "verified",
                    }
                )
            ],
            True,
        ],
        [  # noqa: PT007
            [CourseMode({"expiration_datetime": "", "mode_slug": "audit"})],
            True,
        ],
        [  # noqa: PT007
            [
                CourseMode({"expiration_datetime": "", "mode_slug": "audit"}),
                CourseMode(
                    {
                        "expiration_datetime": "2019-01-01T00:00:00Z",
                        "mode_slug": "verified",
                    }
                ),
            ],
            True,
        ],
        [HTTPError(response=Mock(status_code=404)), False],  # noqa: PT007
        [HTTPError(response=Mock(status_code=400)), False],  # noqa: PT007
        [ConnectionError(), False],  # noqa: PT007
    ],
)
def test_sync_course_mode(settings, mocker, mocked_api_response, expect_success):
    """
    Test that sync_course_mode fetches data from edX API. Should fail on API
    responding with an error.
    """
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    mocker.patch.object(
        CourseModes, "get_course_modes", side_effect=[mocked_api_response]
    )
    course_run = CourseRunFactory.create()

    success_count, failure_count = sync_course_mode([course_run])

    if expect_success:
        if all(course_mode.mode_slug == "audit" for course_mode in mocked_api_response):
            course_run.refresh_from_db()
            assert success_count == 0
            assert failure_count == 0
        else:
            course_run.refresh_from_db()
            assert success_count == 1
            assert failure_count == 0
            assert course_run.upgrade_deadline == next(
                course_mode.expiration_datetime
                for course_mode in mocked_api_response
                if course_mode.mode_slug == "verified"
            )
    else:
        assert success_count == 0
        assert failure_count == 1


@pytest.mark.parametrize(
    "grade, passed, paid, exp_certificate, exp_created, exp_deleted",  # noqa: PT006
    [
        [0.25, True, True, True, True, False],  # noqa: PT007
        [0.25, True, False, False, False, False],  # noqa: PT007
        [0.0, True, True, False, False, False],  # noqa: PT007
        [1.0, False, True, False, False, False],  # noqa: PT007
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate(  # noqa: PLR0913
    mock_upsert_custom_properties,
    user,
    passed_grade_with_enrollment,
    grade,
    paid,
    passed,
    exp_certificate,
    exp_created,
    exp_deleted,
    mocker,
):
    """
    Test that the certificate is generated correctly
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    passed_grade_with_enrollment.grade = grade
    passed_grade_with_enrollment.passed = passed
    if not paid:
        CourseRunEnrollment.objects.filter(
            user=passed_grade_with_enrollment.user,
            run=passed_grade_with_enrollment.course_run,
        ).update(enrollment_mode=EDX_DEFAULT_ENROLLMENT_MODE)

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    if created:
        patched_sync_hubspot_user.assert_called_once_with(user)
    else:
        patched_sync_hubspot_user.assert_not_called()
    assert bool(certificate) is exp_certificate
    assert created is exp_created
    assert deleted is exp_deleted


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_idempotent(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker, user
):
    """
    Test that the certificate generation is idempotent
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    # Certificate is created the first time
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert created
    assert not deleted

    patched_sync_hubspot_user.assert_called_once_with(user)

    # Existing certificate is simply returned without any create/delete
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert not created
    assert not deleted

    # No additional HubSpot sync for the no-op second call
    patched_sync_hubspot_user.assert_called_once_with(user)


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_not_passing(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker
):
    """
    Test that the certificate is not generated if the grade is set to not passed
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    # Initially the certificate is created
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert created
    assert not deleted
    assert patched_sync_hubspot_user.call_count == 1

    # Now that the grade indicates score 0.0, certificate should be deleted
    passed_grade_with_enrollment.grade = 0.0
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert not certificate
    assert not created
    assert deleted
    assert patched_sync_hubspot_user.call_count == 2


def test_course_run_certificate_no_sync_when_nothing_deleted(
    passed_grade_with_enrollment, mocker
):
    """No HubSpot sync should happen when the delete branch deletes nothing"""
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    passed_grade_with_enrollment.grade = 0.0

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate is None
    assert not created
    assert not deleted
    patched_sync_hubspot_user.assert_not_called()


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_defer_hubspot_sync(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker
):
    """defer_hubspot_sync=True should skip the per-user HubSpot sync entirely"""
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, defer_hubspot_sync=True
    )
    assert certificate
    assert created
    assert not deleted

    passed_grade_with_enrollment.grade = 0.0
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, defer_hubspot_sync=True
    )
    assert deleted
    patched_sync_hubspot_user.assert_not_called()


@pytest.mark.parametrize("should_force_create", [True, False])
def test_course_run_certificate_no_course_page(
    passed_grade_with_enrollment, should_force_create
):
    """No certificate should be created when the course has no CMS page at all."""
    course = passed_grade_with_enrollment.course_run.course
    # Deleted via a queryset, not `course.page`, so we don't leave a stale
    # cached reverse-OneToOne reference on the `course` instance that the
    # function under test also operates on.
    CoursePage.objects.filter(course=course).delete()

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, should_force_create=should_force_create
    )
    assert certificate is None
    assert created is False
    assert deleted is False
    assert not CourseRunCertificate.objects.exists()


@pytest.mark.parametrize("should_force_create", [True, False])
def test_course_run_certificate_no_certificate_child_page(
    passed_grade_with_enrollment, should_force_create
):
    """No certificate should be created when the course page has no certificate child page."""
    course = passed_grade_with_enrollment.course_run.course
    course.course_page.certificate_page.delete()

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, should_force_create=should_force_create
    )
    assert certificate is None
    assert created is False
    assert deleted is False
    assert not CourseRunCertificate.objects.exists()


@pytest.mark.parametrize("should_force_create", [True, False])
def test_course_run_certificate_unpublished_certificate_page(
    passed_grade_with_enrollment, should_force_create
):
    """No certificate should be created when the certificate page exists but is unpublished."""
    course = passed_grade_with_enrollment.course_run.course
    certificate_page = course.course_page.certificate_page
    certificate_page.live = False
    certificate_page.save()

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, should_force_create=should_force_create
    )
    assert certificate is None
    assert created is False
    assert deleted is False
    assert not CourseRunCertificate.objects.exists()


def test_course_run_certificate_uses_current_revision_despite_stale_cache(
    passed_grade_with_enrollment, mocker
):
    """
    A certificate gets the certificate page's current latest revision even if
    the Course object (reused across a batch) has a stale cached
    certificate_page from before a newer revision was saved.
    """
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    course = passed_grade_with_enrollment.course_run.course
    stale_certificate_page = course.certificate_page
    new_revision = CertificatePage.objects.get(
        pk=stale_certificate_page.pk
    ).save_revision()
    assert stale_certificate_page.get_latest_revision() != new_revision

    certificate, created, _ = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )

    assert created is True
    assert certificate.certificate_page_revision == new_revision


@pytest.mark.parametrize("existing_hidden_certificate", [True, False])
def test_course_run_certificate_integrity_error(
    passed_grade_with_enrollment, mocker, existing_hidden_certificate
):
    """
    An IntegrityError from a revoked (hidden) existing certificate is logged
    as a warning; any other IntegrityError is logged as an error. Neither is
    raised.
    """
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    if existing_hidden_certificate:
        CourseRunCertificateFactory.create(
            user=passed_grade_with_enrollment.user,
            course_run=passed_grade_with_enrollment.course_run,
            is_revoked=True,
        )
    else:
        mocker.patch.object(
            CourseRunCertificate.objects, "get_or_create", side_effect=IntegrityError
        )
    patched_log = mocker.patch("courses.api.log")

    result = process_course_run_grade_certificate(passed_grade_with_enrollment)

    assert result == (None, False, False)
    if existing_hidden_certificate:
        patched_log.warning.assert_called_once()
        patched_log.exception.assert_not_called()
    else:
        patched_log.exception.assert_called_once()
        patched_log.warning.assert_not_called()


@pytest.mark.parametrize("should_force_create", [True, False])
def test_course_run_certificate_certificates_disabled(
    passed_grade_with_enrollment, should_force_create
):
    """No certificate should be created when certificates are disabled for the course."""
    course = passed_grade_with_enrollment.course_run.course
    course.certificates_disabled = True
    course.save()

    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment, should_force_create=should_force_create
    )
    assert certificate is None
    assert created is False
    assert deleted is False
    assert not CourseRunCertificate.objects.exists()


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_deletable_after_certificate_page_removed(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker
):
    """
    An existing certificate must still be deletable (grade -> 0.0) even after
    its certificate page has been removed or the course flag has been set,
    so revocation is never blocked by the creation gate.
    """
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert created
    assert not deleted

    course = passed_grade_with_enrollment.course_run.course
    course.certificates_disabled = True
    course.save()

    passed_grade_with_enrollment.grade = 0.0
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate is None
    assert created is False
    assert deleted is True
    assert not CourseRunCertificate.objects.exists()


def test_generate_course_certificates_no_valid_course_run(settings, courses_api_logs):
    """Test that a proper message is logged when there is no valid course run to generate certificates"""
    generate_course_run_certificates()
    assert (
        "No course runs matched the certificates generation criteria"
        in courses_api_logs.info.call_args[0][0]
    )

    # Create a batch of Course Runs that doesn't match certificate generation filter
    CourseRunFactory.create_batch(
        5,
        is_self_paced=False,
        certificate_available_date=now_in_utc()
        - timedelta(days=settings.CERTIFICATE_CREATION_WINDOW_IN_DAYS + 1),
    )
    # Expand the batch to include variants - expecting this to fail, so variants
    # are industry/length variants. (These would be OK for certs otherwise.)
    CourseRunFactory.create_batch(
        2,
        completed=True,
        certificate_available_date=now_in_utc(),
        variant_industry=FAKE.random_element(COURSE_VARIANT_INDUSTRY[1:])[0],
        variant_length=FAKE.random_element(COURSE_VARIANT_LENGTH[1:])[0],
    )
    generate_course_run_certificates()
    assert (
        "No course runs matched the certificates generation criteria"
        in courses_api_logs.info.call_args[0][0]
    )


@patch("courses.signals.upsert_custom_properties")
def test_generate_course_certificates_self_paced_course(
    mock_upsert_custom_properties,
    mocker,
    courses_api_logs,
    passed_grade_with_enrollment,
):
    """Test that certificates are generated for self paced course runs independent of course run end date"""
    course_run = passed_grade_with_enrollment.course_run
    user = passed_grade_with_enrollment.user
    course_run.is_self_paced = True
    course_run.save()
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(passed_grade_with_enrollment, True, False),
    )
    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(passed_grade_with_enrollment, user)],
    )
    generate_course_run_certificates()
    assert (
        f"Finished processing course run {course_run}: created grades for {1} users, updated grades for {0} users, generated certificates for {1} users, failed certificates for {0} users"
        in courses_api_logs.info.call_args[0][0]
    )


@pytest.mark.parametrize(
    "self_paced, end_date",  # noqa: PT006
    [
        (True, now_in_utc() + timedelta(hours=2)),
        (False, now_in_utc()),
        (False, None),
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_course_certificates_with_course_end_date_self_paced_combination(  # noqa: PLR0913
    mock_upsert_custom_properties,
    mocker,
    settings,
    courses_api_logs,
    passed_grade_with_enrollment,
    self_paced,
    end_date,
):
    """Test that correct certificates are created when there are course runs with end_date and self_paced combination"""
    course_run = passed_grade_with_enrollment.course_run
    course_run.is_self_paced = self_paced
    course_run.certificate_available_date = end_date
    course_run.save()

    user = passed_grade_with_enrollment.user

    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(passed_grade_with_enrollment, user)],
    )

    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(passed_grade_with_enrollment, True, False),
    )

    generate_course_run_certificates()
    assert (
        f"Finished processing course run {course_run}: created grades for {1} users, updated grades for {0} users, generated certificates for {1 if end_date else 0} users, failed certificates for {0} users"
        in courses_api_logs.info.call_args[0][0]
    )


@pytest.mark.parametrize(
    "is_translation",
    [
        True,
        False,
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_generate_course_certificates_with_course_end_date(  # noqa: PLR0913
    mock_upsert_custom_properties,
    mocker,
    courses_api_logs,
    passed_grade_with_enrollment,
    settings,
    is_translation,
):
    """Test that certificates are generated for passed grades when there are valid course runs for certificates"""
    course_run = passed_grade_with_enrollment.course_run
    course_run.certificate_available_date = now_in_utc()
    course_run.language = "fr" if is_translation else "en"
    course_run.is_primary_language = not is_translation
    course_run.save()

    user = passed_grade_with_enrollment.user
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(passed_grade_with_enrollment, True, False),
    )
    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(passed_grade_with_enrollment, user)],
    )
    generate_course_run_certificates()
    assert (
        f"Finished processing course run {course_run}: created grades for {1} users, updated grades for {0} users, generated certificates for {1} users, failed certificates for {0} users"
        in courses_api_logs.info.call_args[0][0]
    )


@patch("courses.signals.upsert_custom_properties")
def test_generate_course_certificates_failure_isolation(
    mock_upsert_custom_properties,
    mocker,
    courses_api_logs,
):
    """A certificate failure for one user should not stop processing for others."""
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    course_run = CourseRunFactory.create(certificate_available_date=now_in_utc())

    run_user_1 = UserFactory.create()
    run_user_2 = UserFactory.create()

    grade_1 = CourseRunGradeFactory.create(
        course_run=course_run, user=run_user_1, grade=0.5, passed=True
    )
    grade_2 = CourseRunGradeFactory.create(
        course_run=course_run, user=run_user_2, grade=0.5, passed=True
    )

    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(grade_1, run_user_1), (grade_2, run_user_2)],
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        side_effect=[
            (grade_1, True, False),
            (grade_2, True, False),
        ],
    )
    mock_process = mocker.patch(
        "courses.api.process_course_run_grade_certificate",
        side_effect=[RuntimeError("simulated cert failure"), (None, False, False)],
    )

    generate_course_run_certificates(course_run=course_run, force=True)

    assert mock_process.call_count == 2
    assert "failed certificates for 1 users" in courses_api_logs.info.call_args[0][0]


@patch("courses.signals.upsert_custom_properties")
def test_generate_course_certificates_batches_hubspot_sync(
    mock_upsert_custom_properties,
    mocker,
):
    """The bulk path should batch-sync only the users whose certificates changed"""
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    patched_batch_sync = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_users_batch"
    )
    course_run = CourseRunFactory.create(certificate_available_date=now_in_utc())

    created_user = UserFactory.create()
    deleted_user = UserFactory.create()
    unchanged_user = UserFactory.create()
    grades = {
        run_user: CourseRunGradeFactory.create(
            course_run=course_run, user=run_user, grade=0.5, passed=True
        )
        for run_user in (created_user, deleted_user, unchanged_user)
    }

    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(grade, run_user) for run_user, grade in grades.items()],
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        side_effect=[(grade, False, True) for grade in grades.values()],
    )
    mock_process = mocker.patch(
        "courses.api.process_course_run_grade_certificate",
        side_effect=[
            (mocker.Mock(), True, False),  # created
            (None, False, True),  # deleted
            (None, False, False),  # unchanged
        ],
    )

    generate_course_run_certificates(course_run=course_run, force=True)

    assert all(
        call.kwargs["defer_hubspot_sync"] is True
        for call in mock_process.call_args_list
    )
    patched_batch_sync.assert_called_once_with({created_user.id, deleted_user.id})


@patch("courses.signals.upsert_custom_properties")
def test_generate_course_certificates_single_user_syncs_immediately(
    mock_upsert_custom_properties,
    mocker,
    user,
):
    """The single-user path (e.g. webhook) should keep the real-time per-user sync"""
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    patched_batch_sync = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_users_batch"
    )
    course_run = CourseRunFactory.create(certificate_available_date=now_in_utc())
    grade = CourseRunGradeFactory.create(
        course_run=course_run, user=user, grade=0.5, passed=True
    )

    mocker.patch(
        "courses.api.exception_logging_generator",
        return_value=[(grade, user)],
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(grade, True, False),
    )
    mock_process = mocker.patch(
        "courses.api.process_course_run_grade_certificate",
        return_value=(mocker.Mock(), True, False),
    )

    generate_course_run_certificates(user=user, course_run=course_run, force=True)

    assert mock_process.call_args.kwargs["defer_hubspot_sync"] is False
    patched_batch_sync.assert_not_called()


@pytest.mark.parametrize(
    ("enrollment_mode", "grade", "passed", "should_create_cert"),
    [
        (EDX_ENROLLMENT_VERIFIED_MODE, 0.80, True, True),
        (EDX_ENROLLMENT_VERIFIED_MODE, 0.30, False, False),
        (EDX_ENROLLMENT_AUDIT_MODE, 0.80, True, False),
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_webhook_certificate_status(  # noqa: PLR0913
    mock_upsert_custom_properties,
    mocker,
    user,
    enrollment_mode,
    grade,
    passed,
    should_create_cert,
):
    """Test that the webhook path creates a certificate based on enrollment mode and grade"""
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, enrollment_mode=enrollment_mode
    )
    course_run = enrollment.run
    grade_obj = CourseRunGradeFactory.create(
        course_run=course_run, user=user, grade=grade, passed=passed
    )

    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    mocker.patch(
        "courses.api.get_edx_grades_with_users",
        return_value=iter([(grade_obj, user)]),
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(grade_obj, True, False),
    )

    generate_course_run_certificates(user=user, course_run=course_run, force=True)

    assert (
        CourseRunCertificate.objects.filter(user=user, course_run=course_run).exists()
        == should_create_cert
    )


@patch("courses.signals.upsert_custom_properties")
def test_webhook_certificate_already_exists(
    mock_upsert_custom_properties,
    mocker,
    passed_grade_with_enrollment,
):
    """Test that the webhook path returns certificate_exists when certificate already created"""
    course_run = passed_grade_with_enrollment.course_run
    user = passed_grade_with_enrollment.user

    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.get_edx_grades_with_users",
        return_value=iter([(passed_grade_with_enrollment, user)]),
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(passed_grade_with_enrollment, False, False),
    )

    # First call creates the certificate
    generate_course_run_certificates(user=user, course_run=course_run, force=True)
    assert CourseRunCertificate.objects.filter(
        user=user, course_run=course_run
    ).exists()

    # Mock the grade fetch again for second call
    mocker.patch(
        "courses.api.get_edx_grades_with_users",
        return_value=iter([(passed_grade_with_enrollment, user)]),
    )

    # Second call should not create a duplicate certificate
    generate_course_run_certificates(user=user, course_run=course_run, force=True)
    assert (
        CourseRunCertificate.objects.filter(user=user, course_run=course_run).count()
        == 1
    )


@patch("courses.signals.upsert_custom_properties")
def test_webhook_certificate_bypasses_certificate_available_date(
    mock_upsert_custom_properties,
    mocker,
    passed_grade_with_enrollment,
):
    """Test that the webhook path creates a certificate even when certificate_available_date is in the future"""
    course_run = passed_grade_with_enrollment.course_run
    user = passed_grade_with_enrollment.user

    # Set certificate_available_date to far in the future
    course_run.is_self_paced = False
    course_run.certificate_available_date = now_in_utc() + timedelta(days=365)
    course_run.save()

    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.get_edx_grades_with_users",
        return_value=iter([(passed_grade_with_enrollment, user)]),
    )
    mocker.patch(
        "courses.api.ensure_course_run_grade",
        return_value=(passed_grade_with_enrollment, True, False),
    )

    generate_course_run_certificates(user=user, course_run=course_run, force=True)

    assert CourseRunCertificate.objects.filter(
        user=user, course_run=course_run
    ).exists()


def test_webhook_no_grade_from_edx(
    mocker,
    user,
):
    """Test that the webhook path handles the case when no grade is found in edX"""
    course_run = CourseRunFactory.create()

    mocker.patch(
        "courses.api.get_edx_grades_with_users",
        return_value=iter([]),
    )

    generate_course_run_certificates(user=user, course_run=course_run, force=True)

    assert not CourseRunCertificate.objects.filter(
        user=user, course_run=course_run
    ).exists()


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificates_access(mock_upsert_custom_properties, mocker):
    """Tests that the revoke and unrevoke for a course run certificates sets the states properly"""
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    test_certificate = CourseRunCertificateFactory.create(is_revoked=False)

    # Revoke a certificate
    manage_course_run_certificate_access(
        user=test_certificate.user,
        courseware_id=test_certificate.course_run.courseware_id,
        revoke_state=True,
    )

    test_certificate.refresh_from_db()
    assert test_certificate.is_revoked is True

    # Unrevoke a certificate
    manage_course_run_certificate_access(
        user=test_certificate.user,
        courseware_id=test_certificate.course_run.courseware_id,
        revoke_state=False,
    )
    test_certificate.refresh_from_db()
    assert test_certificate.is_revoked is False


@pytest.mark.parametrize(
    "grade, letter_grade, should_force_pass, is_passed",  # noqa: PT006
    [
        (0.0, "F", True, False),
        (0.1, "F", True, True),
        (0.5, "C", False, False),
        (0.5, "C", True, True),
    ],
)
def test_override_user_grade(grade, letter_grade, should_force_pass, is_passed):
    """Test the override grade overrides the user grade properly"""
    test_grade = CourseRunGradeFactory.create()
    override_user_grade(
        user=test_grade.user,
        override_grade=grade,
        letter_grade=letter_grade,
        courseware_id=test_grade.course_run.courseware_id,
        should_force_pass=should_force_pass,
    )
    test_grade.refresh_from_db()
    assert test_grade.grade == grade
    assert test_grade.passed is is_passed
    assert test_grade.letter_grade == letter_grade
    assert test_grade.set_by_admin is True


def test_create_run_enrollments_upgrade_edx_request_failure(mocker, user):
    """
    create_run_enrollments should call the edX API to create/update enrollments, and set the enrollment mode properly
    on mitxonline.  If the edx API call to update the course_mode from audit -> verified fails, then edx_request_success
    should return as False and the course_run_enrollment's edx_enrolled value should be set to False.
    In addition, tests to make sure there's a ProgramEnrollment for the course.
    """
    test_course_run = CourseRunFactory.create()
    patched_edx_enroll = mocker.patch("courses.api.enroll_in_edx_course_runs")
    patched_send_enrollment_email = mocker.patch(
        "courses.api.mail_api.send_course_run_enrollment_email"
    )
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        runs=[test_course_run],
        keep_failed_enrollments=True,
        mode=EDX_ENROLLMENT_AUDIT_MODE,
    )
    patched_edx_enroll.assert_called_once_with(
        user,
        [test_course_run],
        mode=EDX_ENROLLMENT_AUDIT_MODE,
    )

    patched_send_enrollment_email.assert_called_once()
    assert edx_request_success is True
    assert successful_enrollments[0].enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE

    patched_edx_enroll = mocker.patch(
        "courses.api.enroll_in_edx_course_runs",
        side_effect=UnknownEdxApiEnrollException(user, test_course_run, Exception()),
    )
    patched_log_exception = mocker.patch("courses.api.log.exception")  # noqa: F841
    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        runs=[test_course_run],
        keep_failed_enrollments=True,
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )

    patched_edx_enroll.assert_called_once_with(
        user,
        [test_course_run],
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )

    assert edx_request_success is False
    assert successful_enrollments[0].enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert successful_enrollments[0].edx_enrolled == False  # noqa: E712


@pytest.mark.parametrize(
    ("enrollment_mode", "active", "expect_cert"),
    [
        (None, None, False),
        (EDX_ENROLLMENT_AUDIT_MODE, False, False),
        (EDX_ENROLLMENT_AUDIT_MODE, True, True),
        (PROGRAM_ENROLLMENT_UPGRADE_MODE, True, True),
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_enrollment_mode_not_required(  # noqa: PLR0913
    mock_upsert_custom_properties,
    user,
    mocker,
    default_mode_records,
    enrollment_mode,
    active,
    expect_cert,
):
    """
    A program certificate needs an active program enrollment in any mode: the
    mode records a purchase, not certificate eligibility.
    """
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    course = CourseFactory.create()
    program = ProgramFactory.create()
    program.requirements_root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    program.add_requirement(course)
    course_run = CourseRunFactory.create(course=course)
    course_run.enrollment_modes.set(default_mode_records)
    CourseRunEnrollmentFactory.create(
        run=course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    CourseRunCertificateFactory.create(user=user, course_run=course_run)
    # The course certificate's signal may already have generated one
    ProgramCertificate.all_objects.filter(user=user, program=program).delete()

    if enrollment_mode:
        ProgramEnrollmentFactory.create(
            user=user, program=program, enrollment_mode=enrollment_mode, active=active
        )

    certificate, created = generate_program_certificate(user=user, program=program)

    assert created is expect_cert
    assert isinstance(certificate, ProgramCertificate) is expect_cert


def test_generate_program_certificate_failure_missing_certificates(
    user,
    program_with_requirements,  # noqa: F811
    default_mode_records,
):
    """
    Test that generate_program_certificate return (None, False) and not create program certificate
    if there is not any course_run certificate for the given course.
    """
    course = CourseFactory.create()
    courseruns = CourseRunFactory.create_batch(3, course=course)
    for run in courseruns:
        run.enrollment_modes.set(default_mode_records)
        run.save()

    program_with_requirements.program.add_requirement(course)

    result = generate_program_certificate(
        user=user, program=program_with_requirements.program
    )
    assert result == (None, False)
    assert len(ProgramCertificate.objects.all()) == 0


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_failure_not_all_passed(  # noqa: PLR0913
    mock_upsert_custom_properties,
    caplog,
    user,
    program_with_requirements,  # noqa: F811
    mocker,
    default_mode_records,
):
    """
    Test that generate_program_certificate return (None, False) and not create program certificate
    if there is not any course_run certificate for the given course.
    """
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    ProgramEnrollment.objects.create(
        user=user,
        program=program_with_requirements.program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    courses = CourseFactory.create_batch(3)
    course_runs = CourseRunFactory.create_batch(3, course=factory.Iterator(courses))
    for run in course_runs:
        run.enrollment_modes.set(default_mode_records)
        run.save()

    CourseRunCertificateFactory.create_batch(
        2, user=user, course_run=factory.Iterator(course_runs)
    )
    program = program_with_requirements.program
    program.add_requirement(courses[0])
    program.add_requirement(courses[1])
    program.add_requirement(courses[2])

    result = generate_program_certificate(user=user, program=program)
    assert result == (None, False)
    assert len(ProgramCertificate.objects.all()) == 0
    assert "Skipping program enrollment certificate" not in caplog.messages


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_success_single_requirement_course(
    mock_upsert_custom_properties, user, mocker, default_mode_records
):
    """
    Test that generate_program_certificate generates a program certificate for a Program with a single required Course.
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    course = CourseFactory.create()
    program = ProgramFactory.create()
    ProgramEnrollment.objects.create(
        user=user,
        program=program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    root_node = program.requirements_root

    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    program.add_requirement(course)
    course_run = CourseRunFactory.create(course=course)
    course_run.enrollment_modes.set(default_mode_records)
    course_run.save()
    CourseRunEnrollmentFactory.create(
        run=course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    CourseRunGradeFactory.create(course_run=course_run, user=user, passed=True, grade=1)

    CourseRunCertificateFactory.create(user=user, course_run=course_run)

    certificate, created = generate_program_certificate(user=user, program=program)
    assert created is True
    assert isinstance(certificate, ProgramCertificate)
    assert len(ProgramCertificate.objects.all()) == 1
    patched_sync_hubspot_user.assert_called_once_with(user)


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_success_multiple_required_courses(
    mock_upsert_custom_properties, user, mocker, default_mode_records
):
    """
    Test that generate_program_certificate generate a program certificate
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    courses = CourseFactory.create_batch(3)
    program = ProgramFactory.create()
    ProgramEnrollment.objects.create(
        user=user,
        program=program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    root_node = program.requirements_root

    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    for course in courses:
        program.add_requirement(course)
    course_runs = CourseRunFactory.create_batch(3, course=factory.Iterator(courses))
    for run in course_runs:
        run.enrollment_modes.set(default_mode_records)
        run.save()

    CourseRunEnrollmentFactory.create_batch(
        3,
        run=factory.Iterator(course_runs),
        user=user,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )
    CourseRunCertificateFactory.create_batch(
        3, user=user, course_run=factory.Iterator(course_runs)
    )

    certificate, created = generate_program_certificate(user=user, program=program)
    assert created is True
    assert isinstance(certificate, ProgramCertificate)
    assert len(ProgramCertificate.objects.all()) == 1
    patched_sync_hubspot_user.assert_called_once_with(user)


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_success_minimum_electives_not_met(
    mock_upsert_custom_properties, user, mocker, default_mode_records
):
    """
    Test that generate_program_certificate does not generate a program certificate if minimum electives have not been met.
    """
    courses = CourseFactory.create_batch(3)
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    # Create Program with 2 minimum elective courses.
    program = ProgramFactory.create()
    ProgramEnrollment.objects.create(
        user=user,
        program=program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    root_node = program.requirements_root

    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF,
        operator_value=2,
        title="Elective Courses",
    )
    required_course1 = courses[0]
    elective_course1 = courses[1]
    elective_course2 = courses[2]
    program.add_requirement(required_course1)
    program.add_elective(elective_course1)
    program.add_elective(elective_course2)

    required_course1_course_run = CourseRunFactory.create(course=required_course1)
    elective_course1_course_run = CourseRunFactory.create(course=elective_course1)
    elective_course2_course_run = CourseRunFactory.create(course=elective_course2)

    required_course1_course_run.enrollment_modes.set(default_mode_records)
    required_course1_course_run.save()
    elective_course1_course_run.enrollment_modes.set(default_mode_records)
    elective_course1_course_run.save()
    elective_course2_course_run.enrollment_modes.set(default_mode_records)
    elective_course2_course_run.save()

    # User has a certificate for required_course1 and elective_course1 only. No certificate for elective_course2.
    CourseRunCertificateFactory.create(
        user=user, course_run=required_course1_course_run
    )
    CourseRunCertificateFactory.create(
        user=user, course_run=elective_course1_course_run
    )

    _, created = generate_program_certificate(user=user, program=program)
    assert created is False
    assert len(ProgramCertificate.objects.all()) == 0


@pytest.mark.parametrize(
    "has_program_enrollment",
    [
        True,
        False,
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_force_generate_program_certificate_success(  # noqa: PLR0913
    mock_upsert_custom_properties,
    user,
    program_with_requirements,  # noqa: F811
    mocker,
    has_program_enrollment,
    caplog,
):
    """
    Test that force creating a program certificate with generate_program_certificate generates
    a program certificate without matching program certificate requirements.
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    if has_program_enrollment:
        ProgramEnrollment.objects.create(
            user=user,
            program=program_with_requirements.program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )

    courses = CourseFactory.create_batch(3)
    course_runs = CourseRunFactory.create_batch(3, course=factory.Iterator(courses))
    CourseRunCertificateFactory.create_batch(
        2, user=user, course_run=factory.Iterator(course_runs)
    )
    program = program_with_requirements.program
    program.add_requirement(courses[0])
    program.add_requirement(courses[1])
    program.add_requirement(courses[2])

    certificate, created = generate_program_certificate(
        user=user, program=program, force_create=True
    )
    assert created is True
    assert isinstance(certificate, ProgramCertificate)
    assert len(ProgramCertificate.objects.all()) == 1
    patched_sync_hubspot_user.assert_called_once_with(user)

    if not has_program_enrollment:
        assert "Skipping program enrollment certificate" not in caplog.messages


def test_generate_program_certificate_already_exist(
    user,
    program_with_empty_requirements,  # noqa: F811
):
    """
    Test that generate_program_certificate return (None, False) and not create program certificate
    if program certificate already exist.
    """
    ProgramEnrollment.objects.create(
        user=user,
        program=program_with_empty_requirements,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    program_certificate = ProgramCertificateFactory.create(
        program=program_with_empty_requirements, user=user
    )
    result = generate_program_certificate(
        user=user, program=program_with_empty_requirements
    )
    assert result == (program_certificate, False)
    assert len(ProgramCertificate.objects.all()) == 1


def test_generate_program_certificate_existing_revoked_returns_existing(
    user,
    program_with_empty_requirements,  # noqa: F811
):
    """Existing revoked certificates should be returned instead of re-created."""
    ProgramEnrollment.objects.create(
        user=user,
        program=program_with_empty_requirements,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    program_certificate = ProgramCertificateFactory.create(
        program=program_with_empty_requirements,
        user=user,
        is_revoked=True,
    )

    result = generate_program_certificate(
        user=user, program=program_with_empty_requirements
    )

    assert result == (program_certificate, False)
    assert (
        ProgramCertificate.all_objects.filter(
            user=user,
            program=program_with_empty_requirements,
        ).count()
        == 1
    )


@pytest.mark.parametrize("force_create", [True, False])
def test_generate_program_certificate_no_program_page(
    user,
    program_with_empty_requirements,  # noqa: F811
    force_create,
):
    """No program certificate should be created when the program has no CMS page at all."""
    program = program_with_empty_requirements
    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    # Deleted via a queryset, not `program.page`, so we don't leave a stale
    # cached reverse-OneToOne reference on the `program` instance that the
    # function under test also operates on.
    ProgramPage.objects.filter(program=program).delete()

    result = generate_program_certificate(
        user=user, program=program, force_create=force_create
    )
    assert result == (None, False)
    assert not ProgramCertificate.all_objects.exists()


@pytest.mark.parametrize("force_create", [True, False])
def test_generate_program_certificate_no_certificate_child_page(
    user,
    program_with_empty_requirements,  # noqa: F811
    force_create,
):
    """No program certificate should be created when the program page has no certificate child page."""
    program = program_with_empty_requirements
    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    program.program_page.certificate_page.delete()

    result = generate_program_certificate(
        user=user, program=program, force_create=force_create
    )
    assert result == (None, False)
    assert not ProgramCertificate.all_objects.exists()


@pytest.mark.parametrize("force_create", [True, False])
def test_generate_program_certificate_unpublished_certificate_page(
    user,
    program_with_empty_requirements,  # noqa: F811
    force_create,
):
    """No program certificate should be created when the certificate page exists but is unpublished."""
    program = program_with_empty_requirements
    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    certificate_page = program.program_page.certificate_page
    certificate_page.live = False
    certificate_page.save()

    result = generate_program_certificate(
        user=user, program=program, force_create=force_create
    )
    assert result == (None, False)
    assert not ProgramCertificate.all_objects.exists()


def test_generate_program_certificate_uses_current_revision_despite_stale_cache(
    user,
    program_with_empty_requirements,  # noqa: F811
    mocker,
):
    """
    A program certificate gets the certificate page's current latest revision
    even if the Program object has a stale cached certificate_page.
    """
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    program = program_with_empty_requirements
    stale_certificate_page = program.certificate_page
    new_revision = CertificatePage.objects.get(
        pk=stale_certificate_page.pk
    ).save_revision()
    assert stale_certificate_page.get_latest_revision() != new_revision

    certificate, created = generate_program_certificate(
        user=user, program=program, force_create=True
    )

    assert created is True
    assert certificate.certificate_page_revision == new_revision


def test_generate_program_certificate_integrity_error(
    user,
    program_with_empty_requirements,  # noqa: F811
    mocker,
):
    """
    An IntegrityError creating the certificate is logged and reported as
    "not created" rather than raised, since this also runs from an on_commit
    callback.
    """
    mocker.patch.object(
        ProgramCertificate.all_objects, "get_or_create", side_effect=IntegrityError
    )
    patched_log = mocker.patch("courses.api.log")

    result = generate_program_certificate(
        user=user, program=program_with_empty_requirements, force_create=True
    )

    assert result == (None, False)
    patched_log.exception.assert_called_once()


@pytest.mark.parametrize("force_create", [True, False])
def test_generate_program_certificate_certificates_disabled(
    user,
    program_with_empty_requirements,  # noqa: F811
    force_create,
):
    """No program certificate should be created when certificates are disabled for the program."""
    program = program_with_empty_requirements
    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    program.certificates_disabled = True
    program.save()

    result = generate_program_certificate(
        user=user, program=program, force_create=force_create
    )
    assert result == (None, False)
    assert not ProgramCertificate.all_objects.exists()


def test_program_certificates_access():
    """Tests that the revoke and unrevoke for a program certificates sets the states properly"""
    test_certificate = ProgramCertificateFactory.create(is_revoked=False)
    ProgramEnrollment.objects.create(
        user=test_certificate.user,
        program=test_certificate.program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )

    # Revoke a program certificate
    manage_program_certificate_access(
        user=test_certificate.user,
        program=test_certificate.program,
        revoke_state=True,
    )

    test_certificate.refresh_from_db()
    assert test_certificate.is_revoked is True

    # Unrevoke a program certificate
    manage_program_certificate_access(
        user=test_certificate.user,
        program=test_certificate.program,
        revoke_state=False,
    )
    test_certificate.refresh_from_db()
    assert test_certificate.is_revoked is False


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_failure_not_all_passed_nested_elective_stipulation(
    mock_upsert_custom_properties,
    user,
    mocker,
    default_mode_records,
):
    """
    Test that generate_program_certificate returns (None, False) and does not create a program certificate
    if the learner has not met the elective requirements due to a nested operator.
    """
    courses = CourseFactory.create_batch(3)
    course_runs = CourseRunFactory.create_batch(3, course=factory.Iterator(courses))
    for run in course_runs:
        run.enrollment_modes.set(default_mode_records)
        run.save()
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    # Create Program
    program = ProgramFactory.create()
    ProgramEnrollment.objects.create(
        user=user,
        program=program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    root_node = program.requirements_root

    root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )

    # Add main electives requirement.
    elective_courses_node = root_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF,
        operator_value=2,
        title="Elective Courses",
    )

    # Add stipulation to electives.
    # Only 1 course belonging to this subset is counted towards the Program's elective requirement.
    mut_exclusive_courses_node = elective_courses_node.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF,
        operator_value=1,
    )
    # Add 2 courses within the stipulation.
    mut_exclusive_courses_node.add_child(
        node_type=ProgramRequirementNodeType.COURSE, course=courses[1]
    )
    mut_exclusive_courses_node.add_child(
        node_type=ProgramRequirementNodeType.COURSE, course=courses[2]
    )

    # Create certificates for both courses within the stipulation.
    CourseRunCertificateFactory.create(user=user, course_run=course_runs[1])
    CourseRunCertificateFactory.create(user=user, course_run=course_runs[2])

    # Only one of the two certificates for courses in the elective stipulation should contribute towards
    # the Program's elective requirements.
    result = generate_program_certificate(user=user, program=program)
    assert result == (None, False)
    assert len(ProgramCertificate.objects.all()) == 0


@pytest.mark.parametrize(
    (
        "has_main_enroll",
        "has_sub_enroll",
        "sub_is_audit_only",
        "sub_course_passed",
    ),
    [
        (
            True,
            True,
            False,
            True,
        ),
        (
            True,
            True,
            False,
            False,
        ),
        (
            True,
            False,
            False,
            True,
        ),
        (
            True,
            False,
            False,
            False,
        ),
        (False, True, False, True),
        (
            False,
            False,
            False,
            True,
        ),
        (
            True,
            True,
            True,
            True,
        ),
        (
            True,
            True,
            True,
            False,
        ),
    ],
)
@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_with_subprogram_requirement(  # noqa: PLR0913
    mock_upsert_custom_properties,
    user,
    mocker,
    default_mode_records,
    has_main_enroll,
    has_sub_enroll,
    sub_is_audit_only,
    sub_course_passed,
):
    """
    Test that generate_program_certificate considers sub-program (nested program)
    requirements when determining if a user has earned a program certificate.
    """
    patched_sync_hubspot_user = mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    # Create a sub-program that the user will complete
    modes = (
        [EnrollmentModeFactory(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)]
        if sub_is_audit_only
        else [
            EnrollmentModeFactory(mode_slug=EDX_ENROLLMENT_AUDIT_MODE),
            EnrollmentModeFactory(mode_slug=EDX_ENROLLMENT_VERIFIED_MODE),
        ]
    )
    sub_program = ProgramFactory.create(enrollment_modes=modes)
    sub_course = CourseFactory.create()
    sub_program.add_requirement(sub_course)

    if has_sub_enroll:
        ProgramEnrollment.objects.create(
            user=user,
            program=sub_program,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
            if sub_is_audit_only
            else PROGRAM_ENROLLMENT_UPGRADE_MODE,
        )

    # Create the main program that requires the sub-program
    main_program = ProgramFactory.create()
    main_program.add_program_requirement(sub_program)

    if has_main_enroll:
        # The enrollment mode doesn't gate the certificate, so audit is enough
        ProgramEnrollment.objects.create(
            user=user,
            program=main_program,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        )

    # User completes the sub-program course and gets a certificate
    sub_course_run = CourseRunFactory.create(course=sub_course)
    sub_course_run.enrollment_modes.set(default_mode_records)
    sub_course_run.save()
    CourseRunEnrollmentFactory.create(
        run=sub_course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    CourseRunGradeFactory.create(
        course_run=sub_course_run, user=user, passed=True, grade=1
    )
    CourseRunCertificateFactory.create(user=user, course_run=sub_course_run)

    # Test sub-program certificate (user has completed sub-program requirements)
    sub_certificate, sub_created = generate_program_certificate(
        user=user, program=sub_program
    )
    if has_sub_enroll:
        # Neither the sub-program's enrollment mode nor its offered modes gate
        # its certificate
        assert sub_created is True
        assert isinstance(sub_certificate, ProgramCertificate)

    # Now try to generate main program certificate
    # It should succeed if the user has a certificate for the required sub-program
    main_certificate, main_created = generate_program_certificate(
        user=user, program=main_program
    )
    if has_main_enroll and has_sub_enroll and sub_course_passed:
        # Should only get a certificate if we had a cert (or a passing grade!)
        # in the sub. So, we'd have to have been enrolled there, too.
        assert main_created is True
        assert isinstance(main_certificate, ProgramCertificate)
        assert len(ProgramCertificate.objects.all()) == 2
        patched_sync_hubspot_user.assert_called()

    if not has_main_enroll or not has_sub_enroll:
        assert (
            ProgramCertificate.objects.filter(
                program__in=[main_program, sub_program], user=user
            ).count()
            < 2
        )


@patch("courses.signals.upsert_custom_properties")
def test_generate_program_certificate_with_revoked_subprogram_certificate(
    mock_upsert_custom_properties, user, mocker
):
    """
    Test that generate_program_certificate does NOT consider revoked sub-program certificates
    when determining if a user has earned a program certificate.
    """
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    # Create a sub-program
    sub_program = ProgramFactory.create()
    sub_course = CourseFactory.create()
    sub_program.add_requirement(sub_course)

    ProgramEnrollment.objects.create(
        user=user,
        program=sub_program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )

    # Create the main program that requires the sub-program
    main_program = ProgramFactory.create()
    main_program.add_program_requirement(sub_program)

    ProgramEnrollment.objects.create(
        user=user,
        program=main_program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )

    # User completes the sub-program and gets a certificate, but it gets revoked
    sub_course_run = CourseRunFactory.create(course=sub_course)
    CourseRunEnrollmentFactory.create(
        run=sub_course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    CourseRunGradeFactory.create(
        course_run=sub_course_run, user=user, passed=True, grade=1
    )
    CourseRunCertificateFactory.create(user=user, course_run=sub_course_run)

    # Generate and then revoke sub-program certificate
    sub_certificate, sub_created = generate_program_certificate(
        user=user, program=sub_program
    )
    assert sub_created is True
    assert isinstance(sub_certificate, ProgramCertificate)
    sub_certificate.is_revoked = True
    sub_certificate.save()

    # Try to generate main program certificate
    # It should fail because the sub-program certificate is revoked
    main_certificate, main_created = generate_program_certificate(
        user=user, program=main_program
    )
    assert main_created is False
    assert main_certificate is None
    # Only the revoked sub-program certificate should exist
    assert len(ProgramCertificate.objects.filter(is_revoked=False)) == 0
    assert len(ProgramCertificate.all_objects.all()) == 1


def test_generate_program_certificate_audit_courses(user, default_mode_records):
    """
    Test that the certificates generate OK if the program has courses that are
    audit-only.

    Worth noting: simply having a passing grade in a course that you're auditing,
    when the course has a verified mode in it, should not grant you a certificate.
    """

    program = ProgramFactory.create()
    program.requirements_root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )

    cert_course = CourseFactory.create()
    cert_course_run = CourseRunFactory.create(course=cert_course)
    cert_course_run.enrollment_modes.set(default_mode_records)
    cert_course.save()

    audit_course = CourseFactory.create()
    audit_course_run = CourseRunFactory.create(course=audit_course, enrollment_modes=[])
    # Potential flakiness: if the fixture is changed and these aren't in the right
    # order, this will be wrong.
    audit_course_run.enrollment_modes.add(default_mode_records[0])
    audit_course.save()

    program.add_requirement(cert_course)
    program.add_requirement(audit_course)

    # Add some additional course runs for the audit course.
    # This test missed a case - if the course had a mix of runs that were both
    # audit-only and not, the certificates wouldn't be generated.

    audit_verified_course_run = CourseRunFactory.create(course=audit_course)
    audit_verified_course_run.enrollment_modes.set(default_mode_records)
    audit_verified_course_run.save()

    ProgramEnrollment.objects.create(
        user=user,
        program=program,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
    )
    CourseRunEnrollment.objects.create(
        user=user,
        run=cert_course_run,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
    )
    CourseRunEnrollment.objects.create(
        user=user,
        run=audit_course_run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
    )

    CourseRunGradeFactory.create(
        course_run=cert_course_run,
        user=user,
        passed=True,
    )
    audit_grade = CourseRunGradeFactory.create(
        course_run=audit_course_run,
        user=user,
        passed=False,
    )

    # This should fail - you have neither a cert in the cert run, nor a passing
    # grade in the audit course, so you don't meet the requirements.
    result = generate_program_certificate(user, program)
    assert result == (None, False)

    audit_grade.passed = True
    audit_grade.save()

    # This should also fail - you don't have a cert in the cert run, but a passing
    # grade in the audit course. You need both, so you don't meet the requirements.
    result = generate_program_certificate(user, program)
    assert result == (None, False)

    audit_grade.passed = False
    audit_grade.save()

    CourseRunCertificateFactory.create(
        user=user,
        course_run=cert_course_run,
    )

    # This should also fail - you have a cert in the cert run, but no passing
    # grade in the audit course, so you still don't meet the requirements.
    result = generate_program_certificate(user, program)
    assert result == (None, False)

    audit_grade.passed = True
    audit_grade.save()

    # This should succeed - you have a cert in the cert run, and a passing grade
    # in the audit run, so you're good now.
    cert, created = generate_program_certificate(user, program)
    assert created
    assert isinstance(cert, ProgramCertificate)


@pytest.mark.parametrize(
    "mocked_api_response, expect_success",  # noqa: PT006
    [
        [  # noqa: PT007
            [
                CourseDetail(
                    {
                        "id": "course-v1:edX+DemoX+2020_T1",
                        "start": "2019-01-01T00:00:00Z",
                        "end": "2020-02-01T00:00:00Z",
                        "enrollment_start": "2019-01-01T00:00:00Z",
                        "enrollment_end": "2020-02-01T00:00:00Z",
                        "name": "Demonstration Course",
                        "pacing": "self",
                    }
                ),
                CourseDetail(
                    {
                        "id": "course-v1:MITx+6.00.1x+3T2015",
                        "start": "2015-09-15T05:00:00Z",
                        "end": "2015-12-31T05:00:00Z",
                        "enrollment_start": "2015-09-01T00:00:00Z",
                        "enrollment_end": None,
                        "name": "Introduction to Computer Science",
                        "pacing": "instructor",
                    }
                ),
            ],
            True,
        ],
        [  # noqa: PT007
            [
                CourseDetail(
                    {
                        "id": "course-v1:edX+DemoX+2020_T1",
                        "start": "2021-01-01T00:00:00Z",
                        "end": "2020-02-01T00:00:00Z",
                        "enrollment_start": None,
                        "enrollment_end": None,
                        "name": None,
                    }
                )
            ],
            False,
        ],
        [HTTPError(response=Mock(status_code=404)), False],  # noqa: PT007
        [HTTPError(response=Mock(status_code=400)), False],  # noqa: PT007
        [ConnectionError(), False],  # noqa: PT007
    ],
)
def test_sync_course_runs_bulk(settings, mocker, mocked_api_response, expect_success):
    """
    Test that sync_course_runs_bulk fetches data from edX course list API.
    Should fail on API responding with an error, as well as trying to set
    the course run title to None
    """
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105

    mock_client = Mock()
    mocker.patch(
        "courses.api.get_edx_api_course_list_client", return_value=(mock_client, False)
    )

    if isinstance(mocked_api_response, list):
        mock_client.get_courses.return_value = mocked_api_response
    else:
        mock_client.get_courses.side_effect = mocked_api_response

    course_run1 = CourseRunFactory.create(courseware_id="course-v1:edX+DemoX+2020_T1")
    course_run2 = CourseRunFactory.create(courseware_id="course-v1:MITx+6.00.1x+3T2015")

    success_count, failure_count = sync_course_runs([course_run1, course_run2])

    if expect_success:
        course_run1.refresh_from_db()
        course_run2.refresh_from_db()
        assert success_count == 2
        assert failure_count == 0

        assert course_run1.title == mocked_api_response[0].name
        assert course_run1.start_date == mocked_api_response[0].start
        assert course_run1.end_date == mocked_api_response[0].end
        assert course_run1.enrollment_start == mocked_api_response[0].enrollment_start
        assert course_run1.enrollment_end == mocked_api_response[0].enrollment_end
        assert course_run1.is_self_paced == mocked_api_response[0].is_self_paced()

        assert course_run2.title == mocked_api_response[1].name
        assert course_run2.start_date == mocked_api_response[1].start
        assert course_run2.end_date == mocked_api_response[1].end
        assert course_run2.enrollment_start == mocked_api_response[1].enrollment_start
        assert course_run2.enrollment_end == mocked_api_response[1].enrollment_end
        assert course_run2.is_self_paced == mocked_api_response[1].is_self_paced()
    else:
        assert success_count == 0
        # An API error fails the whole batch, so both runs count as failures
        assert failure_count == (2 if isinstance(mocked_api_response, Exception) else 1)


def test_deactivate_run_enrollment_removes_paid_course_run(mocker):
    """
    Test that deactivate_run_enrollment removes PaidCourseRun records to allow B2B re-enrollment.
    """
    mocker.patch("courses.api.unenroll_edx_course_run")
    mocker.patch("courses.api.mail_api.send_course_run_unenrollment_email")

    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    mocker.patch("hubspot_sync.tasks.sync_deal_with_hubspot.apply_async")
    mocker.patch("hubspot_sync.api.get_hubspot_id_for_object")
    mocker.patch("hubspot_sync.api.sync_deal_with_hubspot")

    enrollment = CourseRunEnrollmentFactory.create(edx_enrolled=True)
    fulfilled_order = OrderFactory.create(
        state=OrderStatus.FULFILLED, purchaser=enrollment.user
    )

    PaidCourseRun.objects.create(
        user=enrollment.user, course_run=enrollment.run, order=fulfilled_order
    )

    assert PaidCourseRun.objects.filter(
        user=enrollment.user, course_run=enrollment.run
    ).exists()

    result = deactivate_run_enrollment(
        enrollment, change_status=ENROLL_CHANGE_STATUS_UNENROLLED
    )

    assert result == enrollment
    enrollment.refresh_from_db()
    assert enrollment.active is False
    assert enrollment.change_status == ENROLL_CHANGE_STATUS_UNENROLLED
    assert enrollment.edx_enrolled is False

    assert not PaidCourseRun.objects.filter(
        user=enrollment.user, course_run=enrollment.run
    ).exists()


def test_b2b_re_enrollment_after_multiple_unenrollments(mocker, user):
    """
    Test that users can re-enroll in B2B courses multiple times after unenrolling.

    This integration test verifies that the complete B2B enrollment workflow allows
    for multiple unenroll/re-enroll events.
    """
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.api.unenroll_edx_course_run")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")
    mocker.patch("courses.api.mail_api.send_course_run_unenrollment_email")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")

    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_deal")
    mocker.patch("hubspot_sync.tasks.sync_deal_with_hubspot.apply_async")
    mocker.patch("hubspot_sync.api.get_hubspot_id_for_object")
    mocker.patch("hubspot_sync.api.sync_deal_with_hubspot")

    org_index = OrganizationIndexPageFactory.create()
    org = OrganizationPageFactory.create(parent=org_index)
    contract = ContractPageFactory.create(
        organization=org,
        enrollment_fixed_price=Decimal("0.00"),
        membership_type=CONTRACT_MEMBERSHIP_CODE,
    )
    course_run = CourseRunFactory.create(b2b_contracts=[contract])
    with reversion.create_revision():
        product = ProductFactory.create(
            purchasable_object=course_run, price=contract.enrollment_fixed_price
        )

    user.b2b_contracts.add(contract)
    user.save()

    request = RequestFactory().post("/")
    request.user = user

    result1 = create_b2b_enrollment(request, product)
    assert result1["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS

    enrollment = CourseRunEnrollment.objects.get(user=user, run=course_run)
    assert enrollment.active is True

    Basket.objects.filter(user=user).delete()

    deactivate_run_enrollment(enrollment, change_status=ENROLL_CHANGE_STATUS_UNENROLLED)
    enrollment.refresh_from_db()
    assert enrollment.active is False

    result2 = create_b2b_enrollment(request, product)
    assert result2["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS

    enrollment.refresh_from_db()
    assert enrollment.active is True

    Basket.objects.filter(user=user).delete()

    deactivate_run_enrollment(enrollment, change_status=ENROLL_CHANGE_STATUS_UNENROLLED)
    enrollment.refresh_from_db()
    assert enrollment.active is False

    result3 = create_b2b_enrollment(request, product)
    assert result3["result"] == USER_MSG_TYPE_B2B_ENROLL_SUCCESS

    enrollment.refresh_from_db()
    assert enrollment.active is True


@pytest.mark.parametrize(
    "audit_exists",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "verified_exists",
    [
        True,
        False,
    ],
)
def test_check_course_modes(mocker, audit_exists, verified_exists):
    """Test that the course mode check function works properly."""

    run = CourseRunFactory.create()

    # clear all of these - the appropriate ones should be created later
    EnrollmentMode.objects.all().delete()

    return_modes = []
    audit_mode = CourseMode(
        {
            "course_id": run.courseware_id,
            "mode_slug": "audit",
            "mode_display_name": "Audit",
        }
    )
    verified_mode = CourseMode(
        {
            "course_id": run.courseware_id,
            "mode_slug": "verified",
            "mode_display_name": "Verified",
        }
    )

    if audit_exists:
        return_modes.append(audit_mode)

    if verified_exists:
        return_modes.append(verified_mode)

    mocked_get_modes = mocker.patch(
        "edx_api.course_detail.CourseModes.get_course_modes", return_value=return_modes
    )

    mocked_create_mode = mocker.patch(
        "edx_api.course_detail.CourseModes.create_course_mode",
        side_effect=lambda mode_slug, *args, **kwargs: (  # noqa: ARG005
            audit_mode if mode_slug == "audit" else verified_mode
        ),
    )

    audit_created, verified_created = check_course_modes(run)

    mocked_get_modes.assert_called()
    assert audit_created != audit_exists
    assert verified_created != verified_exists

    assert (
        EnrollmentMode.objects.filter(
            mode_slug__in=[EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE]
        ).count()
        == 2
    )

    if not audit_exists:
        mocked_create_mode.assert_any_call(
            course_id=run.courseware_id,
            mode_slug="audit",
            mode_display_name="Audit",
            description="Audit",
            currency="USD",
            expiration_datetime=None,
            min_price=0,
        )
        assert run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE).exists()

    if not verified_exists:
        mocked_create_mode.assert_any_call(
            course_id=run.courseware_id,
            mode_slug="verified",
            mode_display_name="Verified",
            description="Verified",
            currency="USD",
            expiration_datetime=str(run.upgrade_deadline),
            min_price=10,
        )
        assert run.enrollment_modes.filter(
            mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
        ).exists()


@pytest.mark.parametrize(
    "has_live",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    (
        "has_b2b",
        "has_b2b_live",
    ),
    [
        (True, False),
        (True, True),
        (False, False),
    ],
)
def test_get_certificate_grade_eligible_runs(has_live, has_b2b, has_b2b_live):
    """Test that the eligible run call returns B2B courses as well as regular ones."""

    run = CourseRunFactory.create(certificate_available_date=None, live=has_live)

    if has_b2b:
        b2b_contract = ContractPageFactory.create()
        b2b_run = CourseRunFactory.create(
            certificate_available_date=None,
            b2b_contracts=[b2b_contract],
            live=has_b2b_live,
        )

    eligible_courses = get_certificate_grade_eligible_runs(now=now_in_utc())

    if has_live and has_b2b and has_b2b_live:
        assert eligible_courses.count() == 2
        assert run in eligible_courses
        assert b2b_run in eligible_courses
    elif has_live and ((has_b2b and not has_b2b_live) or not has_b2b):
        assert eligible_courses.count() == 1
        assert run in eligible_courses
    elif has_b2b and has_b2b_live and not has_live:
        assert eligible_courses.count() == 1
        assert b2b_run in eligible_courses
    else:
        assert eligible_courses.count() == 0


@responses.activate
def _run_test_import_courserun_from_edx(  # noqa: PLR0913
    settings,
    live,
    use_specific_course,
    create_depts,
    block_countries,
    price,
    create_cms_page,
    publish_cms_page,
    include_in_learn_catalog,
    ingest_content_files_for_ai,
    is_source_run,
):
    """
    Test that importing a course run from edX works as expected.

    This is the test body - there's some grouping functions below that test
    groups of related functionality, so the test is easier to read/comprehend,
    and so we can run less total tests. (Parametrizing all of these individually
    ended up with 2^10 tests.)
    """

    test_course_key = "course-v1:MITxT+123.45"
    test_course_run_key = f"{test_course_key}+2T2022"
    mocked_detail = _mock_edx_course_detail(test_course_run_key, settings)
    department = "FakeDepartment" if create_depts else DepartmentFactory.create()
    price = Decimal(FAKE.random_number(digits=3)) if price else None
    block_countries = (
        [
            "US",
            "CA",
        ]
        if block_countries
        else None
    )

    if create_cms_page:
        CourseIndexPageFactory.create()

    if use_specific_course:
        use_specific_course = CourseFactory.create().readable_id

    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}/",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )
    # sometimes in CI this gets run without the trailing slash
    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )

    pulled_modes = [
        CourseMode(
            {
                "course_id": test_course_run_key,
                "mode_slug": EDX_ENROLLMENT_AUDIT_MODE,
                "mode_display_name": "Audit",
            }
        ),
        CourseMode(
            {
                "course_id": test_course_run_key,
                "mode_slug": EDX_ENROLLMENT_VERIFIED_MODE,
                "mode_display_name": "Verified",
            }
        ),
    ]

    with patch("courses.api.get_edx_course_modes", return_value=pulled_modes):
        (courserun, page, product) = import_courserun_from_edx(
            course_key=test_course_run_key,
            live=live,
            use_specific_course=use_specific_course,
            create_depts=create_depts,
            block_countries=block_countries,
            price=price,
            create_cms_page=create_cms_page,
            publish_cms_page=publish_cms_page,
            include_in_learn_catalog=include_in_learn_catalog,
            ingest_content_files_for_ai=ingest_content_files_for_ai,
            is_source_run=is_source_run,
            departments=[department],
        )  # pyright: ignore[reportGeneralTypeIssues]

    assert courserun.courseware_id == test_course_run_key
    assert (
        courserun.course.readable_id == use_specific_course
        if use_specific_course
        else test_course_key
    )
    assert courserun.live == live
    assert courserun.is_source_run == is_source_run

    if not use_specific_course:
        if create_depts:
            assert courserun.course.departments.filter(name=department).exists()
        else:
            course_dept = courserun.course.departments.first()
            assert course_dept == department

        if create_cms_page:
            assert page
            assert page.ingest_content_files_for_ai == ingest_content_files_for_ai
            assert page.include_in_learn_catalog == include_in_learn_catalog
            assert page.live == publish_cms_page

    if price:
        assert product
        assert product.price == price

    if block_countries:
        for blocked_country in courserun.course.blocked_countries.all():
            assert blocked_country.country.code in block_countries


@pytest.mark.parametrize(
    (
        "live",
        "is_source_run",
        "create_depts",
        "block_countries",
        "price",
    ),
    [
        (True, True, True, True, True),
        (False, False, False, False, False),
    ],
)
def test_import_courserun_from_edx_basic(  # noqa: PLR0913
    settings, live, is_source_run, create_depts, block_countries, price
):
    """
    Test the more basic options for import_courserun_from_edx.

    These are all unrelated, so setting these flags or specifying these values
    don't affect anything else in the import.
    """

    _run_test_import_courserun_from_edx(
        settings=settings,
        live=live,
        use_specific_course=False,
        create_depts=create_depts,
        block_countries=block_countries,
        price=price,
        create_cms_page=False,
        publish_cms_page=False,
        include_in_learn_catalog=False,
        ingest_content_files_for_ai=False,
        is_source_run=is_source_run,
    )


@pytest.mark.parametrize(
    (
        "use_specific_course",
        "create_cms_page",
        "publish_cms_page",
        "include_in_learn_catalog",
        "ingest_content_files_for_ai",
    ),
    [
        (True, False, False, False, False),
        (
            False,
            True,
            False,
            False,
            False,
        ),
        (
            False,
            True,
            True,
            True,
            True,
        ),
    ],
)
def test_import_courserun_from_edx_specific_course_pages(  # noqa: PLR0913
    settings,
    use_specific_course,
    create_cms_page,
    publish_cms_page,
    include_in_learn_catalog,
    ingest_content_files_for_ai,
):
    """
    Test the specific course functionality and the page creation functionality.

    These are related - if you specify a specific course, it should ignore any
    of the CMS-related flags.
    """

    _run_test_import_courserun_from_edx(
        settings=settings,
        live=True,
        use_specific_course=use_specific_course,
        create_depts=False,
        block_countries=False,
        price=False,
        create_cms_page=create_cms_page,
        publish_cms_page=publish_cms_page,
        include_in_learn_catalog=include_in_learn_catalog,
        ingest_content_files_for_ai=ingest_content_files_for_ai,
        is_source_run=False,
    )


@responses.activate
def test_import_courserun_from_edx_pulls_enrollment_modes(settings):
    """Imported course runs should store enrollment modes from edX."""
    test_course_key = "course-v1:MITxT+123.45"
    test_course_run_key = f"{test_course_key}+2T2022"
    mocked_detail = _mock_edx_course_detail(test_course_run_key, settings)
    department = DepartmentFactory.create()

    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}/",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )
    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )

    audit_mode = CourseMode(
        {
            "course_id": test_course_run_key,
            "mode_slug": "audit",
            "mode_display_name": "Audit",
        }
    )
    verified_mode = CourseMode(
        {
            "course_id": test_course_run_key,
            "mode_slug": "verified",
            "mode_display_name": "Verified",
        }
    )

    with patch(
        "courses.api.get_edx_course_modes", return_value=[audit_mode, verified_mode]
    ):
        courserun, _page, _product = import_courserun_from_edx(
            course_key=test_course_run_key,
            live=True,
            create_depts=False,
            departments=[department],
        )

    assert courserun.enrollment_modes.filter(
        mode_slug=EDX_ENROLLMENT_AUDIT_MODE
    ).exists()
    assert courserun.enrollment_modes.filter(
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
    ).exists()


@responses.activate
def test_import_courserun_from_edx_calls_pull_course_modes(settings, mocker):
    """Import should invoke enrollment mode sync for the new course run."""
    test_course_key = "course-v1:MITxT+123.45"
    test_course_run_key = f"{test_course_key}+2T2022"
    mocked_detail = _mock_edx_course_detail(test_course_run_key, settings)
    department = DepartmentFactory.create()

    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}/",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )
    responses.get(
        url=f"{settings.OPENEDX_API_BASE_URL}/api/courses/v1/courses/{test_course_run_key}",
        json=mocked_detail,
        status=status.HTTP_200_OK,
    )

    mocked_pull_course_modes = mocker.patch(
        "courses.api.pull_course_modes", return_value=([], 0)
    )

    courserun, _page, _product = import_courserun_from_edx(
        course_key=test_course_run_key,
        live=True,
        create_depts=False,
        departments=[department],
    )

    mocked_pull_course_modes.assert_called_once_with(courserun)


@pytest.mark.parametrize(
    "add_pre_path",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "add_suffix",
    [
        True,
        False,
    ],
)
def test_generate_openedx_course_url(settings, add_pre_path, add_suffix):
    """Test that course home URL generation works as expected."""

    course_key = "course-v1:TestX+12.345q+9T2199"
    settings.OPENEDX_COURSE_BASE_URL = FAKE.url()

    if add_pre_path:
        settings.OPENEDX_COURSE_BASE_URL += FAKE.uri_path(3)

    settings.OPENEDX_COURSE_BASE_URL_SUFFIX = FAKE.uri_path(1) if add_suffix else None

    generated_url = generate_openedx_course_url(course_key)

    assert course_key in generated_url
    assert settings.OPENEDX_COURSE_BASE_URL in generated_url

    if add_suffix and settings.OPENEDX_COURSE_BASE_URL_SUFFIX:
        assert settings.OPENEDX_COURSE_BASE_URL_SUFFIX in generated_url
    else:
        assert not settings.OPENEDX_COURSE_BASE_URL_SUFFIX


FAKE_PROOF_PAYLOAD = {
    "type": "DataIntegrityProof",
    "created": "2025-12-12T17:52:25Z",
    "verificationMethod": "did:key:z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS#z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS",
    "cryptosuite": "eddsa-rdfc-2022",
    "proofPurpose": "assertionMethod",
    "proofValue": "z5UBb8q7StJLsA839GjyMrFsB6atZRkeXx2MCmgaB6D4mDvQQujcxxzysF3F6d8MZgWQh4ftUCRbWCBWibyRMCwR8",
}


def return_signed_credential(payload):
    return_value = deepcopy(payload)
    return_value["proof"] = FAKE_PROOF_PAYLOAD
    return return_value


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_verifiable_credentials(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker, user
):
    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=return_signed_credential,
    )
    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.should_provision_verifiable_credential = True
    mock_certificate_page.verifiable_credential_description = None
    mocker.patch("courses.api.get_certificate_page", return_value=mock_certificate_page)
    passed_grade_with_enrollment.course_run.course.page.what_you_learn = (
        "Some learning content"
    )
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert created
    assert not deleted
    assert certificate.verifiable_credential
    assert (
        certificate.verifiable_credential.credential_data["proof"] == FAKE_PROOF_PAYLOAD
    )


@patch("courses.signals.upsert_custom_properties")
def test_program_certificate_verifiable_credentials(
    mock_upsert_custom_properties,
    user,
    program_with_requirements,  # noqa: F811
    mocker,
):
    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=return_signed_credential,
    )

    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.should_provision_verifiable_credential = True
    mock_certificate_page.product_name = "Test Program Certificate"
    mock_certificate_page.verifiable_credential_description = None
    mocker.patch("courses.api.get_certificate_page", return_value=mock_certificate_page)
    courses = CourseFactory.create_batch(3)
    course_runs = CourseRunFactory.create_batch(3, course=factory.Iterator(courses))
    CourseRunCertificateFactory.create_batch(
        2, user=user, course_run=factory.Iterator(course_runs)
    )
    program = program_with_requirements.program
    ProgramEnrollmentFactory.create(user=user, program=program)
    program.add_requirement(courses[0])
    program.add_requirement(courses[1])
    program.add_requirement(courses[2])

    certificate, created = generate_program_certificate(
        user=user, program=program, force_create=True
    )
    assert created is True
    assert isinstance(certificate, ProgramCertificate)
    assert len(ProgramCertificate.objects.all()) == 1
    assert certificate.verifiable_credential
    assert (
        certificate.verifiable_credential.credential_data["proof"] == FAKE_PROOF_PAYLOAD
    )


def test_create_verifiable_credential_replaces_existing(
    mocker, make_certificate, mock_certificate_page
):
    """With replace_existing the stored credential is swapped for the newly signed one"""
    certificate = make_certificate()
    mock_certificate_page()
    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=return_signed_credential,
    )

    credential = create_verifiable_credential(
        certificate, raise_on_error=True, replace_existing=True
    )

    certificate.refresh_from_db()
    assert credential.credential_data["proof"] == FAKE_PROOF_PAYLOAD
    assert certificate.verifiable_credential.credential_data["proof"] == (
        FAKE_PROOF_PAYLOAD
    )
    assert "old" not in certificate.verifiable_credential.credential_data
    assert VerifiableCredential.objects.count() == 1


def test_create_verifiable_credential_keeps_existing_when_page_not_eligible(
    mocker, make_certificate, mock_certificate_page
):
    """An ineligible certificate page never touches the existing credential"""
    certificate = make_certificate()
    mock_certificate_page(eligible=False)
    mock_request = mocker.patch("courses.api.request_verifiable_credential")

    assert (
        create_verifiable_credential(
            certificate, raise_on_error=True, replace_existing=True
        )
        is None
    )

    mock_request.assert_not_called()
    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True


def test_create_verifiable_credential_keeps_existing_when_signing_fails(
    mocker, make_certificate, mock_certificate_page
):
    """If the signer fails, the existing credential is left in place"""
    certificate = make_certificate()
    mock_certificate_page()
    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=RuntimeError("signer down"),
    )

    with pytest.raises(RuntimeError):
        create_verifiable_credential(
            certificate, raise_on_error=True, replace_existing=True
        )

    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True


def test_create_verifiable_credential_rolls_back_delete_when_save_fails(
    mocker, make_certificate, mock_certificate_page
):
    """The old credential is only deleted in the transaction that saves the new one"""
    certificate = make_certificate()
    mock_certificate_page()
    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=return_signed_credential,
    )
    with (
        patch.object(
            VerifiableCredential.objects, "create", side_effect=DatabaseError("boom")
        ),
        pytest.raises(DatabaseError),
    ):
        create_verifiable_credential(
            certificate, raise_on_error=True, replace_existing=True
        )

    assert (
        VerifiableCredential.objects.get(pk=certificate.uuid).credential_data["old"]
        is True
    )

    # The same certificate instance can be retried after the rollback
    credential = create_verifiable_credential(
        certificate, raise_on_error=True, replace_existing=True
    )
    assert credential.credential_data["proof"] == FAKE_PROOF_PAYLOAD


@pytest.mark.parametrize("replace_existing", [True, False])
def test_create_verifiable_credential_swallows_signing_error_by_default(
    mocker, make_certificate, mock_certificate_page, replace_existing
):
    """Without raise_on_error a signer failure is logged and None is returned, leaving the existing credential"""
    certificate = make_certificate()
    mock_certificate_page()
    mocker.patch(
        "courses.api.request_verifiable_credential",
        side_effect=RuntimeError("signer down"),
    )
    mock_log = mocker.patch("courses.api.log")

    assert (
        create_verifiable_credential(certificate, replace_existing=replace_existing)
        is None
    )

    mock_log.exception.assert_called_once()
    certificate.refresh_from_db()
    assert certificate.verifiable_credential.credential_data["old"] is True


@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_verifiable_credentials_feature_flag_disabled(
    mock_upsert_custom_properties, passed_grade_with_enrollment, mocker, user
):
    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )
    mocker.patch(
        "courses.api.should_provision_verifiable_credential", return_value=False
    )
    certificate, created, deleted = process_course_run_grade_certificate(
        passed_grade_with_enrollment
    )
    assert certificate
    assert created
    assert not deleted
    assert certificate.verifiable_credential is None


@override_settings(MIT_LEARN_BASE_URL="https://learn.mit.edu")
@patch("courses.api.CourseRunEnrollment.all_objects.get")
@patch("courses.api.get_thumbnail_url")
@patch("courses.signals.upsert_custom_properties")
def test_course_run_certificate_verifiable_credentials_signing_payload(
    mock_upsert_custom_properties,
    mock_get_thumbnail_url,
    mock_enrollment_get,
    settings,
    mocker,
):
    """Test that get_verifiable_credentials_payload generates the expected payload structure"""

    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )

    # Mock enrollment created_on date
    mock_enrollment = Mock()
    mock_enrollment.created_on = datetime(
        2024, 1, 15, 10, 30, 0, tzinfo=ZoneInfo("UTC")
    )
    mock_enrollment_get.return_value = mock_enrollment

    # Mock thumbnail URL
    mock_get_thumbnail_url.return_value = "https://example.com/thumbnail.jpg"

    # Set environment for hostname mapping
    settings.ENVIRONMENT = "production"
    settings.VERIFIABLE_CREDENTIAL_DID = (
        "z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS"
    )

    # Create certificate with controlled values
    course_run_cert = CourseRunCertificateFactory.create(
        uuid=UUID("12345678-1234-5678-1234-567812345678"),
        issue_date=datetime(2024, 6, 1, 12, 0, 0, tzinfo=ZoneInfo("UTC")),
    )

    # Set controlled values on related objects
    course_run_cert.user.name = "John Doe"
    course_run_cert.user.save()

    course_run_cert.course_run.title = "Introduction to Python"
    course_run_cert.course_run.save()

    course_run_cert.course_run.course.readable_id = "course-v1:MITx+6.00.1x"
    course_run_cert.course_run.course.save()

    course_run_cert.course_run.course.page.what_you_learn = (
        "Learn Python programming fundamentals"
    )
    course_run_cert.course_run.course.page.save()

    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.verifiable_credential_description = None
    payload = get_verifiable_credentials_payload(course_run_cert, mock_certificate_page)

    # Assert the expected payload structure
    expected_payload = {
        "@context": [
            "https://www.w3.org/ns/credentials/v2",
            "https://purl.imsglobal.org/spec/ob/v3p0/context-3.0.3.json",
            "https://w3id.org/security/suites/ed25519-2020/v1",
        ],
        "id": "urn:uuid:12345678-1234-5678-1234-567812345678",
        "type": ["VerifiableCredential", "OpenBadgeCredential"],
        "issuer": {
            "id": "did:key:z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS",
            "type": ["Profile"],
            "name": "MIT Learn",
            "image": {
                "id": "https://learn.mit.edu/images/mit-red.png",
                "type": "Image",
                "caption": "MIT Learn logo",
            },
        },
        "validFrom": "2024-06-01T12:00:00Z",
        "credentialSubject": {
            "type": ["AchievementSubject"],
            "activityStartDate": "2024-01-15T10:30:00Z",
            "activityEndDate": "2024-06-01T12:00:00Z",
            "identifier": [
                {
                    "type": "IdentityObject",
                    "identityHash": "John Doe",
                    "identityType": "name",
                    "hashed": False,
                    "salt": "not-used",
                }
            ],
            "achievement": {
                "id": "https://learn.mit.edu/courses/course-v1:MITx+6.00.1x",
                "achievementType": "Course",
                "type": ["Achievement"],
                "criteria": {
                    "narrative": mock_certificate_page.verifiable_credential_criteria
                },
                "description": "The learner has successfully completed all modules and earned a Course Certificate in Introduction to Python.",
                "name": "Introduction to Python",
                "image": {
                    "id": "https://example.com/thumbnail.jpg",
                    "type": "Image",
                    "caption": "MIT Learn Certificate logo",
                },
            },
        },
    }

    assert payload == expected_payload


@override_settings(MIT_LEARN_BASE_URL="https://learn.mit.edu")
@patch("courses.api.ProgramEnrollment.all_objects.get")
@patch("courses.api.get_thumbnail_url")
def test_program_certificate_verifiable_credentials_signing_payload(
    mock_get_thumbnail_url, mock_enrollment_get, settings, mocker
):
    """Test that get_verifiable_credentials_payload generates the expected payload structure for programs"""
    mocker.patch(
        "hubspot_sync.task_helpers.sync_hubspot_user",
    )
    mocker.patch(
        "hubspot_sync.api.upsert_custom_properties",
    )

    # Mock enrollment created_on date
    mock_enrollment = Mock()
    mock_enrollment.created_on = datetime(
        2024, 2, 20, 14, 45, 0, tzinfo=ZoneInfo("UTC")
    )
    mock_enrollment_get.return_value = mock_enrollment

    # Mock thumbnail URL
    mock_get_thumbnail_url.return_value = "https://example.com/program-thumbnail.jpg"

    # Set environment for hostname mapping
    settings.ENVIRONMENT = "production"
    settings.VERIFIABLE_CREDENTIAL_DID = (
        "z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS"
    )

    # Create program certificate with controlled values
    program_cert = ProgramCertificateFactory.create(
        uuid=UUID("87654321-4321-8765-4321-876543218765"),
        issue_date=datetime(2024, 7, 15, 16, 30, 0, tzinfo=ZoneInfo("UTC")),
    )

    # Set controlled values on related objects
    program_cert.user.name = "Jane Smith"
    program_cert.user.save()

    program_cert.program.title = "Data Science MicroMasters"
    program_cert.program.readable_id = "program-v1:MITx+DataScienceMM"
    program_cert.program.save()

    # Create courses and add them to the program
    course1 = CourseFactory.create()
    course2 = CourseFactory.create()
    course3 = CourseFactory.create()

    program_cert.program.add_requirement(course1)
    program_cert.program.add_requirement(course2)
    program_cert.program.add_requirement(course3)

    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.verifiable_credential_description = None
    # The verifiable credential name should come from the CMS "Certificate Title"
    # (product_name), not the program title.
    mock_certificate_page.product_name = "Universal AI"
    payload = get_verifiable_credentials_payload(program_cert, mock_certificate_page)

    # Assert the expected payload structure
    expected_payload = {
        "@context": [
            "https://www.w3.org/ns/credentials/v2",
            "https://purl.imsglobal.org/spec/ob/v3p0/context-3.0.3.json",
            "https://w3id.org/security/suites/ed25519-2020/v1",
        ],
        "id": "urn:uuid:87654321-4321-8765-4321-876543218765",
        "type": ["VerifiableCredential", "OpenBadgeCredential"],
        "issuer": {
            "id": "did:key:z6MkjoriXdbyWD25YXTed114F8hdJrLXQ567xxPHAUKxpKkS",
            "type": ["Profile"],
            "name": "MIT Learn",
            "image": {
                "id": "https://learn.mit.edu/images/mit-red.png",
                "type": "Image",
                "caption": "MIT Learn logo",
            },
        },
        "validFrom": "2024-07-15T16:30:00Z",
        "credentialSubject": {
            "type": ["AchievementSubject"],
            "activityStartDate": "2024-02-20T14:45:00Z",
            "activityEndDate": "2024-07-15T16:30:00Z",
            "identifier": [
                {
                    "type": "IdentityObject",
                    "identityHash": "Jane Smith",
                    "identityType": "name",
                    "hashed": False,
                    "salt": "not-used",
                }
            ],
            "achievement": {
                "id": "https://learn.mit.edu/programs/program-v1:MITx+DataScienceMM",
                "achievementType": "Program",
                "type": ["Achievement"],
                "criteria": {
                    "narrative": mock_certificate_page.verifiable_credential_criteria
                },
                "description": "The learner has successfully completed all modules and earned a Program Certificate in Universal AI.",
                "name": "Universal AI",
                "image": {
                    "id": "https://example.com/program-thumbnail.jpg",
                    "type": "Image",
                    "caption": "MIT Learn Certificate logo",
                },
            },
        },
    }

    assert payload == expected_payload


@pytest.mark.parametrize("product_name", ["", "   "])
@patch("courses.api.ProgramEnrollment.all_objects.get")
@patch("courses.api.get_thumbnail_url")
def test_program_verifiable_credential_name_falls_back_to_program_title(
    mock_get_thumbnail_url, mock_enrollment_get, product_name, settings, mocker
):
    """The VC name falls back to the program title when product_name is blank."""
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("hubspot_sync.api.upsert_custom_properties")

    mock_enrollment = Mock()
    mock_enrollment.created_on = datetime(
        2024, 2, 20, 14, 45, 0, tzinfo=ZoneInfo("UTC")
    )
    mock_enrollment_get.return_value = mock_enrollment
    mock_get_thumbnail_url.return_value = ""

    settings.ENVIRONMENT = "production"

    program_cert = ProgramCertificateFactory.create()
    program_cert.program.title = "Data Science MicroMasters"
    program_cert.program.save()

    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.verifiable_credential_description = None
    mock_certificate_page.product_name = product_name

    payload = get_verifiable_credentials_payload(program_cert, mock_certificate_page)

    achievement = payload["credentialSubject"]["achievement"]
    assert achievement["name"] == "Data Science MicroMasters"
    assert "Data Science MicroMasters" in achievement["description"]


@pytest.mark.parametrize("is_program", [True, False])
@pytest.mark.parametrize(
    ("flag_enabled", "description", "expect_custom_description"),
    [
        (True, "A custom credential description.", True),
        (True, "", False),
        (False, "", False),
        (False, "A custom credential description.", False),
    ],
)
def test_verifiable_credentials_payload_description(  # noqa: PLR0913
    mocker, settings, is_program, flag_enabled, description, expect_custom_description
):
    """
    The achievement description should come from the certificate page's
    verifiable_credential_description when the feature flag is enabled and the
    field is populated, and fall back to the generated description otherwise.
    """
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("hubspot_sync.api.upsert_custom_properties")
    mock_enrollment = Mock()
    mock_enrollment.created_on = datetime(
        2024, 1, 15, 10, 30, 0, tzinfo=ZoneInfo("UTC")
    )
    mocker.patch(
        "courses.api.CourseRunEnrollment.all_objects.get",
        return_value=mock_enrollment,
    )
    mocker.patch(
        "courses.api.ProgramEnrollment.all_objects.get",
        return_value=mock_enrollment,
    )
    mocker.patch("courses.api.get_thumbnail_url", return_value="")
    settings.ENVIRONMENT = "production"

    if is_program:
        certificate = ProgramCertificateFactory.create()
        certificate_name = certificate.program.title
        achievement_type = "Program"
    else:
        certificate = CourseRunCertificateFactory.create()
        certificate_name = certificate.course_run.title
        achievement_type = "Course"

    mock_certificate_page = Mock()
    mock_certificate_page.verifiable_credential_criteria = "mock_credential_data"
    mock_certificate_page.verifiable_credential_description = description
    mock_certificate_page.product_name = ""

    mock_is_enabled = mocker.patch("courses.api.is_enabled", return_value=flag_enabled)

    payload = get_verifiable_credentials_payload(certificate, mock_certificate_page)

    mock_is_enabled.assert_any_call(features.ENABLE_CREDENTIAL_METADATA_AUTHORING)
    expected_description = (
        description
        if expect_custom_description
        else f"The learner has successfully completed all modules and earned a {achievement_type} Certificate in {certificate_name}."
    )
    assert (
        payload["credentialSubject"]["achievement"]["description"]
        == expected_description
    )


@pytest.mark.parametrize(
    "keep_failed_enrollments,flag_enabled,expected_behavior",  # noqa: PT006
    [
        (
            None,
            True,
            True,
        ),  # Feature flag enabled, parameter None -> keep failed enrollments
        (
            None,
            False,
            False,
        ),  # Feature flag disabled, parameter None -> don't keep failed enrollments
        (True, False, True),  # Explicit True overrides feature flag being False
        (False, True, False),  # Explicit False overrides feature flag being True
    ],
)
def test_create_run_enrollments_feature_flag(
    mocker,
    user,
    keep_failed_enrollments,
    flag_enabled,
    expected_behavior,
):
    """
    Test that create_run_enrollments respects the IGNORE_EDX_FAILURES feature flag
    when keep_failed_enrollments parameter is None.
    """

    num_runs = 2
    runs = CourseRunFactory.create_batch(num_runs)

    # Mock the feature flag
    mocker.patch.dict(
        settings.FEATURES,
        {"IGNORE_EDX_FAILURES": flag_enabled},
    )

    # Mock the edX enrollment to fail
    exception_cls = EdxApiEnrollErrorException
    inner_exception = MockHttpError()
    mocker.patch(
        "courses.api.enroll_in_edx_course_runs",
        side_effect=exception_cls(user, runs[0], inner_exception),
    )
    mocker.patch("courses.api.log.exception")
    mocker.patch("courses.api.mail_api.send_course_run_enrollment_email")

    successful_enrollments, edx_request_success = create_run_enrollments(
        user,
        runs,
        keep_failed_enrollments=keep_failed_enrollments,
    )

    # Verify behavior based on expected_behavior flag
    expected_enrollments = num_runs if expected_behavior else 0
    assert len(successful_enrollments) == expected_enrollments
    assert edx_request_success is False


@pytest.mark.parametrize(
    "keep_failed_enrollments,flag_enabled,expected_behavior",  # noqa: PT006
    [
        (
            None,
            True,
            True,
        ),  # Feature flag enabled, parameter None -> keep failed enrollments
        (
            None,
            False,
            False,
        ),  # Feature flag disabled, parameter None -> don't keep failed enrollments
        (True, False, True),  # Explicit True overrides feature flag being False
        (False, True, False),  # Explicit False overrides feature flag being True
    ],
)
def test_deactivate_run_enrollment_feature_flag(
    mocker,
    keep_failed_enrollments,
    flag_enabled,
    expected_behavior,
):
    """
    Test that deactivate_run_enrollment respects the IGNORE_EDX_FAILURES feature flag
    when keep_failed_enrollments parameter is None.
    """

    # Create test enrollment
    enrollment = CourseRunEnrollmentFactory()

    # Mock the feature flag
    mocker.patch.dict(
        settings.FEATURES,
        {"IGNORE_EDX_FAILURES": flag_enabled},
    )

    # Mock the unenroll to fail
    mocker.patch(
        "courses.api.unenroll_edx_course_run",
        side_effect=Exception("edX API failure"),
    )
    mocker.patch("courses.api.log.exception")

    result = deactivate_run_enrollment(
        enrollment,
        change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
        keep_failed_enrollments=keep_failed_enrollments,
    )

    # Verify behavior based on expected_behavior flag
    # When flag is enabled (expected_behavior=True), enrollment should be deactivated despite failure
    # When flag is disabled (expected_behavior=False), function returns None
    if expected_behavior:
        assert result is not None
        assert not result.active
        assert result.change_status == ENROLL_CHANGE_STATUS_UNENROLLED
    else:
        assert result is None


@pytest.mark.parametrize(
    "no_initial_modes",
    [
        True,
        False,
    ],
)
def test_pull_course_modes(mocker, no_initial_modes):
    """Test that we can pull the course modes from edX and store them."""

    run = CourseRunFactory.create()

    if no_initial_modes:
        EnrollmentMode.objects.all().delete()

    return_modes = [
        CourseMode(
            {
                "course_id": run.courseware_id,
                "mode_slug": "audit",
                "mode_display_name": "Audit",
            }
        ),
        CourseMode(
            {
                "course_id": run.courseware_id,
                "mode_slug": "verified",
                "mode_display_name": "Verified",
            }
        ),
        CourseMode(
            {
                "course_id": run.courseware_id,
                "mode_slug": "bonus",
                "mode_display_name": "Bonus Mode!",
            }
        ),
    ]

    mocked_get_modes = mocker.patch(
        "edx_api.course_detail.CourseModes.get_course_modes", return_value=return_modes
    )

    returned_modes, created_count = pull_course_modes(run)

    assert created_count == 3 if no_initial_modes else 1
    mocked_get_modes.assert_called()

    expected_modes = [
        returned_mode
        for returned_mode in returned_modes
        if returned_mode.mode_slug in ["audit", "verified", "bonus"]
    ]
    assert len(expected_modes) == 3


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("scenario", "should_include"),
    [
        ("upgrade_mode", True),
        ("audit_mode", True),
        ("inactive", False),
        ("has_certificate", False),
        ("non_live_program", False),
        ("certificates_disabled", False),
        ("no_progress", False),
    ],
)
def test_get_eligible_program_certificate_candidates(scenario, should_include):
    """Test various filter scenarios for eligible program certificate candidates."""
    qs = get_eligible_program_certificate_candidates()
    program = ProgramFactory.create(
        live=scenario != "non_live_program",
        certificates_disabled=scenario == "certificates_disabled",
    )

    # The enrollment mode doesn't matter: it records a purchase, not eligibility
    enrollment = ProgramEnrollmentFactory.create(
        enrollment_mode=(
            PROGRAM_ENROLLMENT_UPGRADE_MODE
            if scenario == "upgrade_mode"
            else EDX_ENROLLMENT_AUDIT_MODE
        ),
        active=scenario != "inactive",
        program=program,
    )
    if scenario == "has_certificate":
        ProgramCertificateFactory.create(user=enrollment.user, program=program)
    if scenario != "no_progress":
        # Only learners with some earned credit can newly qualify
        CourseRunGradeFactory.create(user=enrollment.user, passed=True)

    ids = list(qs.values_list("id", flat=True))
    if should_include:
        assert enrollment.id in ids
    else:
        assert enrollment.id not in ids


@patch("courses.signals.upsert_custom_properties")
def test_generate_missing_program_certificates_creates_cert(
    mock_upsert, mocker, user, default_mode_records
):
    """
    The missing certificate is created and the created counter reflects that.
    """
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")

    program = ProgramFactory.create(live=True)
    program.requirements_root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    course = CourseFactory.create()
    program.add_requirement(course)
    course_run = CourseRunFactory.create(course=course)
    course_run.enrollment_modes.set(default_mode_records)
    course_run.save()
    CourseRunEnrollmentFactory.create(
        run=course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    CourseRunCertificateFactory.create(user=user, course_run=course_run)

    stats = generate_missing_program_certificates()

    assert stats["created"] >= 1
    assert ProgramCertificate.objects.filter(user=user, program=program).count() == 1


@patch("courses.signals.upsert_custom_properties")
def test_generate_missing_program_certificates_idempotent(
    mock_upsert, mocker, user, default_mode_records
):
    """
    Running the task twice must not create duplicate certificates.
    """
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")

    program = ProgramFactory.create(live=True)
    program.requirements_root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Required Courses",
    )
    course = CourseFactory.create()
    program.add_requirement(course)
    course_run = CourseRunFactory.create(course=course)
    course_run.enrollment_modes.set(default_mode_records)
    course_run.save()
    CourseRunEnrollmentFactory.create(
        run=course_run, user=user, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    ProgramEnrollment.objects.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    CourseRunCertificateFactory.create(user=user, course_run=course_run)

    first = generate_missing_program_certificates()
    second = generate_missing_program_certificates()

    assert first["created"] >= 1
    assert second["created"] == 0
    assert ProgramCertificate.objects.filter(user=user, program=program).count() == 1


@patch("courses.signals.upsert_custom_properties")
def test_generate_missing_program_certificates_failure_isolation(mock_upsert, mocker):
    """
    An exception raised for one enrollment must not prevent the others from
    being processed.
    """
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")

    for _ in range(2):
        enrollment = ProgramEnrollmentFactory.create(
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
            active=True,
            program=ProgramFactory.create(live=True),
        )
        # Candidates need some earned credit to be evaluated
        CourseRunGradeFactory.create(user=enrollment.user, passed=True)

    call_count = 0

    def _side_effect(user, program, force_create=False):  # noqa: FBT002
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            msg = "simulated transient error"
            raise RuntimeError(msg)
        return None, False

    mock_generate = mocker.patch(
        "courses.api.generate_program_certificate", side_effect=_side_effect
    )

    stats = generate_missing_program_certificates()

    assert stats["failed"] == 1
    assert stats["processed"] == 2
    assert mock_generate.call_count == 2


def test_partner_schools_for_program_unfiltered_when_flag_off(settings):
    """With the flag off every active school is returned, preserving old behavior."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = False
    scm = ProgramFactory.create()
    dedp = ProgramFactory.create()
    scm_school = PartnerSchoolFactory.create(name="SCM School")
    dedp_school = PartnerSchoolFactory.create(name="DEDP School")
    PartnerSchoolProgramFactory.create(partner_school=scm_school, program=scm)
    PartnerSchoolProgramFactory.create(partner_school=dedp_school, program=dedp)

    result = partner_schools_for_program(scm)

    assert sorted(school.name for school in result) == ["DEDP School", "SCM School"]


def test_partner_schools_for_program_filtered_when_flag_on(settings):
    """With the flag on only the program's own schools are returned."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    scm = ProgramFactory.create()
    dedp = ProgramFactory.create()
    scm_school = PartnerSchoolFactory.create(name="SCM School")
    dedp_school = PartnerSchoolFactory.create(name="DEDP School")
    PartnerSchoolProgramFactory.create(partner_school=scm_school, program=scm)
    PartnerSchoolProgramFactory.create(partner_school=dedp_school, program=dedp)

    result = partner_schools_for_program(scm)

    assert [school.name for school in result] == ["SCM School"]


def test_partner_schools_for_program_deduplicates_multi_recipient_school(settings):
    """A school with two recipient rows appears once when the flag is on."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    program = ProgramFactory.create()
    school = PartnerSchoolFactory.create(name="Reykjavik University")
    PartnerSchoolProgramFactory.create(
        partner_school=school, program=program, email="vd@example.com"
    )
    PartnerSchoolProgramFactory.create(
        partner_school=school, program=program, email="cs@example.com"
    )

    result = partner_schools_for_program(program)

    assert [school.name for school in result] == ["Reykjavik University"]


def test_partner_schools_for_program_excludes_unassigned_when_flag_on(settings):
    """An untagged school is invisible once filtering is live."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    program = ProgramFactory.create()
    PartnerSchoolFactory.create(name="Unassigned School")

    assert list(partner_schools_for_program(program)) == []


def _pass_courses(user, courses):
    """Give the user an active run enrollment and a certificate in each course."""
    for course in courses:
        run = CourseRunFactory.create(course=course)
        CourseRunEnrollmentFactory.create(user=user, run=run)
        CourseRunCertificateFactory.create(user=user, course_run=run)


@pytest.mark.parametrize("whole_track", [False, True])
def test_has_earned_program_cert_with_tracks(
    user,
    program_with_tracks,  # noqa: F811
    whole_track,
):
    """Core plus one whole track earns the certificate; one course from each track does not"""
    general, methods = program_with_tracks.track_courses
    _pass_courses(user, program_with_tracks.core_courses)
    _pass_courses(user, general if whole_track else general[:1] + methods[:1])

    assert _has_earned_program_cert(user, program_with_tracks.program) is whole_track


def _create_certificate_page(*, enabled, criteria):
    return CertificatePageFactory.create(
        parent=CoursePageFactory.create(certificate_page=None),
        should_provision_verifiable_credential=enabled,
        verifiable_credential_criteria=criteria,
    )


@pytest.mark.parametrize(
    ("enabled", "criteria", "expected_status"),
    [
        (True, "criteria", VERIFIABLE_CREDENTIAL_STATUS_ENABLED),
        (True, None, VERIFIABLE_CREDENTIAL_STATUS_NO_CRITERIA),
        (False, "criteria", VERIFIABLE_CREDENTIAL_STATUS_DISABLED),
        (False, None, VERIFIABLE_CREDENTIAL_STATUS_DISABLED_NO_CRITERIA),
    ],
)
def test_summarize_verifiable_credential_certificate_statuses(
    enabled, criteria, expected_status
):
    """Each combination of enabled flag and criteria should map to the expected status"""
    page = _create_certificate_page(enabled=enabled, criteria=criteria)

    assert summarize_verifiable_credential_certificate_statuses() == {
        expected_status: [f"{page.title} - {page.id}"]
    }


def test_summarize_verifiable_credential_certificate_statuses_return_objects():
    """return_objects=True should return the pages themselves instead of strings"""
    page = _create_certificate_page(enabled=True, criteria="criteria")

    assert summarize_verifiable_credential_certificate_statuses(
        return_objects=True
    ) == {VERIFIABLE_CREDENTIAL_STATUS_ENABLED: [page]}


def test_summarize_verifiable_credential_certificate_statuses_ids():
    """Only pages matching the given ids should be included"""
    page = _create_certificate_page(enabled=True, criteria="criteria")
    _create_certificate_page(enabled=True, criteria="criteria")

    assert summarize_verifiable_credential_certificate_statuses(
        return_objects=True, ids=[page.id]
    ) == {VERIFIABLE_CREDENTIAL_STATUS_ENABLED: [page]}

    # Should filter out pages that aren't in the ID list given
    assert (
        summarize_verifiable_credential_certificate_statuses(
            return_objects=True, ids=[]
        )
        == {}
    )


@pytest.mark.parametrize("upgrade_deadline", [None, now_in_utc() + timedelta(days=60)])
def test_rerun_course_run_upgrade_deadline(mocker, upgrade_deadline):
    """
    A rerun gets the upgrade deadline it's given, never the base run's: that
    deadline belongs to an earlier session.
    """
    mocked_clone = mocker.patch("courses.api.process_course_run_clone")
    base_run = CourseRunFactory.create(upgrade_deadline=now_in_utc())

    new_run = rerun_course_run(base_run, "9T2099", upgrade_deadline=upgrade_deadline)

    new_run.refresh_from_db()
    assert new_run.upgrade_deadline == upgrade_deadline
    mocked_clone.assert_called_once_with(new_run, base_run.courseware_id)


class TestUndoProgramCourseRunVerification:
    """Tests for undo_program_course_run_verification"""

    @pytest.fixture
    def mock_edx(self, mocker):
        """Mock the edX enrollment call made by the downgrade."""
        return mocker.patch("courses.api.enroll_in_edx_course_runs")

    @pytest.fixture
    def enrollment(self, user):
        """An active verified course run enrollment."""
        return CourseRunEnrollmentFactory.create(
            user=user,
            run=CourseRunFactory.create(),
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        )

    @staticmethod
    def _run_order(enrollment, *, total_price_paid=0, redemption_type=None):
        """
        Create a fulfilled order with a line for the enrollment's run and its
        PaidCourseRun, redeeming a discount of redemption_type if given.
        """
        product = enrollment.run.products.first()
        if product is None:
            with reversion.create_revision():
                product = ProductFactory.create(purchasable_object=enrollment.run)
        order = OrderFactory.create(
            purchaser=enrollment.user,
            state=OrderStatus.FULFILLED,
            total_price_paid=total_price_paid,
        )
        LineFactory.create(
            order=order,
            product_version=reversion.models.Version.objects.get_for_object(
                product
            ).last(),
            purchased_object=enrollment.run,
        )
        if redemption_type is not None:
            DiscountRedemptionFactory.create(
                redeemed_by=enrollment.user,
                redeemed_discount=DiscountFactory.create(
                    redemption_type=redemption_type
                ),
                redeemed_order=order,
            )
        PaidCourseRun.objects.create(
            user=enrollment.user, course_run=enrollment.run, order=order
        )
        return order

    def test_cancels_entitlement_order_and_downgrades(self, mock_edx, enrollment):
        """The program entitlement order is canceled and the enrollment downgraded"""
        order = self._run_order(enrollment, redemption_type=REDEMPTION_TYPE_INTERNAL)

        orders, edx_success = undo_program_course_run_verification(enrollment)

        assert orders == [order]
        assert edx_success is True
        order.refresh_from_db()
        enrollment.refresh_from_db()
        assert order.state == OrderStatus.CANCELED
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert enrollment.active is True
        assert not PaidCourseRun.objects.filter(order=order).exists()
        mock_edx.assert_called_once()
        assert mock_edx.call_args.kwargs["mode"] == EDX_ENROLLMENT_AUDIT_MODE

    def test_unenrolled_enrollment_is_downgraded_locally_only(
        self, mocker, mock_edx, enrollment
    ):
        """
        After the learner unenrolled, the order is still canceled and the mode
        set to audit, but the enrollment stays inactive and edX isn't called.
        """
        order = self._run_order(enrollment, redemption_type=REDEMPTION_TYPE_INTERNAL)
        mocker.patch("courses.api.unenroll_edx_course_run")
        mocker.patch("courses.api.mail_api.send_course_run_unenrollment_email")
        deactivate_run_enrollment(
            enrollment, change_status=ENROLL_CHANGE_STATUS_UNENROLLED
        )

        orders, edx_success = undo_program_course_run_verification(enrollment)

        assert orders == [order]
        assert edx_success is True
        order.refresh_from_db()
        enrollment.refresh_from_db()
        assert order.state == OrderStatus.CANCELED
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
        assert enrollment.active is False
        assert enrollment.change_status == ENROLL_CHANGE_STATUS_UNENROLLED
        mock_edx.assert_not_called()

    def test_refuses_non_verified_enrollment(self, mock_edx, enrollment):
        """Only a verified enrollment can be undone"""
        order = self._run_order(enrollment, redemption_type=REDEMPTION_TYPE_INTERNAL)
        enrollment.enrollment_mode = EDX_ENROLLMENT_AUDIT_MODE
        enrollment.save()

        with pytest.raises(ValueError, match="is not verified"):
            undo_program_course_run_verification(enrollment)

        order.refresh_from_db()
        assert order.state == OrderStatus.FULFILLED
        mock_edx.assert_not_called()

    def test_refuses_without_entitlement_order(self, mock_edx, enrollment):
        """An enrollment with no program entitlement order is refused"""
        self._run_order(enrollment, total_price_paid=0, redemption_type="one-time")

        with pytest.raises(ValueError, match="no program entitlement order"):
            undo_program_course_run_verification(enrollment)

        mock_edx.assert_not_called()

    def test_refuses_when_also_backed_by_a_real_purchase(self, mock_edx, enrollment):
        """An enrollment also backed by a paid order is left verified"""
        entitlement_order = self._run_order(
            enrollment, redemption_type=REDEMPTION_TYPE_INTERNAL
        )
        paid_order = self._run_order(enrollment, total_price_paid=Decimal("100.00"))

        with pytest.raises(ValueError, match=paid_order.reference_number):
            undo_program_course_run_verification(enrollment)

        entitlement_order.refresh_from_db()
        enrollment.refresh_from_db()
        assert entitlement_order.state == OrderStatus.FULFILLED
        assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
        mock_edx.assert_not_called()

    def test_refuses_b2b_enrollment(self, mock_edx, enrollment):
        """A B2B-provisioned enrollment is refused"""
        self._run_order(enrollment, redemption_type=REDEMPTION_TYPE_INTERNAL)
        enrollment.b2b_contract = ContractPageFactory.create()
        enrollment.save()

        with pytest.raises(ValueError, match="B2B-provisioned"):
            undo_program_course_run_verification(enrollment)

        mock_edx.assert_not_called()


@pytest.fixture
def core_and_electives_program():
    """A program needing courses 0 and 1, and at least 1 of courses 2 and 3."""
    program = ProgramFactory.create()
    courses = CourseFactory.create_batch(4)
    root = program.requirements_root
    core = root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Core",
    )
    electives = root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.MIN_NUMBER_OF,
        operator_value=1,
        title="Electives",
        elective_flag=True,
    )
    for course in courses[:2]:
        core.add_child(node_type=ProgramRequirementNodeType.COURSE, course=course)
    for course in courses[2:]:
        electives.add_child(node_type=ProgramRequirementNodeType.COURSE, course=course)
    return program, courses


def _details_by_course(result):
    return {
        leaf.label.split(" ")[0]: leaf.detail
        for group in result.children
        for leaf in group.children
    }


def test_explain_program_requirements_gives_each_unmet_course_a_reason(
    user, core_and_electives_program
):
    """Each unmet course says why it doesn't count, and the result matches eligibility"""
    program, courses = core_and_electives_program
    # Course 0: passed with a certificate.
    passed_run = CourseRunFactory.create(course=courses[0])
    CourseRunEnrollmentFactory.create(user=user, run=passed_run)
    CourseRunCertificateFactory.create(user=user, course_run=passed_run)
    # Course 1: has a certificate, but the enrollment was deferred.
    deferred_run = CourseRunFactory.create(course=courses[1])
    CourseRunEnrollmentFactory.create(
        user=user, run=deferred_run, change_status=ENROLL_CHANGE_STATUS_DEFERRED
    )
    CourseRunCertificateFactory.create(user=user, course_run=deferred_run)
    # Course 2: passing grade in a run that offers verified, with no certificate.
    graded_run = CourseRunFactory.create(course=courses[2])
    CourseRunEnrollmentFactory.create(user=user, run=graded_run)
    CourseRunGradeFactory.create(user=user, course_run=graded_run, passed=True)
    # Course 3: not enrolled.

    result = explain_program_requirements(user, program)

    assert result.satisfied is False
    assert result.satisfied is _has_earned_program_cert(user, program)
    assert [group.satisfied for group in result.children] == [False, False]
    details = _details_by_course(result)
    assert details[courses[0].readable_id] == ""
    assert details[courses[1].readable_id] == (
        f'enrollment in {deferred_run.courseware_id} is marked "deferred" '
        "(active), so it doesn't count"
    )
    assert details[courses[2].readable_id] == (
        f"passed {graded_run.courseware_id}, but it offers the verified track, "
        "so a course certificate is needed"
    )
    assert details[courses[3].readable_id] == "not enrolled in any run"


def test_explain_program_requirements_other_course_reasons(
    user, core_and_electives_program
):
    """Revoked certificates, inactive enrollments and missing grades are each reported"""
    program, courses = core_and_electives_program
    revoked_run = CourseRunFactory.create(course=courses[0])
    CourseRunEnrollmentFactory.create(user=user, run=revoked_run)
    CourseRunCertificateFactory.create(
        user=user, course_run=revoked_run, is_revoked=True
    )
    inactive_run = CourseRunFactory.create(course=courses[1])
    CourseRunEnrollmentFactory.create(user=user, run=inactive_run, active=False)
    ungraded_run = CourseRunFactory.create(course=courses[2])
    CourseRunEnrollmentFactory.create(user=user, run=ungraded_run)
    # An audit-only run counts on a passing grade alone.
    audit_mode = EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
    audit_run = CourseRunFactory.create(
        course=courses[3], enrollment_modes=[audit_mode]
    )
    CourseRunEnrollmentFactory.create(user=user, run=audit_run)
    CourseRunGradeFactory.create(user=user, course_run=audit_run, passed=True)

    result = explain_program_requirements(user, program)

    assert result.satisfied is False
    assert _has_earned_program_cert(user, program) is False
    assert [group.satisfied for group in result.children] == [False, True]
    details = _details_by_course(result)
    assert details[courses[0].readable_id] == (
        f"certificate in {revoked_run.courseware_id} is revoked"
    )
    assert details[courses[1].readable_id] == (
        f"enrollment in {inactive_run.courseware_id} is inactive"
    )
    assert details[courses[2].readable_id] == (
        f"enrolled in {ungraded_run.courseware_id} with no course certificate "
        "or passing grade"
    )
    assert details[courses[3].readable_id] == ""


def test_explain_program_requirements_required_programs(user):
    """A paid required program needs its certificate; an unpaid one shows its own tree"""
    # ProgramFactory's default verified mode requires payment.
    paid_program = ProgramFactory.create()
    unpaid_program = ProgramFactory.create(
        enrollment_modes=[
            EnrollmentModeFactory.create(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
        ]
    )
    unpaid_course = CourseFactory.create()
    unpaid_program.add_requirement(unpaid_course)
    program = ProgramFactory.create()
    program.add_program_requirement(paid_program)
    program.add_program_requirement(unpaid_program)

    result = explain_program_requirements(user, program)

    assert result.satisfied is False
    assert _has_earned_program_cert(user, program) is False
    paid_result, unpaid_result = result.children[0].children
    assert paid_result.satisfied is False
    assert paid_result.detail == "no program certificate"
    assert unpaid_result.satisfied is False
    assert [leaf.label for leaf in unpaid_result.unmet_leaves()] == [
        f"{unpaid_course.readable_id} {unpaid_course.title}"
    ]

    ProgramCertificateFactory.create(user=user, program=paid_program)
    paid_result = explain_program_requirements(user, program).children[0].children[0]
    assert paid_result.satisfied is True


def test_explain_program_requirements_without_requirements(user):
    """A program with no requirements root has nothing to explain"""
    program = ProgramFactory.create()
    program.all_requirements.all().delete()

    assert explain_program_requirements(user, program) is None


def test_generate_program_certificate_with_result_skip_reasons(
    user, core_and_electives_program, mocker
):
    """Each reason for not returning a certificate is reported"""
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    program, _ = core_and_electives_program

    result = generate_program_certificate_with_result(user, program)
    assert result == (
        None,
        False,
        ProgramCertificateSkipReason.NO_ACTIVE_ENROLLMENT,
    )

    ProgramEnrollmentFactory.create(
        user=user, program=program, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    result = generate_program_certificate_with_result(user, program)
    assert result == (None, False, ProgramCertificateSkipReason.REQUIREMENTS_NOT_MET)

    program.certificates_disabled = True
    program.save()
    result = generate_program_certificate_with_result(user, program, force_create=True)
    assert result == (
        None,
        False,
        ProgramCertificateSkipReason.CERTIFICATES_DISABLED,
    )
    assert generate_program_certificate(user, program, force_create=True) == (
        None,
        False,
    )


def test_revoke_program_certificates_if_requirements_unmet_empty():
    """No programs means nothing is revoked."""
    assert (
        revoke_program_certificates_if_requirements_unmet(UserFactory.create(), [])
        == []
    )


def test_revoke_program_certificates_if_requirements_unmet_revokes_unmet():
    """A certificate whose requirements are unmet is revoked and returned."""
    program_cert = ProgramCertificateFactory.create()
    program, user = program_cert.program, program_cert.user
    program.add_requirement(CourseRunFactory.create().course)

    revoked = revoke_program_certificates_if_requirements_unmet(user, [program])

    program_cert.refresh_from_db()
    assert program_cert.is_revoked is True
    assert [cert.id for cert in revoked] == [program_cert.id]


def test_revoke_program_certificates_if_requirements_unmet_keeps_earned():
    """A certificate whose requirements are still met is left alone."""
    program_cert = ProgramCertificateFactory.create()
    program, user = program_cert.program, program_cert.user
    run = CourseRunFactory.create()
    CourseRunEnrollmentFactory.create(user=user, run=run)
    CourseRunCertificateFactory.create(user=user, course_run=run)
    program.add_requirement(run.course)

    assert revoke_program_certificates_if_requirements_unmet(user, [program]) == []

    program_cert.refresh_from_db()
    assert program_cert.is_revoked is False


def test_revoke_program_certificates_if_requirements_unmet_cascades_to_parents():
    """Programs requiring a re-checked program are revoked too, even transitively."""
    child_cert = ProgramCertificateFactory.create()
    child, user = child_cert.program, child_cert.user
    parent_cert = ProgramCertificateFactory.create(user=user)
    parent_cert.program.add_program_requirement(child)
    grandparent_cert = ProgramCertificateFactory.create(user=user)
    grandparent_cert.program.add_program_requirement(parent_cert.program)
    child.add_requirement(CourseRunFactory.create().course)

    revoked = revoke_program_certificates_if_requirements_unmet(user, [child])

    assert {cert.id for cert in revoked} == {
        child_cert.id,
        parent_cert.id,
        grandparent_cert.id,
    }


def _completed_program(user, **program_kwargs):
    """Return a program whose only required course the user holds a certificate in."""
    program = ProgramFactory.create(**program_kwargs)
    run = CourseRunFactory.create()
    CourseRunEnrollmentFactory.create(user=user, run=run)
    CourseRunCertificateFactory.create(user=user, course_run=run)
    program.add_requirement(run.course)
    return program


@pytest.mark.parametrize(
    ("program_kwargs", "enrollment_kwargs", "complete", "expected"),
    [
        ({}, None, True, ProgramCompletionEnrollmentStatus.ELIGIBLE),
        ({}, None, False, ProgramCompletionEnrollmentStatus.NOT_COMPLETE),
        ({}, {}, True, ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS),
        (
            {},
            {"active": False, "change_status": ENROLL_CHANGE_STATUS_UNENROLLED},
            True,
            ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS,
        ),
        (
            {"live": False},
            None,
            True,
            ProgramCompletionEnrollmentStatus.PROGRAM_NOT_LIVE,
        ),
        (
            {"b2b_only": True},
            None,
            True,
            ProgramCompletionEnrollmentStatus.PROGRAM_B2B_ONLY,
        ),
        (
            {"certificates_disabled": True},
            None,
            True,
            ProgramCompletionEnrollmentStatus.CERTIFICATES_DISABLED,
        ),
    ],
)
def test_get_program_completion_enrollment_status(
    user, program_kwargs, enrollment_kwargs, complete, expected
):
    """The status names the first reason the learner shouldn't be enrolled."""
    program = _completed_program(user, **program_kwargs)
    if not complete:
        program.add_requirement(CourseFactory.create())
    if enrollment_kwargs is not None:
        ProgramEnrollmentFactory.create(user=user, program=program, **enrollment_kwargs)

    assert get_program_completion_enrollment_status(user, program) == expected


def test_enroll_in_completed_program_is_idempotent(user, mocker):
    """The first call creates one audit enrollment; later calls change nothing."""
    compliance_mock = mocker.patch(
        "courses.api._verify_exports_compliance_for_enrollment"
    )
    program = _completed_program(user)

    assert (
        enroll_in_completed_program(user, program)
        == ProgramCompletionEnrollmentStatus.ELIGIBLE
    )
    assert (
        enroll_in_completed_program(user, program)
        == ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
    )

    enrollment = ProgramEnrollment.all_objects.get(user=user, program=program)
    assert enrollment.active is True
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert ProgramEnrollmentAudit.objects.filter(enrollment=enrollment).count() == 1
    compliance_mock.assert_not_called()


def test_enroll_in_completed_program_locks_the_learner(user):
    """
    The learner's row is locked before the enrollment is created, with a lock
    that doesn't block other transactions' foreign-key checks.
    """
    program = _completed_program(user)

    with CaptureQueriesContext(connection) as queries:
        enroll_in_completed_program(user, program)

    statements = [query["sql"] for query in queries]
    (lock,) = [sql for sql in statements if "FOR NO KEY UPDATE" in sql]
    assert f'FROM "{user._meta.db_table}"' in lock  # noqa: SLF001
    (insert,) = [
        sql
        for sql in statements
        if sql.startswith(f'INSERT INTO "{ProgramEnrollment._meta.db_table}"')  # noqa: SLF001
    ]
    assert statements.index(lock) < statements.index(insert)


def test_enroll_in_completed_program_keeps_concurrently_created_enrollment(
    user, mocker
):
    """
    An enrollment committed by another transaction after the eligibility check
    (e.g. a program purchase) is left as it is.
    """
    program = _completed_program(user)
    ProgramEnrollmentFactory.create(
        user=user, program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    mocker.patch(
        "courses.api.get_program_completion_enrollment_status",
        return_value=ProgramCompletionEnrollmentStatus.ELIGIBLE,
    )

    assert (
        enroll_in_completed_program(user, program)
        == ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
    )
    enrollment = ProgramEnrollment.all_objects.get(user=user, program=program)
    assert enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE


def test_enroll_in_completed_program_rechecks_under_the_lock(user, mocker):
    """
    A learner who stops qualifying while the call waits for the lock (e.g. a
    course certificate is revoked) isn't enrolled.
    """
    program = _completed_program(user)
    mocker.patch(
        "courses.api._lock_user_for_program_certificates",
        side_effect=lambda user_: CourseRunCertificate.objects.filter(
            user=user_
        ).update(is_revoked=True),
    )

    assert (
        enroll_in_completed_program(user, program)
        == ProgramCompletionEnrollmentStatus.NOT_COMPLETE
    )
    assert not ProgramEnrollment.all_objects.filter(user=user).exists()


def test_generate_program_certificates_on_completion_isolates_failures(
    user, mocker, settings
):
    """A program that raises is logged and skipped; the others are still processed."""
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = True
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("courses.api.create_verifiable_credential")
    failing_program = _completed_program(user)
    program = _completed_program(user)
    real_enroll = enroll_in_completed_program

    def _enroll(user_, program_):
        if program_ == failing_program:
            raise RuntimeError
        return real_enroll(user_, program_)

    mocker.patch("courses.api.enroll_in_completed_program", side_effect=_enroll)
    log_mock = mocker.patch("courses.api.log")

    results = generate_program_certificates_on_completion(
        user, [failing_program, program]
    )

    assert [certificate.program for certificate, _ in results] == [program]
    assert not ProgramEnrollment.all_objects.filter(
        user=user, program=failing_program
    ).exists()
    log_mock.exception.assert_called_once()


def test_generate_program_certificates_on_completion_keeps_enrollment_without_certificate(
    user, mocker, settings
):
    """
    An enrollment whose certificate fails to save is kept: the nightly
    certificate job only finds enrolled learners, so it can issue it later.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = True
    program = _completed_program(user)
    mocker.patch(
        "courses.api.ProgramCertificate.all_objects.get_or_create",
        side_effect=IntegrityError,
    )
    mocker.patch("courses.api.log")

    assert generate_program_certificates_on_completion(user, [program]) == [
        (None, False)
    ]
    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    assert get_eligible_program_certificate_candidates().filter(user=user).exists()


def test_completion_enrollment_is_kept_when_the_certificate_fails(
    user, mocker, settings
):
    """
    The nightly certificate job only looks at enrolled learners, so the
    enrollment stays when issuing the certificate raises, and the job issues it.
    """
    settings.FEATURES[features.PROGRAM_COMPLETION_ENROLLMENT] = True
    mocker.patch("hubspot_sync.task_helpers.sync_hubspot_user")
    mocker.patch("courses.api.create_verifiable_credential")
    program = _completed_program(user)
    failure = mocker.patch(
        "courses.api.generate_program_certificate", side_effect=DatabaseError
    )

    assert generate_program_certificates_on_completion(user, [program]) == []

    failure.assert_called_once_with(user, program)
    assert ProgramEnrollment.objects.filter(user=user, program=program).exists()
    mocker.stop(failure)

    generate_missing_program_certificates()

    assert ProgramCertificate.objects.filter(user=user, program=program).exists()
