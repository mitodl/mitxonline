"""
Operator-run management commands skip the export compliance check.

Each test runs a command for a learner CyberSource would decline and checks
that the command still enrolls them, without running the check. The commands
that grant access (create_enrollment, create_verified_enrollment,
upgrade_eligible_users, enroll_learners) still refuse a learner with an
unresolved DECLINED.
"""

from datetime import timedelta
from io import StringIO

import pytest
import reversion
from django.core.management import call_command
from django.core.management.base import CommandError
from mitol.common.utils.datetime import now_in_utc

from compliance.api import ExportComplianceResult
from compliance.factories import ExportComplianceLogFactory
from compliance.models import ExportComplianceDecision
from courses.api import _export_compliance_check_skipped
from courses.factories import CourseRunEnrollmentFactory, CourseRunFactory
from courses.models import CourseRunEnrollment, PaidCourseRun
from ecommerce.constants import DISCOUNT_TYPE_PERCENT_OFF
from ecommerce.factories import ProductFactory, UnlimitedUseDiscountFactory
from main import features
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory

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


def _decline(user, *, hours_ago=1):
    """Record a DECLINED check for `user`, `hours_ago` hours in the past."""
    decline = ExportComplianceLogFactory.create(
        user=user, decision=ExportComplianceDecision.DECLINED
    )
    decline.created_on = now_in_utc() - timedelta(hours=hours_ago)
    decline.save()
    return decline


def _verified_enrollment_args(user):
    """create_verified_enrollment arguments for a new run with a 100% off code."""
    run = CourseRunFactory.create()
    with reversion.create_revision():
        ProductFactory.create(purchasable_object=run)
    discount = UnlimitedUseDiscountFactory.create(
        amount=100, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    return run, [
        f"--user={user.email}",
        f"--run={run.courseware_id}",
        f"--code={discount.discount_code}",
        "--force",
    ]


@pytest.mark.parametrize("command", ["create_enrollment", "create_verified_enrollment"])
def test_access_command_blocks_unresolved_decline(declining_check, user, command):
    """
    create_enrollment and create_verified_enrollment refuse a learner with an
    unresolved DECLINED, without calling CyberSource.
    """
    _decline(user)
    if command == "create_enrollment":
        run = CourseRunFactory.create()
        args = [f"--user={user.email}", f"--run={run.courseware_id}"]
    else:
        run, args = _verified_enrollment_args(user)

    with pytest.raises(CommandError, match="unresolved export compliance decline"):
        call_command(command, *args, stdout=StringIO())

    declining_check.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()
    assert not PaidCourseRun.objects.filter(user=user, course_run=run).exists()


def test_upgrade_eligible_users_skips_learner_with_unresolved_decline(
    declining_check, tmp_path
):
    """
    upgrade_eligible_users leaves a learner with an unresolved DECLINED in
    audit and carries on with the rest of the file.
    """
    declined, other = UserFactory.create_batch(2)
    _decline(declined)
    run = CourseRunFactory.create()
    enrollments = [
        CourseRunEnrollmentFactory.create(
            user=learner, run=run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
        )
        for learner in (declined, other)
    ]
    input_file = tmp_path / "learners.csv"
    input_file.write_text(
        f"{declined.email},{run.courseware_id}\n{other.email},{run.courseware_id}\n"
    )
    stdout = StringIO()

    call_command("upgrade_eligible_users", str(input_file), stdout=stdout)

    declining_check.assert_not_called()
    for enrollment in enrollments:
        enrollment.refresh_from_db()
    assert [e.enrollment_mode for e in enrollments] == [
        EDX_ENROLLMENT_AUDIT_MODE,
        EDX_ENROLLMENT_VERIFIED_MODE,
    ]
    assert "unresolved export compliance decline" in stdout.getvalue()
    assert "Upgraded 1 learners." in stdout.getvalue()


@pytest.mark.parametrize(
    "resolution",
    ["completed_after", "manual_approval", "invalid_request_only", "flag_off"],
)
def test_access_command_allows_resolved_decline(
    declining_check, settings, user, resolution
):
    """
    A decline followed by a COMPLETED check, covered by an unexpired manual
    approval, or with the check turned off doesn't block; neither does an
    INVALID_REQUEST, which is a profile data problem, not a screening result.
    """
    if resolution == "invalid_request_only":
        ExportComplianceLogFactory.create(
            user=user, decision=ExportComplianceDecision.INVALID_REQUEST
        )
    else:
        _decline(user)
    if resolution == "completed_after":
        ExportComplianceLogFactory.create(
            user=user, decision=ExportComplianceDecision.COMPLETED
        )
    elif resolution == "manual_approval":
        ExportComplianceLogFactory.create(
            user=user,
            decision=ExportComplianceDecision.MANUALLY_APPROVED,
            approved_by=UserFactory.create(),
            approved_on=now_in_utc(),
        )
    elif resolution == "flag_off":
        settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = False
    run = CourseRunFactory.create()

    call_command(
        "create_enrollment",
        f"--user={user.email}",
        f"--run={run.courseware_id}",
        stdout=StringIO(),
    )

    declining_check.assert_not_called()
    assert CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_enroll_learners_blocks_unresolved_decline(declining_check):
    """
    enroll_learners fails the row for a learner with an unresolved DECLINED,
    without calling CyberSource, and still enrolls the rest.
    """
    declined, other = UserFactory.create_batch(2)
    _decline(declined)
    run = CourseRunFactory.create()
    stdout, stderr = StringIO(), StringIO()

    call_command(
        "enroll_learners",
        f"--users={declined.email},{other.email}",
        f"--run={run.courseware_id}",
        "--commit",
        stdout=stdout,
        stderr=stderr,
    )

    declining_check.assert_not_called()
    assert not CourseRunEnrollment.objects.filter(user=declined, run=run).exists()
    assert CourseRunEnrollment.objects.filter(user=other, run=run).exists()
    assert "unresolved export compliance decline" in stderr.getvalue()
    assert "1 succeeded, 1 failed, 0 skipped" in stdout.getvalue()


def test_enroll_learners_dry_run_lists_blocked_learners(declining_check):
    """The dry run shows which learners an unresolved DECLINED would block."""
    declined, other = UserFactory.create_batch(2)
    _decline(declined)
    run = CourseRunFactory.create()
    stdout, stderr = StringIO(), StringIO()

    call_command(
        "enroll_learners",
        f"--users={declined.email},{other.email}",
        f"--run={run.courseware_id}",
        stdout=stdout,
        stderr=stderr,
    )

    declining_check.assert_not_called()
    assert f"BLOCKED: {declined.email}" in stderr.getvalue()
    assert f"Would enroll: {other.email}" in stdout.getvalue()
    assert "1 would be enrolled, 1 blocked, 0 skipped" in stdout.getvalue()
    assert not CourseRunEnrollment.objects.filter(run=run).exists()
