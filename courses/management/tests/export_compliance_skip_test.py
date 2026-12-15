"""
Operator-run management commands skip the export compliance check.

Each test runs a command for a learner CyberSource would decline and checks
that the command still enrolls them, without running the check.
"""

from io import StringIO

import pytest
import reversion
from django.core.management import call_command

from compliance.api import ExportComplianceResult
from compliance.models import ExportComplianceDecision
from courses.api import _export_compliance_check_skipped
from courses.factories import CourseRunEnrollmentFactory, CourseRunFactory
from courses.models import CourseRunEnrollment, PaidCourseRun
from ecommerce.constants import DISCOUNT_TYPE_PERCENT_OFF
from ecommerce.factories import ProductFactory, UnlimitedUseDiscountFactory
from main import features
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def declining_check(settings, mocker):
    """Turn the export compliance check on, with CyberSource declining everyone."""
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    mocker.patch("courses.api.enroll_in_edx_course_runs")
    mocker.patch("courses.tasks.subscribe_edx_course_emails.delay")
    mocker.patch("openedx.api.create_user")
    return mocker.patch(
        "courses.api.verify_user_with_exports",
        return_value=ExportComplianceResult(
            decision=ExportComplianceDecision.DECLINED,
            reason_code="DECLINE",
            request_id="req-123",
            raw={},
        ),
    )


def test_create_enrollment_skips_compliance_check(declining_check, user):
    """create_enrollment enrolls a learner the check would decline."""
    run = CourseRunFactory.create()

    call_command(
        "create_enrollment",
        f"--user={user.email}",
        f"--run={run.courseware_id}",
        stdout=StringIO(),
    )

    declining_check.assert_not_called()
    assert CourseRunEnrollment.objects.filter(user=user, run=run).exists()


@pytest.mark.parametrize("flag", [[], ["--skip-compliance-check"]])
def test_enroll_learners_skips_compliance_check(declining_check, user, flag):
    """
    enroll_learners enrolls a learner the check would decline, and still
    accepts the old --skip-compliance-check flag.
    """
    run = CourseRunFactory.create()

    call_command(
        "enroll_learners",
        f"--users={user.email}",
        f"--run={run.courseware_id}",
        "--commit",
        *flag,
        stdout=StringIO(),
    )

    declining_check.assert_not_called()
    enrollment = CourseRunEnrollment.objects.get(user=user, run=run)
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE


def test_upgrade_eligible_users_skips_compliance_check(declining_check, user, tmp_path):
    """upgrade_eligible_users upgrades a learner the check would decline."""
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    input_file = tmp_path / "learners.csv"
    input_file.write_text(f"{user.email},{enrollment.run.courseware_id}\n")

    call_command("upgrade_eligible_users", str(input_file), stdout=StringIO())

    declining_check.assert_not_called()
    enrollment.refresh_from_db()
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE


def test_create_verified_enrollment_skips_compliance_check(declining_check, user):
    """
    create_verified_enrollment enrolls a learner the check would decline,
    including the enrollment that fulfilling its $0 order makes.
    """
    run = CourseRunFactory.create()
    with reversion.create_revision():
        ProductFactory.create(purchasable_object=run)
    discount = UnlimitedUseDiscountFactory.create(
        amount=100, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )

    call_command(
        "create_verified_enrollment",
        f"--user={user.email}",
        f"--run={run.courseware_id}",
        f"--code={discount.discount_code}",
        "--force",
        stdout=StringIO(),
    )

    declining_check.assert_not_called()
    enrollment = CourseRunEnrollment.objects.get(user=user, run=run)
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    assert PaidCourseRun.fulfilled_paid_course_run_exists(user, run)


def test_migrate_edx_data_skips_compliance_check(mocker):
    """migrate_edx_data skips the check for everything it does."""
    mocker.patch(
        "courses.management.commands.migrate_edx_data.Command._connect_to_warehouse"
    )
    skipped_during_migration = []
    mocker.patch(
        "courses.management.commands.migrate_edx_data.Command._migrate_entitlements",
        side_effect=lambda *_: skipped_during_migration.append(
            _export_compliance_check_skipped.get()
        ),
    )

    call_command("migrate_edx_data", "--type=entitlements", stdout=StringIO())

    assert skipped_during_migration == [True]
    assert _export_compliance_check_skipped.get() is False
