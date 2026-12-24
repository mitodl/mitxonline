"""API for the Courses app"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import re
import time
from collections import Counter, defaultdict, namedtuple
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from traceback import format_exc
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse
from uuid import uuid4

import requests
import reversion
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django_countries import countries
from edx_api.course_list.constants import BATCH_SIZE as COURSE_LIST_BATCH_SIZE
from mitol.common.utils import now_in_utc
from mitol.common.utils.collections import (
    first_or_none,
    has_equal_properties,
)
from mitol.olposthog.features import is_enabled
from opaque_keys.edx.keys import CourseKey
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError
from rest_framework.status import (
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_429_TOO_MANY_REQUESTS,
)

from cms.api import create_default_courseware_page
from compliance.api import (
    get_unresolved_export_compliance_decline,
    verify_user_with_exports,
)
from compliance.exceptions import (
    ExportComplianceCheckError,
    ExportComplianceDataError,
    ExportComplianceError,
)
from courses import mail_api
from courses.constants import (
    COURSE_KEY_PATTERN,
    ENROLL_CHANGE_STATUS_DEFERRED,
    ENROLL_CHANGE_STATUS_REFUNDED,
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
    PROGRAM_TEXT_ID_PREFIX,
)
from courses.exceptions import CountryBlockedError, EnrollmentError
from courses.models import (
    BlockedCountry,
    Course,
    CourseRun,
    CourseRunCertificate,
    CourseRunEnrollment,
    CourseRunGrade,
    Department,
    EnrollmentMode,
    PaidCourseRun,
    PaidProgram,
    PartnerSchool,
    Program,
    ProgramCertificate,
    ProgramEnrollment,
    ProgramRequirement,
    VerifiableCredential,
)
from courses.requirement_tree import (
    RequirementResult,
    explain_requirement_tree,
    is_requirement_tree_satisfied,
    programs_requiring,
)
from courses.serializers.base import get_thumbnail_url
from courses.tasks import subscribe_edx_course_emails
from courses.utils import (
    exception_logging_generator,
    get_enrollable_courseruns_qs,
    is_grade_valid,
    is_letter_grade_valid,
)
from ecommerce.constants import REDEMPTION_TYPE_INTERNAL
from ecommerce.models import (
    Discount,
    Order,
    OrderStatus,
    Product,
)
from main import features
from main.utils import get_learn_product_url
from openedx.api import (
    create_edx_course_mode,
    enroll_in_edx_course_runs,
    get_edx_api_course_detail_client,
    get_edx_api_course_list_client,
    get_edx_course_modes,
    get_edx_grades_with_users,
    process_course_run_clone,
    unenroll_edx_course_run,
)
from openedx.constants import (
    EDX_DEFAULT_ENROLLMENT_MODE,
    EDX_ENROLLMENT_AUDIT_MODE,
    EDX_ENROLLMENT_VERIFIED_MODE,
)
from openedx.exceptions import (
    EdxApiEnrollErrorException,
    NoEdxApiAuthError,
    OpenEdxUserMissingError,
    UnknownEdxApiEnrollException,
)

if TYPE_CHECKING:
    from django.db.models.query import QuerySet
    from edx_api.course_detail.models import CourseMode

    from cms.models import CertificatePage


log = logging.getLogger(__name__)

# Set by skip_export_compliance_check() for the enrollments made inside it.
_export_compliance_check_skipped = ContextVar(
    "export_compliance_check_skipped", default=False
)
_unresolved_decline_blocks_skipped_check = ContextVar(
    "unresolved_decline_blocks_skipped_check", default=False
)


@contextmanager
def skip_export_compliance_check(*, block_unresolved_decline=False):
    """
    Skip the export compliance check for every enrollment made inside the
    block, including the ones made deep inside order fulfillment.

    For operator-run management commands only; use it as a decorator on
    handle(). Like skip_compliance_check=True, it records no
    ExportComplianceLog, so the learner's next self-service enrollment is
    screened as usual.

    Args:
        block_unresolved_decline (bool): Still raise ExportComplianceError for
            a learner with an unresolved DECLINED result (see
            get_unresolved_export_compliance_decline), without calling
            CyberSource. For commands that grant access.
    """
    skipped_token = _export_compliance_check_skipped.set(True)
    block_token = _unresolved_decline_blocks_skipped_check.set(block_unresolved_decline)
    try:
        yield
    finally:
        _unresolved_decline_blocks_skipped_check.reset(block_token)
        _export_compliance_check_skipped.reset(skipped_token)


UserEnrollments = namedtuple(  # noqa: PYI024
    "UserEnrollments",
    [
        "programs",
        "past_programs",
        "program_runs",
        "non_program_runs",
        "past_non_program_runs",
    ],
)

# Enabled and has criteria populated
VERIFIABLE_CREDENTIAL_STATUS_ENABLED = "ENABLED"
# Disabled and has criteria populated
VERIFIABLE_CREDENTIAL_STATUS_DISABLED = "DISABLED"
# Enabled but has no criteria populated. This is an unusual state to be in and may indicate a misconfiguration
VERIFIABLE_CREDENTIAL_STATUS_NO_CRITERIA = "NO_CRITERIA"
# Disabled and has no criteria populated. This is the standard state of certificates which are not supposed to have VCs
VERIFIABLE_CREDENTIAL_STATUS_DISABLED_NO_CRITERIA = "DISABLED_NO_CRITERIA"


class InvalidCertificateError(Exception):
    def __init__(self):
        super().__init__("Invalid input for verifiable credential generation.")


def get_relevant_course_run_qset(
    course: Course,
) -> QuerySet:
    """
    Returns a QuerySet of relevant course runs
    """
    enrollable_run_qset = get_enrollable_courseruns_qs(valid_courses=[course])
    return enrollable_run_qset.order_by("enrollment_start")


def get_user_relevant_program_course_run_qset(
    program: Program,
) -> QuerySet:
    """
    Returns a QuerySet of relevant course runs
    """
    enrollable_run_qset = get_enrollable_courseruns_qs(
        valid_courses=program.courses_qset.all()
    )
    return enrollable_run_qset.order_by("enrollment_start")


def create_local_enrollment(
    user, run, *, mode=EDX_DEFAULT_ENROLLMENT_MODE, reactivate=True
):
    """
    Creates a local-only CourseRunEnrollment record without calling the edX API.
    Reactivates the enrollment if it already exists but is inactive, and ensures
    edx_enrolled is set to True.

    This is intended for cases where the user is already enrolled in edX (e.g.
    via a webhook notification) and we only need to mirror that state locally.

    Args:
        user (User): The user to enroll
        run (CourseRun): The course run to enroll in
        mode (str): The enrollment mode (default: audit)
        reactivate (bool): Whether an existing inactive enrollment should be
            brought back. Pass False when the caller is reacting to something
            that is not an enrollment event -- a course access role grant, say
            -- so that an enrollment somebody deliberately deactivated is left
            alone instead of being resurrected.

    Returns:
        (CourseRunEnrollment, bool): The enrollment object and whether it was newly created
    """
    enrollment, created = CourseRunEnrollment.all_objects.get_or_create(
        user=user,
        run=run,
        defaults={
            "change_status": None,
            "edx_enrolled": True,
            "enrollment_mode": mode,
        },
    )
    if created:
        enrollment.save_and_log(None)
    if not created and not enrollment.active and reactivate:
        enrollment.reactivate_and_save()
    if not enrollment.edx_enrolled:
        enrollment.edx_enrolled = True
        enrollment.save_and_log(None)

    return enrollment, created


def create_run_enrollments(  # noqa: C901, PLR0913
    user,
    runs,
    *,
    change_status=None,
    keep_failed_enrollments=None,
    mode=EDX_DEFAULT_ENROLLMENT_MODE,
    skip_compliance_check=False,
    skip_country_block_check=False,
    skip_enrollment_emails=False,
):
    """
    Creates local records of a user's enrollment in course runs, and attempts to enroll them
    in edX via API.
    Updates the enrollment mode and change_status if the user is already enrolled in the course run
    and now is changing the enrollment mode, (e.g. pays or re-enrolls again or getting deferred)
    Possible cases are:
    1. Downgrade: Verified to Audit via a deferral
    2. Upgrade: Audit to Verified via a payment
    3. Reactivation: Audit to Audit or Verified to Verified via a re-enrollment

    Args:
        user (User): The user to enroll
        runs (iterable of CourseRun): The course runs to enroll in
        change_status (str): The status of the enrollment
        keep_failed_enrollments: (boolean): If True, keeps the local enrollment record
            in the database even if the enrollment fails in edX.
            If None, defaults to the value of the IGNORE_EDX_FAILURES feature flag.
        mode (str): The course mode
        skip_compliance_check (bool): If True, bypass the export compliance
            check. Operator-run management commands, support-initiated flows
            such as the Google Sheets deferrals (defer_enrollment) and refunds
            (refund downgrades), and other downgrades only. Skipping records
            no ExportComplianceLog, so nothing is cached for the user and run:
            the learner's next self-service enrollment is screened as usual.
        skip_country_block_check (bool): If True, bypass the country block check.
            Refund downgrade callers and support-initiated deferrals only —
            never bypass for new enrollments.
        skip_enrollment_emails (bool): If True, don't send the learner the
            enrollment confirmation email. For operator-run management commands
            and downgrades only.

    Returns:
        (list of CourseRunEnrollment, bool): A list of enrollment objects that were successfully
            created in mitxonline, paired with a boolean indicating whether or not the edX enrollment API call was successful
            for all of the given course runs
    """
    if not skip_country_block_check:
        for run in runs:
            if run.course.is_country_blocked(user):
                log.warning(
                    "Country block prevents enrollment for user=%s run=%s",
                    user.id,
                    run.courseware_id,
                )
                raise CountryBlockedError(user, run.course)
    # Unlike the country check above, the compliance check only screens runs[0].

    successful_enrollments = []
    edx_request_success = True

    if len(runs) == 0:
        return (successful_enrollments, edx_request_success)

    # Pre-existing: only runs[0] is screened, so runs[1:] go unscreened for
    # upgrade_audit_run_enrollments_for_program_purchase, the multi-run caller
    # that doesn't skip the check.
    if skip_compliance_check:
        log.warning(
            "Skipping export compliance check for user=%s run=%s",
            user.id,
            runs[0].courseware_id,
        )
    else:
        _verify_exports_compliance_for_enrollment(user, runs[0])

    if keep_failed_enrollments is None:
        keep_failed_enrollments = settings.FEATURES.get(
            features.IGNORE_EDX_FAILURES, False
        )

    def send_enrollment_emails():
        subscribe_edx_course_emails.delay(enrollment.id)

    if not runs[0].is_fake_course_run:
        # Make the API call to enroll the user in edX only if the run is not a fake course run
        try:
            enroll_in_edx_course_runs(
                user,
                runs,
                mode=mode,
            )
        except (
            UnknownEdxApiEnrollException,
            NoEdxApiAuthError,
            OpenEdxUserMissingError,
            RequestsConnectionError,
            EdxApiEnrollErrorException,
            HTTPError,
        ):
            log.exception(
                "edX enrollment failure for user: %s, runs: %s",
                user,
                [run.courseware_id for run in runs],
            )
            edx_request_success = False
            if not keep_failed_enrollments:
                return successful_enrollments, edx_request_success

    is_enrollment_downgraded = False
    for run in runs:
        try:
            enrollment, created = CourseRunEnrollment.all_objects.get_or_create(
                user=user,
                run=run,
                defaults=dict(  # noqa: C408
                    change_status=change_status,
                    edx_enrolled=edx_request_success,
                    enrollment_mode=mode,
                ),
            )

            if created:
                enrollment.save_and_log(None)

            if not created:
                enrollment_mode_changed = mode != enrollment.enrollment_mode
                enrollment.edx_enrolled = edx_request_success
                # This resets the change_status if the enrollment was reactivated or Upgraded/Downgraded
                enrollment.change_status = change_status
                enrollment.save_and_log(None)
                # Case (Upgrade): When user was enrolled in free mode and now enrolls in paid mode (e.g. Verified)
                # Case (Downgrade): When user was enrolled in paid mode and downgrades to a free mode in case
                # of deferral(e.g. Audit)
                # So, User has an active enrollment and the only changing thing is going to be enrollment mode
                if enrollment.active and enrollment_mode_changed:
                    if (
                        mode == EDX_ENROLLMENT_AUDIT_MODE
                        and enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
                    ):
                        # Downgrade the enrollment
                        is_enrollment_downgraded = True
                    enrollment.update_mode_and_save(mode=mode)

                elif not enrollment.active:
                    if enrollment_mode_changed:
                        enrollment.enrollment_mode = mode
                    enrollment.reactivate_and_save()
                    if not skip_enrollment_emails:
                        transaction.on_commit(send_enrollment_emails)
        except:  # pylint: disable=bare-except  # noqa: PERF203, E722
            mail_api.send_enrollment_failure_message(user, run, details=format_exc())
            log.exception(
                "Failed to create/update enrollment record (user: %s, run: %s)",
                user,
                run.courseware_id,
            )
        else:
            successful_enrollments.append(enrollment)
            if (
                enrollment.edx_enrolled
                and not is_enrollment_downgraded
                and not skip_enrollment_emails
            ):
                # Do not send enrollment email if the user was downgraded.
                mail_api.send_course_run_enrollment_email(enrollment)
    return successful_enrollments, edx_request_success


def create_program_enrollments(
    user,
    programs,
    *,
    enrollment_mode=EDX_DEFAULT_ENROLLMENT_MODE,
    skip_export_compliance_check=False,
    keep_legacy_verified_mode=False,
):
    """
    Creates local records of a user's enrollment in programs

    Args:
        user (User): The user to enroll
        programs (iterable of Program): The course runs to enroll in

    Kwargs:
        enrollment_mode (str): The mode the enrollment should be in
        keep_legacy_verified_mode (bool): Don't rewrite an existing enrollment
            still holding the legacy "verified" mode (it is still reactivated)
        skip_export_compliance_check (bool): Skip the export compliance check
            (e.g. when downgrading an existing enrollment, not creating access)

    Returns:
        list of ProgramEnrollment: A list of enrollment objects that were successfully created
    """
    successful_enrollments = []
    for program in programs:
        if not skip_export_compliance_check:
            _verify_exports_compliance_for_enrollment(user, program)

        try:
            enrollment, created = ProgramEnrollment.all_objects.get_or_create(
                user=user,
                program=program,
                defaults={
                    "enrollment_mode": enrollment_mode,
                },
            )
            if created:
                enrollment.save_and_log(None)

            if not created and enrollment.change_status is not None:
                enrollment.reactivate_and_save()

            if (
                not created
                and enrollment.enrollment_mode != enrollment_mode
                and not (
                    keep_legacy_verified_mode
                    and enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
                )
            ):
                enrollment.update_mode_and_save(enrollment_mode)
        except:  # pylint: disable=bare-except  # noqa: E722
            mail_api.send_enrollment_failure_message(
                user, program, details=format_exc()
            )
            log.exception(
                "Failed to create/update enrollment record (user: %s, program: %s)",
                user,
                program.readable_id,
            )
        else:
            successful_enrollments.append(enrollment)
    return successful_enrollments


def reconcile_verified_program_enrollments(
    user, courserun_id, root_program, verified_program_enrollments, programs
):
    """
    Create audit/upgraded program enrollments as needed to reconcile the
    learner's upgraded enrollment state before enrolling them in the course run.

    Raises:
        EnrollmentError: if reconciliation failed
        ExportComplianceCheckError: if the export compliance check failed
    """
    if len(verified_program_enrollments) == 0:
        # No upgraded enrollments, so it doesn't matter - the user will get an
        # audit one. (But make the audit enrollment to not confuse the course run
        # process later.) Rows still holding the legacy "verified" mode keep it
        # rather than being rewritten to audit, which would erase the paid marker.
        create_program_enrollments(
            user,
            programs,
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            keep_legacy_verified_mode=True,
        )
    elif (
        len(verified_program_enrollments) == 1
        and verified_program_enrollments[0].program == root_program
    ):
        # The upgraded enrollment that's here is for the root program, so we can
        # create an upgraded enrollment for the other program.
        create_program_enrollments(
            user, programs, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
        )
    elif (
        len(verified_program_enrollments) == 1
        and verified_program_enrollments[0].program != root_program
    ):
        # The upgraded enrollment that's here is _not_ for the root program, so
        # we should stop.
        log.error(
            "reconcile_verified_program_enrollments: user %s enrolling in %s has no upgraded enrollment in %s",
            user,
            courserun_id,
            root_program,
        )
        raise EnrollmentError


def upgrade_audit_run_enrollments_for_program_purchase(user, program):
    """
    When a user purchases a program, upgrade any eligible audit-track course run
    enrollments in the program's courses to verified track.

    A run is eligible if: it is live, supports verified enrollment mode, the
    upgrade deadline has not passed (or there is no deadline), and the user
    has an active audit-track enrollment in it.

    Verified-track enrollments are left unchanged. If the user has a mix of
    verified and audit enrollments, only the audit-track ones are upgraded.

    Each upgrade is backed by a zero-value order that redeems the program's
    internal discount, the same as if the learner had enrolled in the run
    after buying the program (see
    ecommerce.api.create_verified_program_course_run_order). If that order
    can't be made - most commonly because the run has no active product - the
    enrollment is upgraded without one.

    Args:
        user (User): The user who purchased the program
        program (Program): The program that was purchased

    Returns:
        list of CourseRunEnrollment: Enrollments that were successfully upgraded
    """
    now = now_in_utc()

    eligible_runs = list(
        CourseRun.objects.filter(
            course__in_programs__program=program,
            live=True,
            enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
            enrollments__user=user,
            enrollments__enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            enrollments__active=True,
        )
        .filter(Q(upgrade_deadline__isnull=True) | Q(upgrade_deadline__gt=now))
        .distinct()
    )

    # The learner has already paid, so a blocked course must not fail the whole
    # upgrade (or the order fulfillment); leave those runs on the audit track.
    unblocked_runs = []
    for run in eligible_runs:
        if run.course.is_country_blocked(user):
            log.warning(
                "Not upgrading user=%s run=%s after program purchase: country blocked",
                user.id,
                run.courseware_id,
            )
        else:
            unblocked_runs.append(run)
    eligible_runs = unblocked_runs

    if not eligible_runs:
        return []

    from ecommerce.api import create_verified_program_course_run_order  # noqa: PLC0415
    from ecommerce.exceptions import (  # noqa: PLC0415
        VerifiedProgramCourseNotInProgramError,
        VerifiedProgramInvalidOrderError,
        VerifiedProgramNoEnrollmentError,
        VerifiedProgramNoProductError,
    )

    upgraded_enrollments = []
    runs_without_orders = []

    for run in eligible_runs:
        try:
            upgraded_enrollments.append(
                create_verified_program_course_run_order(user, run, program)
            )
        except (  # noqa: PERF203
            VerifiedProgramCourseNotInProgramError,
            VerifiedProgramInvalidOrderError,
            VerifiedProgramNoEnrollmentError,
            VerifiedProgramNoProductError,
        ):
            log.exception(
                "Couldn't create a program order for user %s, run %s, program %s; "
                "upgrading the enrollment without one",
                user.id,
                run.courseware_id,
                program.readable_id,
            )
            runs_without_orders.append(run)

    if runs_without_orders:
        orderless_enrollments, _ = create_run_enrollments(
            user,
            runs_without_orders,
            mode=EDX_ENROLLMENT_VERIFIED_MODE,
            keep_failed_enrollments=True,
        )
        upgraded_enrollments.extend(orderless_enrollments)

    return upgraded_enrollments


def get_blocking_export_compliance_decline(user):
    """
    Return the user's unresolved DECLINED ExportComplianceLog, if the export
    compliance check is on for them, or None.

    This is what still blocks an enrollment made inside
    skip_export_compliance_check(block_unresolved_decline=True). It reads
    stored logs only and never calls CyberSource, so a command's dry run can
    use it to preview who would be blocked.
    """
    if not is_enabled(
        features.EXPORT_COMPLIANCE_CHECK_ENABLED,
        default=False,
        opt_unique_id=user.global_id,
    ):
        return None
    return get_unresolved_export_compliance_decline(user)


def _verify_exports_compliance_for_enrollment(user, courseware_object) -> None:
    """Verify users with CyberSource before creating enrollments."""
    if _export_compliance_check_skipped.get():
        decline = (
            get_blocking_export_compliance_decline(user)
            if _unresolved_decline_blocks_skipped_check.get()
            else None
        )
        if decline is not None:
            log.warning(
                "Blocking enrollment for user=%s courseware_object=%s: "
                "unresolved export compliance decline (log id=%s)",
                user.id,
                courseware_object,
                decline.id,
            )
            raise ExportComplianceError(
                user,
                decline.decision,
                decline.reason_code,
                msg=(
                    f"User {user.id} has an unresolved export compliance decline "
                    f"(ExportComplianceLog id={decline.id}); resolve it with a "
                    "manual approval before enrolling them"
                ),
            )
        log.warning(
            "Skipping export compliance check for user=%s courseware_object=%s",
            user.id,
            courseware_object,
        )
        return

    if not is_enabled(
        features.EXPORT_COMPLIANCE_CHECK_ENABLED,
        default=False,
        opt_unique_id=user.global_id,
    ):
        return

    result = verify_user_with_exports(user, courseware_object)
    if result.accepted:
        return

    log.warning(
        "Export compliance check did not accept enrollment for user=%s: "
        "decision=%r, reason_code=%r",
        user.id,
        result.decision,
        result.reason_code,
    )
    raise ExportComplianceError(user, result.decision, result.reason_code)


@dataclass(frozen=True)
class EnrollmentEligibility:
    """Whether a user may enroll in a courseware object, and why not if they can't."""

    enrollable: bool
    reason_code: str | None = None
    missing_fields: list[str] = dataclasses.field(default_factory=list)


def check_enrollment_eligibility(user, courseware_object) -> EnrollmentEligibility:
    """
    Report whether `user` may enroll in `courseware_object` without enrolling them.

    Only covers export compliance - this says nothing about whether the run is
    open for enrollment, live, or already enrolled in.

    Runs the same check the enrollment path runs, so it reuses a cached
    compliance result when there is one and falls through to a live CyberSource
    call (logging an ExportComplianceLog record) when there isn't.

    Args:
        user (User): The user to check
        courseware_object (CourseRun or Program): What they want to enroll in

    Returns:
        EnrollmentEligibility: `enrollable` plus a support-facing `reason_code`
            when the user is blocked.
    """
    try:
        _verify_exports_compliance_for_enrollment(user, courseware_object)
    except (ExportComplianceError, ExportComplianceDataError) as exc:
        # CS_700 for a rejection; CS_701 for profile data the learner can fix,
        # along with the profile fields to fix.
        return EnrollmentEligibility(
            enrollable=False,
            reason_code=exc.error_code,
            missing_fields=getattr(exc, "profile_fields", []),
        )
    except ExportComplianceCheckError:
        # A compliance failure mode this endpoint has no code for yet. Fail
        # closed rather than 500, but do not invent a code for it.
        log.exception(
            "Unrecognized export compliance failure for user=%s courseware_object=%s",
            user.id,
            courseware_object,
        )
        return EnrollmentEligibility(enrollable=False)

    return EnrollmentEligibility(enrollable=True)


def downgrade_learner(enrollment):
    """
    Downgrades given enrollment from verified to audit.
    """

    # Forcing the enrollment here - if the downgrade comes after the end date
    # for the course for whatever reason, we still want to revert the mode.
    # Downgrading only reduces access, so neither the country block nor the
    # export compliance screening applies, and no enrollment email is sent.
    return create_run_enrollments(
        user=enrollment.user,
        runs=[enrollment.run],
        keep_failed_enrollments=True,
        mode=EDX_ENROLLMENT_AUDIT_MODE,
        skip_compliance_check=True,
        skip_country_block_check=True,
        skip_enrollment_emails=True,
    )


def undo_program_course_run_verification(enrollment):
    """
    Undo a course run enrollment's verification that came from a program
    entitlement.

    A learner with a verified program enrollment gets verified in the
    program's course runs through a zero-value order that redeems the
    program's internal discount (see
    ecommerce.api.create_verified_program_course_run_order). This cancels
    those orders for the enrollment's run, deletes their PaidCourseRun rows,
    and downgrades the enrollment to audit, locally and in edX.

    An inactive enrollment (e.g. the learner unenrolled, which already removed
    the edX enrollment and the PaidCourseRun but left the order fulfilled) has
    its orders canceled and its mode set to audit locally only - it stays
    inactive and edX isn't called, so the learner isn't re-enrolled.

    Args:
        enrollment (CourseRunEnrollment): the verified enrollment to undo

    Returns:
        tuple[list of Order, bool]: the canceled orders, and whether the edX
        downgrade succeeded (the local downgrade stands either way; always
        True for an inactive enrollment, since edX isn't called)

    Raises:
        ValueError: if the enrollment isn't verified, is
            B2B-provisioned, isn't backed by a program entitlement order, or is
            also backed by some other fulfilled order (e.g. a real purchase of
            the run)
    """
    user, run = enrollment.user, enrollment.run
    if enrollment.enrollment_mode != EDX_ENROLLMENT_VERIFIED_MODE:
        msg = f"{user.email}'s enrollment in {run.courseware_id} is not verified"
        raise ValueError(msg)
    if enrollment.b2b_contract_id or run.b2b_contracts.exists():
        msg = f"{run.courseware_id} is B2B-provisioned; its verification comes from the contract"
        raise ValueError(msg)

    run_orders = Order.objects.filter(
        purchaser=user,
        state=OrderStatus.FULFILLED,
        lines__purchased_content_type=ContentType.objects.get_for_model(CourseRun),
        lines__purchased_object_id=run.id,
    ).distinct()
    entitlement_orders = list(
        run_orders.filter(
            total_price_paid=0,
            discounts__redeemed_discount__redemption_type=REDEMPTION_TYPE_INTERNAL,
        )
    )
    if not entitlement_orders:
        msg = f"{user.email}'s enrollment in {run.courseware_id} has no program entitlement order"
        raise ValueError(msg)
    other_orders = run_orders.exclude(id__in=[order.id for order in entitlement_orders])
    if other_orders.exists():
        references = ", ".join(order.reference_number for order in other_orders)
        msg = (
            f"{user.email}'s enrollment in {run.courseware_id} is also backed by "
            f"order(s) {references}, which aren't program entitlements"
        )
        raise ValueError(msg)

    with transaction.atomic():
        for order in entitlement_orders:
            order.get_object_flow().cancel()
        PaidCourseRun.objects.filter(
            user=user, course_run=run, order__in=entitlement_orders
        ).delete()
        if enrollment.active:
            _, edx_success = downgrade_learner(enrollment)
        else:
            enrollment.update_mode_and_save(EDX_ENROLLMENT_AUDIT_MODE, no_user=True)
            edx_success = True

    return entitlement_orders, edx_success


def downgrade_program_enrollment_and_verified_runs(user, program):
    """
    Downgrade a user's ProgramEnrollment to audit, and downgrade the
    course-run enrollments (including those in nested programs) that are
    verified only because of the program purchase. Programs and runs with no
    audit track are unenrolled instead of downgraded.

    A course run's verified enrollment is left alone (not downgraded) if
    either:
    - it's a B2B-provisioned run (has a b2b_contracts entry) - governed by
      its contract, not this payment,
    - its course belongs to another program (this program's tree or an
      ancestor/sibling) that the learner has a fulfilled PaidProgram for, so
      the learner is still entitled to it, or
    - the learner has a fulfilled order for the run that still entitles them
      to it: a standalone purchase (paid for, or $0 through a discount that
      isn't a program's), or a $0 order funded by a program the learner
      still has a purchase of.

    Otherwise the run is downgraded, whether its verified mode came from
    upgrade_audit_run_enrollments_for_program_purchase (no order at all) or
    from a $0 order redeeming a program's internal enrollment-code discount
    (see create_verified_program_course_run_enrollment, which creates a real
    but zero-value order for a program-verified learner enrolling directly in
    one of the program's runs). That discount is internal and its code names
    the program (see Discount.make_program_discount_code), so the order is
    traced back to the program that funded it. A code that merely starts
    with a readable_id doesn't count.

    The funding program needn't be this one. When two programs cover the same
    run, refunding the one that funded the $0 order leaves the run alone,
    because the other program still covers it, so the order outlives its
    program. Refunding the second program then finds that order with nothing
    behind it, and doesn't count it as an independent purchase. Orphaned
    program-funded orders like that are refunded for the runs that are
    downgraded or unenrolled, so the learner can buy the run on its own
    afterwards.

    Args:
        user (User): The user whose program enrollment is being downgraded
        program (Program): The program that was refunded

    Returns:
        tuple[ProgramEnrollment | None, list of CourseRunEnrollment]: the
        downgraded program enrollment (None if there wasn't one to downgrade),
        and the course-run enrollments that were downgraded.
    """
    program_enrollment = ProgramEnrollment.all_objects.filter(
        user=user, program=program
    ).first()

    downgraded_program_enrollment = None
    if (
        program_enrollment is not None
        and program_enrollment.active
        and program_enrollment.enrollment_mode == PROGRAM_ENROLLMENT_UPGRADE_MODE
    ):
        downgraded_program_enrollment = _downgrade_or_deactivate_program_enrollment(
            user, program
        )

    # Programs nested in this one (at any depth) carry upgraded enrollments
    # because of this purchase too; handle them the same way.
    program_tree_ids = Program.expand_nested_program_ids([program.id])
    nested_program_ids = program_tree_ids - {program.id}
    nested_enrollments = ProgramEnrollment.objects.filter(
        user=user,
        program_id__in=nested_program_ids,
        enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        b2b_contract__isnull=True,
    ).select_related("program")
    for nested_enrollment in nested_enrollments:
        # Leave a nested program alone if the learner bought it separately.
        # The order being refunded is no longer fulfilled, so it doesn't count.
        if PaidProgram.fulfilled_paid_program_exists(user, nested_enrollment.program):
            continue
        _downgrade_or_deactivate_program_enrollment(user, nested_enrollment.program)

    verified_run_enrollments = CourseRunEnrollment.objects.filter(
        user=user,
        run__course__in=program.courses_qset_recursive,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        b2b_contract__isnull=True,
    ).select_related("run")

    # Programs the learner still has a fulfilled purchase of. The refunded
    # order is already out of FULFILLED state, so it isn't counted.
    paid_programs = list(
        PaidProgram.objects.filter(
            user=user, order__state=OrderStatus.FULFILLED
        ).select_related("program")
    )
    # Courses another fulfilled program purchase still covers, e.g. a nested
    # program bought separately or a parent program that also contains the run.
    covered_course_ids = set()
    for paid_program in paid_programs:
        covered_course_ids.update(
            paid_program.program.courses_qset_recursive.values_list("id", flat=True)
        )
    # A program-funded $0 order is backed by a purchase of its program, or of
    # a program it's nested in.
    supported_program_ids = Program.expand_nested_program_ids(
        paid_program.program_id for paid_program in paid_programs
    )

    candidate_run_enrollments = [
        run_enrollment
        for run_enrollment in verified_run_enrollments
        if run_enrollment.run.course_id not in covered_course_ids
    ]
    entitled_run_ids, orphaned_order_ids_by_run = _classify_run_orders(
        user,
        [run_enrollment.run for run_enrollment in candidate_run_enrollments],
        supported_program_ids,
    )
    released_run_enrollments = [
        run_enrollment
        for run_enrollment in candidate_run_enrollments
        if run_enrollment.run_id not in entitled_run_ids
    ]
    orphaned_order_ids = {
        order_id
        for run_enrollment in released_run_enrollments
        for order_id in orphaned_order_ids_by_run[run_enrollment.run_id]
    }

    downgraded_run_enrollments = _release_program_run_enrollments(
        user, program, released_run_enrollments, orphaned_order_ids
    )

    return downgraded_program_enrollment, downgraded_run_enrollments


def _program_funding_readable_ids(order):
    """
    The readable_ids of the programs whose internal discount paid for this
    order, or an empty set if it's a standalone order.

    Only a $0 order is program-funded: create_verified_program_course_run_enrollment
    makes one by redeeming the program's internal discount, whose code names
    the program (see Discount.make_program_discount_code). Learners can't
    redeem internal discounts, so a code of that form on one of them
    identifies the program. The caller has to check the readable_id names a
    real program.
    """
    if order.total_price_paid != 0:
        return set()
    readable_ids = set()
    for redemption in order.discounts.all():
        discount = redemption.redeemed_discount
        if discount.redemption_type != REDEMPTION_TYPE_INTERNAL:
            continue
        readable_id = Discount.program_readable_id_from_code(discount.discount_code)
        if readable_id is not None:
            readable_ids.add(readable_id)
    return readable_ids


def _classify_run_orders(user, runs, supported_program_ids):
    """
    Sort the learner's fulfilled orders for these runs into the ones that still
    entitle the learner to the run and the program-funded ones that don't.

    An order entitles the learner if it's a standalone purchase (paid for, or
    $0 through a discount that isn't a program's), or if it's program-funded
    and the learner still has a purchase of its program (supported_program_ids).
    A program-funded order whose program purchase was refunded is orphaned: it
    no longer entitles the learner, so it's refunded along with the access it
    gave. It can outlive its program when another program still covered the
    run at that refund (see downgrade_program_enrollment_and_verified_runs),
    and it would otherwise look like an independent purchase when that other
    program is refunded too.

    Args:
        user (User): the learner
        runs (list of CourseRun): the runs to check
        supported_program_ids (set of int): programs the learner still has a
            fulfilled purchase of, with the programs nested in them

    Returns:
        tuple[set of int, defaultdict[int, set of int]]: ids of the runs a
        fulfilled order still entitles the learner to, and for each run id,
        the ids of its orphaned program-funded orders
    """
    paid_runs = list(
        PaidCourseRun.objects.filter(
            user=user, course_run__in=runs, order__state=OrderStatus.FULFILLED
        )
        .select_related("order")
        .prefetch_related("order__discounts__redeemed_discount")
    )
    funding_readable_ids = {
        paid_run.pk: _program_funding_readable_ids(paid_run.order)
        for paid_run in paid_runs
    }
    program_ids_by_readable_id = dict(
        Program.objects.filter(
            readable_id__in=set().union(*funding_readable_ids.values())
        ).values_list("readable_id", "id")
    )

    entitled_run_ids = set()
    orphaned_order_ids_by_run = defaultdict(set)
    for paid_run in paid_runs:
        funding_program_ids = {
            program_ids_by_readable_id[readable_id]
            for readable_id in funding_readable_ids[paid_run.pk]
            if readable_id in program_ids_by_readable_id
        }
        if not funding_program_ids or funding_program_ids & supported_program_ids:
            entitled_run_ids.add(paid_run.course_run_id)
        else:
            orphaned_order_ids_by_run[paid_run.course_run_id].add(paid_run.order_id)
    return entitled_run_ids, orphaned_order_ids_by_run


def _release_program_run_enrollments(user, program, run_enrollments, order_ids):
    """
    Take away the verified access a refunded program gave these enrollments.

    Refunds the orphaned program-funded $0 orders that verified the user in
    these runs (see _classify_run_orders). Left fulfilled, their PaidCourseRun rows make
    checkout think the learner already bought the run
    (Basket.has_user_purchased_same_courserun), so a learner whose program was
    refunded couldn't buy one of its runs on its own.

    Runs with no audit track are then unenrolled (which deletes their
    PaidCourseRun rows); the rest are downgraded to audit.

    The order refunds and the enrollment changes share one transaction.
    Refunding the orders is what lets checkout sell the run again, so if they
    committed first, the learner could buy and fulfill the run before the
    enrollment changes ran, and those changes would then unenroll or downgrade
    the newly paid enrollment and delete its PaidCourseRun row. In one
    transaction, checkout sees the run as already purchased until the
    enrollments are updated too.

    Args:
        user (User): the learner
        program (Program): the refunded program
        run_enrollments (list of CourseRunEnrollment): the verified
            enrollments the refund takes away
        order_ids (set of int): the orphaned program-funded orders for these
            runs

    Returns:
        list of CourseRunEnrollment: the enrollments downgraded to audit
    """
    if not run_enrollments:
        return []

    reason = f"Program {program.readable_id} was refunded"
    with transaction.atomic():
        orders = Order.objects.filter(id__in=order_ids, state=OrderStatus.FULFILLED)
        for order in orders:
            # The program refund sends the learner its own email, so these $0
            # orders don't each send one.
            order.get_object_flow().refund(
                api_response_data={
                    "id": f"program-refund-{uuid4()}",
                    "is_administrative": True,
                    "reason": reason,
                },
                amount=0,
                reason=reason,
                send_email=False,
            )

        # After the refund: deactivate_run_enrollment deletes the PaidCourseRun
        # rows used above to find the orders.
        audit_runs = []
        for enrollment in run_enrollments:
            if enrollment.run.has_free_audit:
                audit_runs.append(enrollment.run)
            else:
                # No audit track to fall back to, so the learner is unenrolled.
                deactivate_run_enrollment(
                    enrollment,
                    ENROLL_CHANGE_STATUS_REFUNDED,
                    keep_failed_enrollments=True,
                )

        if not audit_runs:
            return []

        # A downgrade only takes access away, so export compliance doesn't
        # apply (as for the ProgramEnrollment downgrade).
        downgraded_run_enrollments, _ = create_run_enrollments(
            user,
            audit_runs,
            mode=EDX_ENROLLMENT_AUDIT_MODE,
            change_status=ENROLL_CHANGE_STATUS_REFUNDED,
            keep_failed_enrollments=True,
            skip_compliance_check=True,
            skip_country_block_check=True,
        )
    return downgraded_run_enrollments


def _downgrade_or_deactivate_program_enrollment(user, program):
    """
    Move a user's upgraded ProgramEnrollment back to audit, or deactivate it
    if the program has no audit track.

    Returns:
        ProgramEnrollment | None: the downgraded enrollment, or None if it was
        deactivated (or there was nothing to change)
    """
    if not program.has_free_audit:
        enrollment = ProgramEnrollment.objects.filter(
            user=user,
            program=program,
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
        ).first()
        if enrollment is not None:
            enrollment.deactivate_and_save(ENROLL_CHANGE_STATUS_REFUNDED, no_user=True)
        return None

    downgraded_enrollments = create_program_enrollments(
        user,
        [program],
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        skip_export_compliance_check=True,
    )
    downgraded_enrollment = first_or_none(downgraded_enrollments)
    if downgraded_enrollment is not None:
        # create_program_enrollments has no change_status kwarg, so tag
        # the refund onto the enrollment directly - active stays True,
        # this is audit-trail/reporting only (e.g. HubSpot sync), not a
        # deactivation.
        downgraded_enrollment.change_status = ENROLL_CHANGE_STATUS_REFUNDED
        downgraded_enrollment.save_and_log(None)
    return downgraded_enrollment


def deactivate_run_enrollment(
    run_enrollment,
    change_status,
    keep_failed_enrollments=None,
    send_notification=True,  # noqa: FBT002
):
    """
    Helper method to deactivate a CourseRunEnrollment

    Args:
        run_enrollment (CourseRunEnrollment): The course run enrollment to deactivate
        change_status (str): The change status to set on the enrollment when deactivating
        keep_failed_enrollments: (boolean): If True, keeps the local enrollment record
            in the database even if the enrollment fails in edX.
            If None, defaults to the value of the IGNORE_EDX_FAILURES feature flag.
        send_notification (bool): If True, sends unenrollment email to the learner.
            Defaults to True.

    Returns:
        CourseRunEnrollment: The deactivated enrollment
    """

    if keep_failed_enrollments is None:
        keep_failed_enrollments = settings.FEATURES.get(
            features.IGNORE_EDX_FAILURES, False
        )

    try:
        unenroll_edx_course_run(run_enrollment)
    except Exception:  # pylint: disable=broad-except
        log.exception(
            "Failed to unenroll course run '%s' for user '%s' in edX",
            run_enrollment.run.courseware_id,
            run_enrollment.user.email,
        )
        if not keep_failed_enrollments:
            return None
        edx_unenrolled = False
    else:
        edx_unenrolled = True
        if send_notification:
            mail_api.send_course_run_unenrollment_email(run_enrollment)
    if edx_unenrolled:
        run_enrollment.edx_enrolled = False
        run_enrollment.edx_emails_subscription = False
    run_enrollment.deactivate_and_save(change_status, no_user=True)

    PaidCourseRun.objects.filter(
        user=run_enrollment.user, course_run=run_enrollment.run
    ).delete()

    return run_enrollment


def defer_enrollment(  # noqa: C901
    user,
    from_courseware_id,
    to_courseware_id,
    keep_failed_enrollments=False,  # noqa: FBT002
    force=False,  # noqa: FBT002
):
    """
    Deactivates a user's existing enrollment in one course run and enrolls the user in another.
    If the to_courseware_id is None, the user is simply unenrolled from the from_courseware_id run.

    Args:
        user (User): The enrolled user
        from_courseware_id (str): The courseware_id value of the currently enrolled CourseRun
        to_courseware_id (str): The courseware_id value of the desired CourseRun
        keep_failed_enrollments: (boolean): If True, keeps the local enrollment record
            in the database even if the enrollment fails in edX.
        force (bool): If True, the deferral will be completed even if the current enrollment is inactive
            or the desired enrollment is in a different course

    Deferrals are done by support for a learner who is already enrolled, so
    they skip the export compliance check, including any prior decline on file.

    Returns:
        (CourseRunEnrollment, CourseRunEnrollment): The deactivated enrollment paired with the
            new enrollment that was the target of the deferral
    """
    from_enrollment = CourseRunEnrollment.all_objects.get(
        user=user, run__courseware_id=from_courseware_id
    )

    to_run = (
        CourseRun.objects.get(courseware_id=to_courseware_id)
        if to_courseware_id
        else None
    )

    if to_run is None:
        deferred_enrollments, _ = create_run_enrollments(
            user=user,
            runs=[from_enrollment.run],
            change_status=ENROLL_CHANGE_STATUS_DEFERRED,
            keep_failed_enrollments=keep_failed_enrollments,
            mode=EDX_ENROLLMENT_AUDIT_MODE,
            skip_compliance_check=True,
            skip_country_block_check=True,
        )
        return first_or_none(deferred_enrollments), None

    downgraded_enrollments = []
    already_deferred_from = (
        from_enrollment.change_status == ENROLL_CHANGE_STATUS_DEFERRED
    )

    if not force and not from_enrollment.active:
        raise ValidationError(
            f"Cannot defer from inactive enrollment (id: {from_enrollment.id}, run: {from_enrollment.run.courseware_id}, user: {user.email}). "  # noqa: EM102
            "Set force=True to defer anyway."
        )
    if from_enrollment.run == to_run:
        raise ValidationError(
            f"Cannot defer to the same course run (run: {to_run.courseware_id})"  # noqa: EM102
        )
    if not force and not to_run.is_enrollable:
        raise ValidationError(
            f"Cannot defer to a course run that is outside of its enrollment period (run: {to_run.courseware_id})."  # noqa: EM102
        )
    if not force and from_enrollment.run.course != to_run.course:
        raise ValidationError(
            f"Cannot defer to a course run of a different course ('{from_enrollment.run.course.title}' -> '{to_run.course.title}'). "  # noqa: EM102
            "Set force=True to defer anyway."
        )

    if already_deferred_from:
        # check if user was already enrolled in verified track
        to_enrollments = CourseRunEnrollment.objects.filter(
            user=user, run=to_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
        ).first()
        if to_enrollments:
            return from_enrollment, to_enrollments

    # Deactivate an existing audit enrollment before enrolling in verified
    # this way we enroll in verified even if the upgrade deadline is in the past
    to_enrollments = CourseRunEnrollment.objects.filter(
        user=user, run=to_run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    ).first()
    if to_enrollments:
        to_enrollments = deactivate_run_enrollment(
            to_enrollments,
            change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
            keep_failed_enrollments=keep_failed_enrollments,
        )
        if to_enrollments is None or to_enrollments.edx_enrolled is True:
            raise Exception(  # noqa: TRY002
                f"Failed to deactivate audit enrollment for course run '{to_run}'"  # noqa: EM102
            )

    to_enrollments, enroll_success = create_run_enrollments(
        user=user,
        runs=[to_run],
        change_status=None,
        keep_failed_enrollments=keep_failed_enrollments,
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
        skip_compliance_check=True,
        skip_country_block_check=True,
    )
    if not enroll_success and not keep_failed_enrollments:
        raise Exception(  # noqa: TRY002
            f"Api call to enroll on edX was not successful for course run '{to_run}'"  # noqa: EM102
        )
    if not already_deferred_from:
        downgraded_enrollments, enroll_success = create_run_enrollments(
            user=user,
            runs=[from_enrollment.run],
            change_status=ENROLL_CHANGE_STATUS_DEFERRED,
            keep_failed_enrollments=keep_failed_enrollments,
            mode=EDX_ENROLLMENT_AUDIT_MODE,
            skip_compliance_check=True,
            skip_country_block_check=True,
        )
        if not enroll_success and not keep_failed_enrollments:
            raise Exception(  # noqa: TRY002
                "Api call to change enrollment mode to audit on edX "  # noqa: EM102
                f"was not successful for course run '{from_courseware_id}'"
            )
    if PaidCourseRun.fulfilled_paid_course_run_exists(user, from_enrollment.run):
        from_enrollment.change_payment_to_run(to_run)

    return first_or_none(downgraded_enrollments), first_or_none(to_enrollments)


def ensure_course_run_grade(user, course_run, edx_grade, should_update=False):  # noqa: FBT002
    """
    Ensure that the local grades repository has the grade for the User/CourseRun combination supplied.

    Args:
        user (user.models.User): The user for whom the grade is being synced
        course_run (courses.models.CourseRun): The course run for which the grade is created
        edx_grade (edx_api.grades.models.UserCurrentGrade): The OpenEdx grade object
        should_update (bool): Update the local grade record if it exists

    Returns:
        Tuple[ CourseRunGrade, bool, bool ]: A Tuple containing None or CourseRunGrade object,
            A bool representing if the run grade is created, A bool representing if a run grade is updated
    """
    grade_properties = {
        "grade": edx_grade.percent,
        "passed": edx_grade.passed,
        "letter_grade": edx_grade.letter_grade,
    }

    updated = False
    if should_update:
        with transaction.atomic():
            (
                run_grade,
                created,
            ) = CourseRunGrade.objects.select_for_update().get_or_create(
                course_run=course_run, user=user, defaults=grade_properties
            )

            if (
                not created
                and not run_grade.set_by_admin
                and not has_equal_properties(run_grade, grade_properties)
            ):
                # Perform actual update now.
                run_grade.grade = edx_grade.percent
                run_grade.passed = edx_grade.passed
                run_grade.letter_grade = edx_grade.letter_grade
                run_grade.save_and_log(None)
                updated = True

    else:
        run_grade, created = CourseRunGrade.objects.get_or_create(
            course_run=course_run, user=user, defaults=grade_properties
        )
    return run_grade, created, updated


def _filter_valid_course_keys(runs):
    """Filter runs to get valid course keys and create lookup dict."""
    runs_by_course_id = {}
    invalid_course_ids = []

    for run in runs:
        if re.match(COURSE_KEY_PATTERN, run.courseware_id):
            runs_by_course_id[run.courseware_id] = run
        else:
            invalid_course_ids.append(run.courseware_id)

    if invalid_course_ids:
        log.warning("Skipping invalid course keys: %s", invalid_course_ids)

    valid_course_keys = list(runs_by_course_id.keys())
    return valid_course_keys, runs_by_course_id


def _sync_course_run_from_edx(run, course_detail):
    """
    Apply edX course detail values to a CourseRun, saving only when something
    actually changed.

    Skipping the save when nothing differs avoids a pointless full-column
    UPDATE and, more importantly, the Fastly purge that the run's post_save
    signal would otherwise trigger for its parent course on every sync pass.

    Args:
        run (CourseRun): the run to update.
        course_detail (CourseDetail): the incoming edX course detail.

    Returns:
        bool: True if the run was changed and saved, False if it was unchanged.
    """
    # Only sync the certificate date if it's set in edX, otherwise fall back
    # to the course's end date.
    certificate_available_date = (
        course_detail.certificate_available_date or course_detail.end
    )
    incoming_values = {
        "title": course_detail.name,
        "start_date": course_detail.start,
        "end_date": course_detail.end,
        "enrollment_start": course_detail.enrollment_start,
        "enrollment_end": course_detail.enrollment_end,
        "is_self_paced": course_detail.is_self_paced(),
        "certificate_available_date": certificate_available_date,
    }

    if all(getattr(run, field) == value for field, value in incoming_values.items()):
        return False

    # Reset the expiration_date so it is calculated automatically and does not
    # raise a validation error now that the start or end date has changed.
    if run.start_date != course_detail.start or run.end_date != course_detail.end:
        run.expiration_date = None

    for field, value in incoming_values.items():
        setattr(run, field, value)

    run.save()
    return True


def sync_course_runs(runs):
    """
    Sync course run dates and title from Open edX using course list API

    Args:
        runs ([CourseRun]): list of CourseRun objects.

    Returns:
        tuple: (success_count, failure_count) where success_count is the number
        of runs that had changed edX values and were saved (runs already in sync
        are skipped and counted as neither success nor failure), and
        failure_count is the number of runs that errored while syncing.
    """
    api_client, using_jwt = get_edx_api_course_list_client()

    success_count = 0
    failure_count = 0

    valid_course_ids, runs_by_course_id = _filter_valid_course_keys(runs)

    if not valid_course_ids:
        log.warning("No valid course keys found to sync")
        return 0, len(runs)

    received_course_ids = set()
    failed_course_ids = set()
    # Fetch one batch at a time so a failed batch doesn't stop the rest.
    for start in range(0, len(valid_course_ids), COURSE_LIST_BATCH_SIZE):
        batch = valid_course_ids[start : start + COURSE_LIST_BATCH_SIZE]
        try:
            try:
                course_details = _get_course_list_batch(api_client, batch)
            except HTTPError as e:
                # Switch before refetching, so later batches use the static
                # token whatever this refetch returns.
                api_client, using_jwt = _static_client_if_jwt_rejected(e, using_jwt)
                course_details = _get_course_list_batch(api_client, batch)
        except Exception:  # pylint: disable=broad-except
            failure_count += len(batch)
            failed_course_ids.update(batch)
            log.exception("Bulk course list API error for course keys %s", batch)
            continue

        for course_detail in course_details:
            received_course_ids.add(course_detail.course_id)

            if course_detail.course_id not in runs_by_course_id:
                log.warning(
                    "Course detail received for unrequested course ID: %s",
                    course_detail.course_id,
                )
                continue

            run = runs_by_course_id[course_detail.course_id]

            try:
                if _sync_course_run_from_edx(run, course_detail):
                    success_count += 1
                    log.info("Updated course run: %s", run.courseware_id)
                else:
                    log.debug("No changes for course run: %s", run.courseware_id)

            except Exception as e:  # pylint: disable=broad-except  # noqa: BLE001
                # Report any validation or otherwise model errors
                log.error("%s: %s", str(e), run.courseware_id)  # noqa: TRY400
                failure_count += 1

    # Failed batches were already logged above
    missing_course_ids = set(valid_course_ids) - received_course_ids - failed_course_ids
    if missing_course_ids:
        log.warning(
            "No data received for requested courses: %s",
            list(missing_course_ids),
        )

    return success_count, failure_count


def _get_course_list_batch(api_client, course_keys):
    """
    Fetch course details for one batch of course keys, waiting and retrying
    when edX rate-limits the request (HTTP 429).

    Args:
        api_client (CourseList): the edX course list client
        course_keys (list of str): the course keys in this batch

    Returns:
        list of CourseDetail: the course details edX returned for the batch
    """
    max_retries = settings.OPENEDX_COURSE_LIST_THROTTLE_MAX_RETRIES
    for attempt in range(max_retries + 1):
        try:
            return list(
                api_client.get_courses(
                    course_keys=course_keys,
                    username=settings.OPENEDX_SERVICE_WORKER_USERNAME,
                )
            )
        except HTTPError as e:  # noqa: PERF203
            response = e.response
            if (
                response is None
                or response.status_code != HTTP_429_TOO_MANY_REQUESTS
                or attempt == max_retries
            ):
                raise
            wait_seconds = _course_list_retry_wait_seconds(response)
            log.warning(
                "Course list API rate-limited us, retrying in %s seconds", wait_seconds
            )
            time.sleep(wait_seconds)
    msg = "unreachable"  # the loop either returns or raises
    raise AssertionError(msg)


def _static_client_if_jwt_rejected(error, using_jwt):
    """
    Get the static service worker token's course list client if edX rejected
    the client-credentials JWT (401/403), e.g. because its app is owned by a
    non-staff user. Any other error is re-raised.

    Args:
        error (HTTPError): the error from fetching a batch of course details
        using_jwt (bool): whether that fetch used the client-credentials JWT

    Returns:
        tuple: (CourseList, bool) the static token's client, and False
    """
    if (
        not using_jwt
        or error.response is None
        or error.response.status_code not in (HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN)
    ):
        raise error
    log.error(
        "Course list API rejected the client-credentials JWT (HTTP %s), "
        "using the static service worker token instead",
        error.response.status_code,
    )
    return get_edx_api_course_list_client(use_jwt=False)


def _course_list_retry_wait_seconds(response):
    """
    How long to wait before retrying a rate-limited course list request.

    edX's course list API drops the throttle's Retry-After header (its
    DeveloperErrorViewMixin rebuilds the error response), but keeps the wait in
    the body's developer_message, e.g. "Request was throttled. Expected
    available in 12 seconds." Use Retry-After if it's ever sent, then that
    message, and otherwise a full throttle window. Never wait longer than one
    window.
    """
    max_wait = settings.OPENEDX_COURSE_LIST_THROTTLE_WAIT_SECONDS
    retry_after = response.headers.get("Retry-After", "")
    if not retry_after.isdecimal():
        try:
            message = response.json().get("developer_message", "")
        except (ValueError, AttributeError):
            message = ""
        match = re.search(r"available in (\d+) second", str(message))
        retry_after = match.group(1) if match else ""
    try:
        return min(int(retry_after), max_wait)
    except ValueError:
        return max_wait


def pull_course_modes(run: CourseRun) -> tuple[list[CourseMode], int]:
    """
    Pull the course modes for the given run and store them locally.

    We only generally care about "audit" and "verified", but this will store any
    others that happen to be configured as well.

    Args:
        run (CourseRun): CourseRun object to retrieve modes for
    Returns:
        tuple of edX modes retrieved and count of modes created
    """

    modes = get_edx_course_modes(course_id=run.courseware_id)
    new_mode_count = 0

    for edx_mode in modes:
        mxo_mode, created = EnrollmentMode.objects.get_or_create(
            mode_slug=edx_mode.mode_slug,
            defaults={
                "mode_display_name": edx_mode.mode_display_name,
                "requires_payment": edx_mode.mode_slug == EDX_ENROLLMENT_VERIFIED_MODE,
            },
        )

        run.enrollment_modes.add(mxo_mode)

        if created:
            new_mode_count += 1

    run.save()

    return (modes, new_mode_count)


def check_course_modes(run: CourseRun) -> tuple[bool, bool]:
    """
    Check that the course has the course modes we expect.

    We expect an `audit` and a `verified` mode in our course runs. If these don't
    exist for the given course, this will create them on both the edX side and
    on the MITx Online side. (If the default audit and verified modes don't exist,
    then we'll make those too.)

    Args:
        runs (CourseRun): CourseRun object to check

    Returns:
        (audit_created: bool, verified_created: bool): Tuple of mode status - true for created, false for found
    """

    modes, _ = pull_course_modes(run)

    found_audit, found_verified = (False, False)

    mxo_audit_mode, _ = EnrollmentMode.objects.get_or_create(
        mode_slug=EDX_ENROLLMENT_AUDIT_MODE,
        defaults={
            "mode_display_name": EDX_ENROLLMENT_AUDIT_MODE,
            "requires_payment": False,
        },
    )
    mxo_verified_mode, _ = EnrollmentMode.objects.get_or_create(
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
        defaults={
            "mode_display_name": EDX_ENROLLMENT_VERIFIED_MODE,
            "requires_payment": True,
        },
    )

    for mode in modes:
        if mode.mode_slug == EDX_ENROLLMENT_AUDIT_MODE:
            found_audit = True

        if mode.mode_slug == EDX_ENROLLMENT_VERIFIED_MODE:
            found_verified = True

    if not found_audit:
        create_edx_course_mode(
            course_id=run.courseware_id,
            mode_slug=EDX_ENROLLMENT_AUDIT_MODE,
            mode_display_name="Audit",
            description="Audit",
            expiration_datetime=None,
            currency="USD",
        )
        run.enrollment_modes.add(mxo_audit_mode)

    if not found_verified:
        create_edx_course_mode(
            course_id=run.courseware_id,
            mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
            mode_display_name="Verified",
            description="Verified",
            currency="USD",
            min_price=10,
            expiration_datetime=run.upgrade_deadline if run.upgrade_deadline else None,
        )
        run.enrollment_modes.add(mxo_verified_mode)

    if not (found_audit or found_verified):
        run.save()

    # these are created flags, not found flags
    return (not found_audit, not found_verified)


def sync_course_mode(runs: list[CourseRun]) -> list[int]:
    """
    Sync the course runs' upgrade deadline with the expiration date in its verified mode.

    Args:
        runs ([CourseRun]): list of CourseRun objects.

    Returns:
        [int, int]: Count of successful and failed operations
    """

    success_count = 0
    failure_count = 0

    # Iterate all eligible runs and sync if possible
    for run in runs:
        try:
            course_modes, _ = pull_course_modes(run)
        except HTTPError as e:  # noqa: PERF203
            failure_count += 1
            if e.response.status_code == HTTP_404_NOT_FOUND:
                log.error(  # noqa: TRY400
                    "Course mode not found on edX for readable id: %s",
                    run.courseware_id,
                )
            else:
                log.error("%s: %s", str(e), run.courseware_id)  # noqa: TRY400
        except Exception as e:  # pylint: disable=broad-except  # noqa: BLE001
            failure_count += 1
            log.error("%s: %s", str(e), run.courseware_id)  # noqa: TRY400
        else:
            for course_mode in course_modes:
                if (
                    course_mode.mode_slug == EDX_ENROLLMENT_VERIFIED_MODE
                    and run.upgrade_deadline != course_mode.expiration_datetime
                ):
                    run.upgrade_deadline = course_mode.expiration_datetime
                    try:
                        run.save()
                        success_count += 1
                        log.info(
                            "Updated upgrade deadline for course run: %s",
                            run.courseware_id,
                        )
                    except Exception as e:  # pylint: disable=broad-except  # noqa: BLE001
                        # Report any validation or otherwise model errors
                        log.error("%s: %s", str(e), run.courseware_id)  # noqa: TRY400
                        failure_count += 1

    return [success_count, failure_count]


def is_program_text_id(item_text_id):
    """
    Analyzes a text id for some enrollable item and returns True if it's a program id

    Args:
        item_text_id (str): The text id for some enrollable item (program/course run)

    Returns:
        bool: True if the given id is a program id
    """
    return item_text_id.startswith(PROGRAM_TEXT_ID_PREFIX)


def process_course_run_grade_certificate(
    course_run_grade,
    should_force_create=False,  # noqa: FBT002
    *,
    defer_hubspot_sync=False,
):
    """
    Ensure that the course run certificate is in line with the values in the course run grade

    Args:
        course_run_grade (courses.models.CourseRunGrade): The course run grade for which to generate/delete the certificate
        should_force_create (bool): If True, it will force the certificate creation without matching criteria
        defer_hubspot_sync (bool): If True, skip the per-user HubSpot sync; the
            caller is responsible for batch-syncing users whose certificates changed
    Returns:
        Tuple[ CourseRunCertificate, bool, bool ]: A Tuple containing None or CourseRunCertificate object,
            A bool representing if the certificate is created, A bool representing if a certificate is deleted
    """
    from hubspot_sync.task_helpers import sync_hubspot_user  # noqa: PLC0415

    user = course_run_grade.user
    course_run = course_run_grade.course_run

    # A grade of 0.0 indicates that the certificate should be deleted
    should_delete = not bool(course_run_grade.grade)
    should_create = course_run_grade.is_certificate_eligible or should_force_create

    if should_delete:
        delete_count, _ = CourseRunCertificate.objects.filter(
            user=user, course_run=course_run
        ).delete()
        if delete_count > 0 and not defer_hubspot_sync:
            sync_hubspot_user(user)
        return None, False, (delete_count > 0)

    elif should_create:
        course = course_run.course
        if course.certificates_disabled:
            log.warning(
                "Skipping certificate creation for user=%s run=%s: "
                "certificates are disabled for course %s",
                user.id,
                course_run.courseware_id,
                course.readable_id,
            )
            return None, False, False
        # get_certificate_page_revision() re-checks live status on every call
        # instead of trusting the Course.certificate_page cached_property,
        # which would go stale across a batch that reuses the same
        # Course/CourseRun object for many users (e.g. the certificate
        # generation cron).
        certificate_page_revision = course.get_certificate_page_revision()
        if not certificate_page_revision:
            # certificate_page_revision is non-nullable, so a certificate can
            # only be created once the certificate page has a saved revision
            # to point to - a live page alone isn't enough.
            log.warning(
                "Skipping certificate creation for user=%s run=%s: no live, "
                "revisioned certificate page",
                user.id,
                course_run.courseware_id,
            )
            return None, False, False
        try:
            # Pass the revision checked above rather than letting save()
            # look it up again, so the check and the write can't disagree.
            certificate, created = CourseRunCertificate.objects.get_or_create(
                user=user,
                course_run=course_run,
                defaults={"certificate_page_revision": certificate_page_revision},
            )
            if created and not defer_hubspot_sync:
                sync_hubspot_user(user)
            if not certificate.verifiable_credential_id:
                create_verifiable_credential(certificate)
            return certificate, created, False  # noqa: TRY300
        except IntegrityError:
            # The expected case: a certificate already exists but the default
            # manager hides it (revoked, or issue_date in the future), so
            # get_or_create tried to insert a duplicate. Anything else (e.g. a
            # NOT NULL or FK violation) is unexpected and logged as an error.
            if CourseRunCertificate.all_objects.filter(
                user=user, course_run=course_run
            ).exists():
                log.warning(
                    "IntegrityError caught processing certificate for %s for "
                    "user %s - an existing certificate is revoked or not yet "
                    "issued.",
                    course_run.courseware_id,
                    user,
                )
            else:
                log.exception(
                    "IntegrityError creating certificate for user=%s run=%s",
                    user.id,
                    course_run.courseware_id,
                )
    return None, False, False


def get_certificate_grade_eligible_runs(now):
    """
    Get the list of course runs that are eligible for Grades update/creation and certificates creation
    """
    # Get all the course runs eligible for certificates generation
    # For a valid run it would be live, certificate_available_date would be in future or within a month of passing
    # the certificate_available_date.
    # Changes for variants: if the run is a variant for anything _other_ than a
    # language, make it ineligible for a certificate.

    course_runs = (
        CourseRun.objects.live(include_b2b=True)
        .nonvariant()
        .filter(
            Q(certificate_available_date__isnull=True)
            | Q(
                certificate_available_date__gt=now
                - timedelta(days=settings.CERTIFICATE_CREATION_WINDOW_IN_DAYS)
            )
        )
    )
    return course_runs  # noqa: RET504


def generate_course_run_certificates(  # noqa: C901
    user=None,
    course_run=None,
    force=False,  # noqa: FBT002
):
    """
    Hits the edX grades API and generates the certificates and grades for users for course runs.

    Each parameter works independently:
    - If course_run is provided, only that course run is processed (skipping course runs eligibility filtering).
    - If user is provided, only that user's grade/certificate is processed.
    - If force is True, certificate date/eligibility checks are bypassed.

    When called without arguments (periodic task path), it fetches all eligible course runs and
    processes grades/certificates for all users in each run.

    Args:
        user (User or None): If provided, process only this user's grade/certificate.
        course_run (CourseRun or None): If provided, process only this course run.
        force (bool): If True, bypass certificate_available_date and eligibility checks.

    Returns:
        None
    """
    from hubspot_sync.task_helpers import sync_hubspot_users_batch  # noqa: PLC0415

    now = now_in_utc()
    # Batch HubSpot syncs only on bulk invocations (periodic task / whole-run
    # processing); single-user calls (e.g. the edX webhook) keep the
    # real-time per-user sync.
    defer_hubspot_sync = user is None

    if course_run:
        course_runs = [course_run]
    else:
        course_runs = get_certificate_grade_eligible_runs(now)

        if course_runs is None or course_runs.count() == 0:
            log.info("No course runs matched the certificates generation criteria")
            return

    for run in course_runs:
        edx_grade_user_iter = exception_logging_generator(
            get_edx_grades_with_users(run, user=user)
        )
        stats = Counter()
        changed_cert_user_ids = set()
        for edx_grade, run_user in edx_grade_user_iter:
            try:
                course_run_grade, created, updated = ensure_course_run_grade(
                    user=run_user,
                    course_run=run,
                    edx_grade=edx_grade,
                    should_update=True,
                )
            except ValidationError:
                msg = f"Can't save grade {edx_grade} for {run_user} in {run}, skipping certificate generation"
                log.exception(msg)
                continue

            if created:
                stats["created_grades"] += 1
            elif updated:
                stats["updated_grades"] += 1

            # Check certificate generation eligibility
            # When force is True: bypass checks (e.g. webhook path where edX already
            #   determined the certificate is ready)
            # Otherwise:
            #   1. For self_paced course runs we generate certificates right away irrespective
            #      of certificate_available_date
            #   2. For other course runs we generate certificates if the certificate_available_date
            #      has passed
            if (
                force
                or run.is_self_paced
                or (
                    run.certificate_available_date
                    and run.certificate_available_date <= now
                )
            ):
                try:
                    _, created, deleted = process_course_run_grade_certificate(
                        course_run_grade=course_run_grade,
                        defer_hubspot_sync=defer_hubspot_sync,
                    )
                except Exception:
                    stats["failed_certificates"] += 1
                    log.exception(
                        "Error creating certificate for user=%s and course_run=%s",
                        run_user.id,
                        run.courseware_id,
                    )
                    continue

                if deleted:
                    changed_cert_user_ids.add(run_user.id)
                    log.warning(
                        "Certificate deleted for user %s and course_run %s",
                        run_user,
                        run,
                    )
                elif created:
                    changed_cert_user_ids.add(run_user.id)
                    log.warning(
                        "Certificate created for user %s and course_run %s",
                        run_user,
                        run,
                    )
                    stats["generated_certificates"] += 1

        if defer_hubspot_sync:
            sync_hubspot_users_batch(changed_cert_user_ids)
        log.info(
            f"Finished processing course run {run}: created grades for {stats['created_grades']} users, updated grades for {stats['updated_grades']} users, generated certificates for {stats['generated_certificates']} users, failed certificates for {stats['failed_certificates']} users"  # noqa: G004
        )


def manage_course_run_certificate_access(user, courseware_id, revoke_state):
    """
    Revokes/Un-Revokes a course run certificate.

    Args:
        user (User): a Django user.
        courseware_id (str): A string representing the course run's courseware_id.
        revoke_state (bool): A flag representing True(Revoke), False(Un-Revoke)

    Returns:
        bool: A boolean representing the revoke/unrevoke success
    """
    course_run = CourseRun.objects.get(courseware_id=courseware_id)

    try:
        course_run_certificate = CourseRunCertificate.all_objects.get(
            user=user, course_run=course_run
        )
    except CourseRunCertificate.DoesNotExist:
        log.warning(
            "Course run certificate for user: %s and course_run: %s does not exist.",
            user.edx_username,
            course_run,
        )
        return False

    course_run_certificate.is_revoked = revoke_state
    course_run_certificate.save()

    return True


def override_user_grade(
    user,
    override_grade,
    letter_grade,
    courseware_id,
    should_force_pass=False,  # noqa: FBT002
):
    """Override grade for a user

    Args:
        user (User): a Django user.
        courseware_id (str): A string representing the course run's courseware_id.
        override_grade (float): A float value for the grade override between (0.0 and 1.0) - 0.0 would mean passed=False
        letter_grade (str): A string representing a letter grade for the course run.
        should_force_pass (bool): A flag representing if user should mark as passed forcefully (In this case we don't know
        the grading policy based in edX so we manually take a value for forcing the passed status)
    Returns:
        (CourseRunGrade): The updates grade of the user
    """

    if not is_grade_valid(override_grade):
        raise ValidationError("Invalid value for grade. Allowed range: 0.0 - 1.0")  # noqa: EM101

    if not is_letter_grade_valid(letter_grade):
        raise ValidationError("Invalid letter grade string. Allowed values: A-F")  # noqa: EM101

    with transaction.atomic():
        course_run_grade = CourseRunGrade.objects.select_for_update().get(
            user=user, course_run__courseware_id=courseware_id
        )
        course_run_grade.grade = override_grade
        course_run_grade.passed = bool(override_grade) if should_force_pass else False
        course_run_grade.letter_grade = letter_grade
        course_run_grade.set_by_admin = True
        course_run_grade.save_and_log(None)

    return course_run_grade


def _has_earned_program_cert(user, program):
    """
    Return True if the user has satisfied the program's requirement tree.

    A course counts when the user, actively enrolled in one of its runs, holds an
    unrevoked certificate for that run or a passing grade in a run that does not
    offer the verified mode. A required program counts through the user's
    unrevoked certificate in it when it has a paid enrollment mode, and otherwise
    when the user satisfies its own tree.

    Args:
        user (User): a Django user.
        program (programs.models.Program): program where the user is enrolled.
    """

    passed_course_ids = _program_passed_course_ids(user, program)

    def _has_earned_required_program(required_program):
        # A required program with a paid mode counts through its own
        # certificate; otherwise it counts when the learner would have earned one.
        if _counts_through_program_certificate(required_program):
            return ProgramCertificate.all_objects.filter(
                user=user, program=required_program, is_revoked=False
            ).exists()
        return _has_earned_program_cert(user, required_program)

    return is_requirement_tree_satisfied(
        program,
        course_satisfied=passed_course_ids.__contains__,
        program_satisfied=_has_earned_required_program,
    )


def _program_passed_course_ids(user, program):
    """
    Return the ids of the program's courses that count as passed toward its
    certificate: the user, actively enrolled in a non-variant run of the course
    with no change status, holds an unrevoked certificate for that run or a
    passing grade in it when it doesn't offer the verified mode.
    """
    user_courseruns = (
        CourseRun.objects.filter(
            enrollments__user=user,
            enrollments__active=True,
            enrollments__change_status__isnull=True,
        )
        .nonvariant()
        .filter(course__in=program.courses_qset)
    )

    cert_courses = Course.objects.filter(
        courseruns__in=user_courseruns,
        courseruns__courseruncertificates__user=user,
        courseruns__courseruncertificates__is_revoked=False,
    )
    grade_courses = Course.objects.filter(
        courseruns__in=user_courseruns.exclude(
            enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
        ),
        courseruns__grades__user=user,
        courseruns__grades__passed=True,
    )
    return {
        *cert_courses.values_list("id", flat=True),
        *grade_courses.values_list("id", flat=True),
    }


def _counts_through_program_certificate(required_program):
    """Whether a required program counts through its own certificate (it has a paid mode)."""
    return required_program.enrollment_modes.filter(requires_payment=True).exists()


def _is_variant_run(run):
    return bool(run.variant_industry or run.variant_length)


def _is_source_run(run):
    # CourseRun.objects (used by _program_passed_course_ids) leaves these out.
    return run.is_source_run or run.run_tag == "SOURCE"


def _course_gap_reason(user, course):  # noqa: C901
    """
    Explain why a course doesn't count toward a program certificate for the
    user, using the same rules as _program_passed_course_ids.
    """
    enrollments = list(
        CourseRunEnrollment.all_objects.filter(user=user, run__course=course)
        .select_related("run")
        .order_by("run__start_date", "run__id")
    )
    if not enrollments:
        return "not enrolled in any run"

    reasons = []
    counting_runs = []
    for enrollment in enrollments:
        run_id = enrollment.run.courseware_id
        if _is_source_run(enrollment.run):
            reasons.append(f"{run_id} is a source run, which doesn't count")
        elif _is_variant_run(enrollment.run):
            reasons.append(f"{run_id} is a variant run, which doesn't count")
        elif enrollment.change_status:
            state = "active" if enrollment.active else "inactive"
            reasons.append(
                f'enrollment in {run_id} is marked "{enrollment.change_status}" '
                f"({state}), so it doesn't count"
            )
        elif not enrollment.active:
            reasons.append(f"enrollment in {run_id} is inactive")
        else:
            counting_runs.append(enrollment.run)

    if counting_runs:
        certificates = {
            certificate.course_run_id: certificate
            for certificate in CourseRunCertificate.all_objects.filter(
                user=user, course_run__in=counting_runs
            )
        }
        passed_run_ids = set(
            CourseRunGrade.objects.filter(
                user=user, course_run__in=counting_runs, passed=True
            ).values_list("course_run_id", flat=True)
        )
        verified_run_ids = set(
            CourseRun.all_objects.filter(
                id__in=[run.id for run in counting_runs],
                enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE,
            ).values_list("id", flat=True)
        )
        for run in counting_runs:
            certificate = certificates.get(run.id)
            if certificate is not None and certificate.is_revoked:
                reasons.append(f"certificate in {run.courseware_id} is revoked")
            elif run.id in passed_run_ids and run.id in verified_run_ids:
                reasons.append(
                    f"passed {run.courseware_id}, but it offers the verified track, "
                    "so a course certificate is needed"
                )
            else:
                reasons.append(
                    f"enrolled in {run.courseware_id} with no course certificate "
                    "or passing grade"
                )
    return "; ".join(reasons)


def explain_program_requirements(user, program) -> RequirementResult | None:
    """
    Show how the user stands against each node of the program's requirement
    tree, with the reason each unmet course or program isn't met.

    Its overall result matches _has_earned_program_cert.

    Returns:
        RequirementResult | None: None when the program has no requirements.
    """
    passed_course_ids = _program_passed_course_ids(user, program)

    def _explain_leaf(node):
        if node.is_course:
            course = node.course
            label = f"{course.readable_id} {course.title}"
            if node.course_id in passed_course_ids:
                return RequirementResult(label=label, satisfied=True)
            return RequirementResult(
                label=label,
                satisfied=False,
                detail=_course_gap_reason(user, course),
            )

        required_program = node.required_program
        label = f"Program {required_program.readable_id} {required_program.title}"
        if _counts_through_program_certificate(required_program):
            certificate = ProgramCertificate.all_objects.filter(
                user=user, program=required_program
            ).first()
            if certificate is not None and not certificate.is_revoked:
                return RequirementResult(label=label, satisfied=True)
            detail = (
                "program certificate is revoked"
                if certificate is not None
                else "no program certificate"
            )
            return RequirementResult(label=label, satisfied=False, detail=detail)

        nested = explain_program_requirements(user, required_program)
        if nested is None:
            return RequirementResult(
                label=label, satisfied=False, detail="has no requirements set up"
            )
        return RequirementResult(
            label=label,
            satisfied=nested.satisfied,
            detail=nested.detail,
            children=nested.children,
        )

    return explain_requirement_tree(program, explain_leaf=_explain_leaf)


class ProgramCertificateSkipReason(StrEnum):
    """Why generate_program_certificate didn't return a certificate."""

    NO_ACTIVE_ENROLLMENT = "no active enrollment in the program"
    REQUIREMENTS_NOT_MET = "program requirements are not met"
    CERTIFICATES_DISABLED = "certificates are disabled for this program"
    NO_CERTIFICATE_PAGE = (
        "the program has no live certificate page with a saved revision"
    )
    SAVE_FAILED = "the certificate could not be saved (see the logs)"


class ProgramCertificateResult(NamedTuple):
    """The outcome of generate_program_certificate_with_result."""

    certificate: ProgramCertificate | None
    created: bool
    skip_reason: ProgramCertificateSkipReason | None = None


def generate_program_certificate(user, program, force_create=False):  # noqa: FBT002
    """
    Create a program certificate if the user is enrolled in the program, has
    certificates or passing grades in enough of the program's courses to satisfy
    its requirement tree, and the program is set up to issue certificates
    (certificates enabled, with a live certificate page).

    The program enrollment's mode is not considered: it records whether the
    learner purchased the program, not whether they should get a certificate.

    Args:
        user (User): a Django user.
        program (programs.models.Program): program where the user is enrolled.
        force_create (bool): Default False, ignores the requirement of passing
                            the courses for the program certificate if True

    Returns:
        (ProgramCertificate or None, bool): A tuple containing a
        ProgramCertificate (or None if one was not found or created) paired
        with a boolean indicating whether the certificate was newly created.
    """
    certificate, created, _ = generate_program_certificate_with_result(
        user, program, force_create=force_create
    )
    return certificate, created


def generate_program_certificate_with_result(user, program, force_create=False):  # noqa: FBT002
    """
    Same as generate_program_certificate, but also says why no certificate was
    returned.

    Returns:
        ProgramCertificateResult: the certificate (or None), whether it was
        newly created, and a ProgramCertificateSkipReason when the certificate
        is None.
    """
    # Held from the eligibility check through the certificate write so a
    # concurrent revocation can't slip between them.
    with transaction.atomic():
        _lock_user_for_program_certificates(user)
        return _generate_program_certificate_locked(
            user, program, force_create=force_create
        )


def _generate_program_certificate_locked(user, program, force_create=False):  # noqa: FBT002, PLR0911
    """Body of generate_program_certificate_with_result; the caller holds the lock."""
    from hubspot_sync.task_helpers import sync_hubspot_user  # noqa: PLC0415

    if (
        not force_create
        and not program.enrollments.filter(user=user, active=True).exists()
    ):
        log.warning(
            "Skipping program certificate generation for %s in %s: no active enrollment",
            user,
            program,
        )
        return ProgramCertificateResult(
            None,
            created=False,
            skip_reason=ProgramCertificateSkipReason.NO_ACTIVE_ENROLLMENT,
        )

    existing_cert = ProgramCertificate.all_objects.filter(
        user=user, program=program
    ).first()
    if existing_cert:
        return ProgramCertificateResult(existing_cert, created=False)

    if not force_create and not _has_earned_program_cert(user, program):
        return ProgramCertificateResult(
            None,
            created=False,
            skip_reason=ProgramCertificateSkipReason.REQUIREMENTS_NOT_MET,
        )

    if program.certificates_disabled:
        log.warning(
            "Skipping program certificate creation for user=%s program=%s: "
            "certificates are disabled for this program",
            user.id,
            program.readable_id,
        )
        return ProgramCertificateResult(
            None,
            created=False,
            skip_reason=ProgramCertificateSkipReason.CERTIFICATES_DISABLED,
        )
    # get_certificate_page_revision() re-checks live status on every call
    # instead of trusting the Program.certificate_page cached_property, which
    # would go stale across a batch that reuses the same Program object for
    # many users (e.g. manage_program_certificates bulk mode).
    certificate_page_revision = program.get_certificate_page_revision()
    if not certificate_page_revision:
        # certificate_page_revision is non-nullable, so a certificate can
        # only be created once the certificate page has a saved revision to
        # point to - a live page alone isn't enough.
        log.warning(
            "Skipping program certificate creation for user=%s program=%s: "
            "no live, revisioned certificate page",
            user.id,
            program.readable_id,
        )
        return ProgramCertificateResult(
            None,
            created=False,
            skip_reason=ProgramCertificateSkipReason.NO_CERTIFICATE_PAGE,
        )

    # This also runs from a transaction.on_commit() callback (see
    # courses/signals.py), where an uncaught error would surface in whatever
    # request or task created the course run certificate - so handle it here,
    # as process_course_run_grade_certificate does.
    try:
        # Pass the revision checked above rather than letting save() look it
        # up again, so the check and the write can't disagree.
        program_cert, created = ProgramCertificate.all_objects.get_or_create(
            user=user,
            program=program,
            defaults={"certificate_page_revision": certificate_page_revision},
        )
    except IntegrityError:
        log.exception(
            "IntegrityError creating program certificate for user=%s program=%s",
            user.id,
            program.readable_id,
        )
        return ProgramCertificateResult(
            None, created=False, skip_reason=ProgramCertificateSkipReason.SAVE_FAILED
        )
    if created:
        log.info(
            "Program certificate for [%s] in program [%s] is created.",
            user.edx_username,
            program.title,
        )
        sync_hubspot_user(user)
        if not program_cert.verifiable_credential_id:
            create_verifiable_credential(program_cert)

    return ProgramCertificateResult(program_cert, created)


def _lock_user_for_program_certificates(user):
    """
    Take a row lock on the user so certificate issuance and revocation for one
    learner run one at a time. Must be called inside transaction.atomic().
    """
    # no_key: a plain FOR UPDATE also blocks the foreign-key check of any other
    # transaction inserting a row for this user (e.g. checkout creating a
    # program enrollment), which can deadlock with a write made under this lock.
    type(user).objects.select_for_update(no_key=True).filter(pk=user.pk).first()


def revoke_program_certificates_if_requirements_unmet(user, programs):
    """
    Revoke the user's program certificates for the given programs, and for every
    program that requires one of them, when the program requirements are no
    longer met (e.g. a course certificate was revoked).

    Takes the same per-learner lock as certificate issuance, and revokes all of
    the certificates in one transaction.

    Args:
        user (User): a Django user.
        programs (iterable of courses.models.Program): programs to re-check.

    Returns:
        list of ProgramCertificate: the certificates that were revoked.
    """
    program_ids = {program.id for program in programs}
    if not program_ids:
        return []
    program_ids |= set(
        itertools.chain.from_iterable(
            programs_requiring(program_id) for program_id in list(program_ids)
        )
    )
    revoked = []
    with transaction.atomic():
        _lock_user_for_program_certificates(user)
        # A parent can be affected by a prerequisite revoked later in the pass,
        # so repeat until a pass revokes nothing.
        changed = True
        while changed:
            changed = False
            certificates = ProgramCertificate.all_objects.filter(
                user=user, program_id__in=program_ids, is_revoked=False
            ).select_related("program")
            for certificate in certificates:
                if _has_earned_program_cert(user, certificate.program):
                    continue
                certificate.is_revoked = True
                certificate.save()
                log.info(
                    "Revoked program certificate for [%s] in program [%s]: requirements no longer met.",
                    user.edx_username,
                    certificate.program.title,
                )
                revoked.append(certificate)
                changed = True
    return revoked


class ProgramCompletionEnrollmentStatus(StrEnum):
    """
    Whether a learner should get a program enrollment because they completed
    the program without enrolling in it.
    """

    ELIGIBLE = "completed the program with no program enrollment"
    ENROLLMENT_EXISTS = "already has a program enrollment (active or inactive)"
    NOT_COMPLETE = "has not completed the program"
    PROGRAM_NOT_LIVE = "the program is not live"
    PROGRAM_B2B_ONLY = "the program is B2B only"
    CERTIFICATES_DISABLED = "certificates are disabled for this program"


def get_program_completion_enrollment_block(program):
    """
    Return why no learner gets a completion enrollment in the program (it isn't
    live, is B2B only, or has certificates disabled), or None if learners can.

    Args:
        program (courses.models.Program): the program to check.

    Returns:
        ProgramCompletionEnrollmentStatus | None
    """
    if not program.live:
        return ProgramCompletionEnrollmentStatus.PROGRAM_NOT_LIVE
    if program.b2b_only:
        return ProgramCompletionEnrollmentStatus.PROGRAM_B2B_ONLY
    if program.certificates_disabled:
        return ProgramCompletionEnrollmentStatus.CERTIFICATES_DISABLED
    return None


def get_program_completion_enrollment_status(user, program):
    """
    Say whether the learner should get an audit enrollment in the program
    because they completed it without enrolling.

    They should when the program is live, not B2B only and issues certificates,
    the learner has no enrollment row for it at all (an inactive one counts, so
    a learner who unenrolled stays unenrolled), and the learner has satisfied
    its requirement tree (_has_earned_program_cert, as certificate generation
    uses).

    Args:
        user (User): a Django user.
        program (courses.models.Program): the program to check.

    Returns:
        ProgramCompletionEnrollmentStatus: ELIGIBLE, or why not.
    """
    program_status = get_program_completion_enrollment_block(program)
    if program_status is not None:
        return program_status
    if ProgramEnrollment.all_objects.filter(user=user, program=program).exists():
        return ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
    if not _has_earned_program_cert(user, program):
        return ProgramCompletionEnrollmentStatus.NOT_COMPLETE
    return ProgramCompletionEnrollmentStatus.ELIGIBLE


def enroll_in_completed_program(user, program):
    """
    Give the learner an audit enrollment in the program if they completed it
    without enrolling (see get_program_completion_enrollment_status).

    An existing enrollment is never changed. The export compliance check is
    skipped: the learner passed it for the course runs that completed the
    program, and this runs inside grade sync.

    Args:
        user (User): a Django user.
        program (courses.models.Program): the program to check.

    Returns:
        ProgramCompletionEnrollmentStatus: ELIGIBLE when the enrollment was
        created, or why it wasn't.
    """
    # The lock serializes this with certificate issuance and revocation for the
    # learner, so two grade sync workers can't both see no enrollment and both
    # try to create one.
    with transaction.atomic():
        _lock_user_for_program_certificates(user)
        status = get_program_completion_enrollment_status(user, program)
        if status != ProgramCompletionEnrollmentStatus.ELIGIBLE:
            return status
        # Insert only. Not create_program_enrollments: when another transaction
        # (e.g. a program purchase) commits its enrollment after the check
        # above, that would rewrite the new row's mode to audit.
        enrollment, created = ProgramEnrollment.all_objects.get_or_create(
            user=user,
            program=program,
            defaults={"enrollment_mode": EDX_ENROLLMENT_AUDIT_MODE},
        )
        if not created:
            return ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
        enrollment.save_and_log(None)
        log.info(
            "Created audit program enrollment for user=%s program=%s: "
            "program completed without an enrollment",
            user.id,
            program.readable_id,
        )
    return status


def generate_program_certificates_on_completion(user, programs):
    """
    Issue program certificates for programs the learner may have just completed.

    A learner who completed a program without enrolling in it first gets an
    audit enrollment (enroll_in_completed_program). Then every program the
    learner has an active enrollment in gets generate_program_certificate.

    Each program is handled on its own, so one failure doesn't stop the rest:
    this runs from transaction.on_commit() callbacks inside grade sync. An
    enrollment created here is rolled back if its certificate fails to save. It
    is kept when the program can't issue one yet (no live certificate page):
    the nightly job issues it later.

    Args:
        user (User): a Django user.
        programs (iterable of courses.models.Program): programs to check.

    Returns:
        list of (ProgramCertificate or None, bool): generate_program_certificate's
        result for each program the learner is actively enrolled in.
    """
    results = []
    for program in programs:
        try:
            with transaction.atomic():
                status = enroll_in_completed_program(user, program)
                if not program.enrollments.filter(user=user, active=True).exists():
                    continue
                certificate, created, skip_reason = (
                    generate_program_certificate_with_result(user, program)
                )
                if (
                    status == ProgramCompletionEnrollmentStatus.ELIGIBLE
                    and skip_reason == ProgramCertificateSkipReason.SAVE_FAILED
                ):
                    # Roll the new enrollment back with the failed certificate
                    # write: left behind, it would make the next check skip
                    # this learner as already enrolled.
                    raise RuntimeError(skip_reason)  # noqa: TRY301
                results.append((certificate, created))
        except Exception:
            log.exception(
                "Failed to process program completion for user=%s program=%s",
                user.id,
                program.readable_id,
            )
    return results


def get_live_programs_requiring(programs):
    """
    Return the live programs that require any of the given programs, directly
    or through other required programs, excluding the given programs.

    Args:
        programs (iterable of courses.models.Program): the required programs.

    Returns:
        list of courses.models.Program
    """
    program_ids = {program.id for program in programs}
    ancestor_ids = set(
        itertools.chain.from_iterable(
            programs_requiring(program_id) for program_id in program_ids
        )
    )
    return list(
        Program.objects.filter(id__in=ancestor_ids - program_ids, live=True).order_by(
            "id"
        )
    )


def get_eligible_program_certificate_candidates():
    """
    Return a queryset of ProgramEnrollment rows that are eligible for a program
    certificate but do not yet have one.

    Filters applied:
    - Enrollment is active (any mode)
    - Program is live and has certificates enabled
    - The learner holds at least one unrevoked course run certificate, passing
      grade or program certificate. Nothing counts toward a program otherwise,
      and every enrollment is now a candidate regardless of mode, so this keeps
      the nightly job from evaluating learners who cannot qualify.
    - No existing ProgramCertificate (including revoked) for the same user+program pair

    The queryset is ordered by primary key for stable pk-windowed batching and
    annotated with `has_program_cert` for transparency.

    Returns:
        QuerySet[ProgramEnrollment]
    """
    existing_cert = ProgramCertificate.all_objects.filter(
        user_id=OuterRef("user_id"),
        program_id=OuterRef("program_id"),
    )

    has_progress = (
        Exists(
            CourseRunCertificate.objects.filter(
                user_id=OuterRef("user_id"), is_revoked=False
            )
        )
        | Exists(
            CourseRunGrade.objects.filter(user_id=OuterRef("user_id"), passed=True)
        )
        | Exists(
            ProgramCertificate.objects.filter(
                user_id=OuterRef("user_id"), is_revoked=False
            )
        )
    )

    return (
        ProgramEnrollment.objects.filter(
            program__live=True,
            program__certificates_disabled=False,
        )
        .filter(has_progress)
        .annotate(has_program_cert=Exists(existing_cert))
        .filter(has_program_cert=False)
        .select_related("user", "program")
        .prefetch_related(
            Prefetch(
                "program__all_requirements",
                queryset=ProgramRequirement.objects.select_related(
                    "course", "required_program"
                ),
            )
        )
        .order_by("id")
    )


def generate_missing_program_certificates(
    batch_size=500,
):
    """
    Reconciliation job that creates program certificates for every active,
    live-program enrollment that is missing one and has earned it.

    Processes candidates in pk-windowed batches so the full result set is never
    materialised in memory at once.  Each enrollment is handled independently so
    a single bad record does not abort the entire run.

    Args:
        batch_size (int): Number of enrollments to process per iteration.

    Returns:
        dict: Summary counters:
            - processed (int): total enrollments evaluated
            - created (int): certificates actually written
            - ineligible (int): enrollments that did not pass _has_earned_program_cert
            - failed (int): enrollments skipped due to an unexpected exception
    """
    stats = Counter()
    candidate_qs = get_eligible_program_certificate_candidates()
    last_id = 0
    while True:
        batch = list(candidate_qs.filter(id__gt=last_id)[:batch_size])
        if not batch:
            break

        batch_stats = Counter()
        for enrollment in batch:
            last_id = enrollment.id
            stats["processed"] += 1

            try:
                _, created = generate_program_certificate(
                    user=enrollment.user,
                    program=enrollment.program,
                    force_create=False,
                )
                if created:
                    stats["created"] += 1
                    batch_stats["created"] += 1
                else:
                    stats["ineligible"] += 1
                    batch_stats["ineligible"] += 1

            except Exception:
                stats["failed"] += 1
                batch_stats["failed"] += 1
                log.exception(
                    "Error processing program certificate for user=%s program=%s",
                    enrollment.user_id,
                    enrollment.program_id,
                )

        log.info(
            "generate_missing_program_certificates batch finished: "
            "last_id=%d batch_size=%d created=%d ineligible=%d failed=%d",
            last_id,
            len(batch),
            batch_stats["created"],
            batch_stats["ineligible"],
            batch_stats["failed"],
        )

    log.info(
        "generate_missing_program_certificates complete: processed=%d "
        "created=%d ineligible=%d failed=%d",
        stats["processed"],
        stats["created"],
        stats["ineligible"],
        stats["failed"],
    )

    return stats


def manage_program_certificate_access(user, program, revoke_state):
    """
    Revokes/Un-Revokes a program certificate.

    Args:
        user (User): a Django user.
        program (Program): A Program model object.
        revoke_state (bool): A flag representing True(Revoke), False(Un-Revoke)

    Returns:
        bool: A boolean representing the revoke/unrevoke success
    """

    try:
        program_certificate = ProgramCertificate.all_objects.get(
            user=user, program=program
        )
    except ProgramCertificate.DoesNotExist:
        log.warning(
            "Program certificate for user: %s and program: %s does not exist.",
            user.edx_username,
            program.readable_id,
        )
        return False

    program_certificate.is_revoked = revoke_state
    program_certificate.save()

    return True


def partner_schools_for_program(program):
    """
    Return the pathway schools a learner may share this program's record with.

    While ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS is off this returns every active
    school, which is the pre-12321 behavior. Once the flag is on, only schools
    assigned to this program are returned.

    `.distinct()` is required: a school with more than one recipient row for the
    program joins once per row and would otherwise be listed twice.

    Args:
        program (Program): the program whose record is being shared

    Returns:
        QuerySet of PartnerSchool
    """
    schools = PartnerSchool.objects.all()

    if is_enabled(features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS):
        schools = schools.filter(programs=program).distinct()

    return schools


def resolve_courseware_object_from_id(
    courseware_id: str,
) -> Program | Course | CourseRun | None:
    """
    Resolves a courseware_id to a CourseRun, Course, or Program.

    Args:
        courseware_id (str): The courseware_id to resolve.

    Returns:
        CourseRun | Course | Program | None: The resolved object or None if not found.
    """
    if is_program_text_id(courseware_id):
        return Program.objects.filter(readable_id=courseware_id).first()
    return (
        CourseRun.objects.filter(courseware_id=courseware_id).first()
        or Course.objects.filter(readable_id=courseware_id).first()
    )


def generate_openedx_course_url(course_key: str) -> str:
    """
    Generate a valid edX course URL for the given course key.

    Configuration Settings:
    - OPENEDX_COURSE_BASE_URL: the base URL to use
    - OPENEDX_COURSE_BASE_URL_SUFFIX: optional suffix to append to the URL
    Args:
    - course_key (str): the course key (course-v1:MITxT+1234x+1T2099) to use
    Returns:
    - str, the generated URL
    """

    parsed_base = urlparse(settings.OPENEDX_COURSE_BASE_URL)
    suffix = (
        "/" + settings.OPENEDX_COURSE_BASE_URL_SUFFIX.lstrip().lstrip("/")
        if settings.OPENEDX_COURSE_BASE_URL_SUFFIX
        else ""
    )
    new_path = f"{parsed_base[2]}{course_key}{suffix}"

    return parsed_base._replace(path=new_path).geturl()


def import_courserun_from_edx(  # noqa: C901, PLR0913
    course_key: str,
    *,
    live: bool = False,
    use_specific_course: str | None = None,
    departments: list[Department | str] | None = None,
    create_depts: bool = False,
    block_countries: list[str] | None = None,
    price: Decimal | None = None,
    create_cms_page: bool = False,
    publish_cms_page: bool = False,
    include_in_learn_catalog: bool = False,
    ingest_content_files_for_ai: bool = False,
    is_source_run: bool = False,
    language: str = "en",
    is_primary_language: bool = False,
    variant_length: str = "",
    variant_industry: str = "",
):
    """
    Import a course run from edX.

    This checks for the course run in edX, and imports it if it exists. If
    necessary, it creates:
    - The underlying Course object
    - Any necessary Departments (if the flag for this is set)
    - A Product (if a price is set)
    - A CMS page (if the flag is set; will publish if the flag is set)

    It will also add the blocked countries for the course if those are set.

    If the course does need to be created, departments must be supplied. The
    function will throw an AttributeError if there aren't any. An empty list can
    be supplied if the course exists.

    A specific course can be specified. This is to cover cases where the run you
    may want to import doesn't technically "live" under the course that is
    specified in its key. (This happens with B2B/UAI courses - the course will
    be in the UAI_SOURCE org, but the runs all use an org that matches up with
    the contract on the MITx Online side. E.g. course-v1:UAI_SOURCE+UAI.0 is the
    root course for course-v1:UAI_MIT+UAI.0+2025_C999.)

    If the specified course run exists, then this won't do anything. There are
    separate processes to update an existing run from edX data.

    This will not add the course to any programs - you can do that later.

    Args:
    - course_key (str): The readable ID of the course run to import.
    - live (bool): Make the new course run live, and the course if one is created.
    - use_specific_course (str|None): Readable ID of a specific course to use as the base course.
    - departments (list[Department | str] | None): Departments to add to the new course. Only required if creating a new course.
    - create_depts (bool): Create departments.
    - block_countries (list[str] | None): Country codes to add to the block list for the course.
    - price (Decimal | None): Price for the course product, if any. If no price is set, a product won't be created.
    - create_cms_page (bool): Create a CMS page for the course. Only applies if a course is being created.
    - publish_cms_page (bool): Publish the new CMS page. Only takes effect if creating a CMS page.
    - include_in_learn_catalog (bool): Set the "include_in_learn_catalog" flag on the new page.
    - ingest_content_files_for_ai (bool): Set the "ingest_content_files_for_ai" flag on the new page.
    - is_source_run (bool): Set the "is_source_run" flag on the course run to designate it as a B2B source course.
    - language (str): The language to set the imported run to. Defaults to "en".
    - is_primary_language (bool): Whether or not this is the primary run for this language. Defaults False.
    - variant_length (str): One of the length codes. Defaults to empty string (Full).
    - variant_industry (str): One of the industry focus codes. Defaults to empty string (Original).
    Returns:
    tuple of (CourseRun, CoursePage|None, Product|None) - relevant objects for the imported run
    """

    if CourseRun.all_objects.filter(courseware_id=course_key).exists():
        return False

    processed_course_key = CourseKey.from_string(course_key)

    edx_course_detail = get_edx_api_course_detail_client()

    edx_course_run = edx_course_detail.get_detail(
        course_id=course_key,
        username=settings.OPENEDX_SERVICE_WORKER_USERNAME,
    )

    processed_run_key = CourseKey.from_string(edx_course_run.course_id)

    if use_specific_course:
        root_course = Course.objects.get(readable_id=use_specific_course)
    else:
        # edX doesn't have the concept of a "Course", so there's not an opaque
        # key type for it.
        root_course_id = (
            f"course-v1:{processed_course_key.org}+{processed_course_key.course}"
        )
        root_course = Course.objects.filter(readable_id=root_course_id).first()

        if not root_course:
            # Allow creating a course without departments
            root_course = Course.objects.create(
                readable_id=root_course_id,
                title=edx_course_run.name,
                live=live,
            )

            if departments:
                dept = None
                for department in departments:
                    if isinstance(department, str) and create_depts:
                        dept, _ = Department.objects.get_or_create(name=department)
                        dept.save()
                    elif isinstance(department, Department):
                        dept = department
                    if dept:
                        root_course.departments.add(dept.id)

    new_run = CourseRun.all_objects.create(
        course=root_course,
        run_tag=processed_run_key.run,
        courseware_id=edx_course_run.course_id,
        start_date=edx_course_run.start,
        end_date=edx_course_run.end,
        enrollment_start=edx_course_run.enrollment_start,
        enrollment_end=edx_course_run.enrollment_end,
        title=edx_course_run.name,
        live=live,
        is_self_paced=edx_course_run.is_self_paced(),
        is_source_run=is_source_run,
        language=language,
        is_primary_language=is_primary_language,
        variant_industry=variant_industry,
        variant_length=variant_length,
    )

    pull_course_modes(new_run)

    course_page = None
    if create_cms_page and not use_specific_course:
        course_page = create_default_courseware_page(
            courseware=new_run.course,
            live=publish_cms_page,
            ingest_content_files_for_ai=ingest_content_files_for_ai,
            include_in_learn_catalog=include_in_learn_catalog,
        )

    course_product = None
    if price:
        content_type = ContentType.objects.get_for_model(CourseRun)
        with reversion.create_revision():
            course_product, _ = Product.objects.update_or_create(
                content_type=content_type,
                object_id=new_run.id,
                defaults={
                    "price": Decimal(price),
                    "description": new_run.courseware_id,
                    "is_active": True,
                },
            )

            course_product.save()

    if block_countries:
        for block_country in block_countries:
            country_code = countries.by_name(block_country)
            if not country_code:
                country_name = countries.countries.get(block_country, None)
                country_code = block_country if country_name else None
            else:
                country_name = block_country

            if country_code:
                BlockedCountry.objects.get_or_create(
                    course=new_run.course, country=country_code
                )

    return (new_run, course_page, course_product)


ACHIEVEMENT_TYPE_MAP = {
    "course_run": "Course",
    "program": "Program",
}


def get_verifiable_credentials_payload(
    certificate: CourseRunCertificate | ProgramCertificate,
    certificate_page: CertificatePage,
) -> dict:
    # TODO: We could optimize these queries #noqa: TD002, TD003, FIX002
    # It's not a massive priority though, as we have a total of 20k certs in prod as of 12/25

    if isinstance(certificate, CourseRunCertificate):
        cert_type = "course_run"
        course_run = certificate.course_run
        course = course_run.course
        course_page = course.course_page

        course_url_id = course.readable_id
        url = get_learn_product_url("courses", course_url_id)
        certificate_name = certificate.course_run.title
        activity_start_date = CourseRunEnrollment.all_objects.get(
            user_id=certificate.user_id, run=course_run
        ).created_on.strftime("%Y-%m-%dT%H:%M:%SZ")
        achievement_image_url = (
            get_thumbnail_url(course_page)
            if course_page and course_page.feature_image
            else ""
        )

    elif isinstance(certificate, ProgramCertificate):
        cert_type = "program"
        program = certificate.program
        program_page = program.program_page
        url = get_learn_product_url("programs", program.readable_id)
        certificate_name = (
            certificate_page.product_name or ""
        ).strip() or certificate.program.title
        activity_start_date = ProgramEnrollment.all_objects.get(
            user_id=certificate.user_id, program=program
        ).created_on.strftime("%Y-%m-%dT%H:%M:%SZ")
        achievement_image_url = (
            get_thumbnail_url(program_page)
            if program_page and program_page.feature_image
            else ""
        )
    else:
        raise InvalidCertificateError

    narrative = certificate_page.verifiable_credential_criteria
    cert_page_description = ""

    if is_enabled(features.ENABLE_CREDENTIAL_METADATA_AUTHORING):
        cert_page_description = certificate_page.verifiable_credential_description

    achievement_type = ACHIEVEMENT_TYPE_MAP[cert_type]
    user_name = certificate.user.name
    valid_from = (
        certificate.issue_date.strftime("%Y-%m-%dT%H:%M:%SZ")
        if certificate.issue_date
        else certificate.created_on.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    activity_end_date = valid_from
    payload = {
        "@context": [
            "https://www.w3.org/ns/credentials/v2",
            "https://purl.imsglobal.org/spec/ob/v3p0/context-3.0.3.json",
            "https://w3id.org/security/suites/ed25519-2020/v1",
        ],
        "id": f"urn:uuid:{certificate.uuid}",
        "type": ["VerifiableCredential", "OpenBadgeCredential"],
        "issuer": {
            "id": f"did:key:{settings.VERIFIABLE_CREDENTIAL_DID}",
            "type": ["Profile"],
            "name": "MIT Learn",
            "image": {
                "id": "https://learn.mit.edu/images/mit-red.png",
                "type": "Image",
                "caption": "MIT Learn logo",
            },
        },
        "validFrom": valid_from,
        "credentialSubject": {
            "type": ["AchievementSubject"],
            "activityStartDate": activity_start_date,
            "activityEndDate": activity_end_date,
            "identifier": [
                {
                    "type": "IdentityObject",
                    "identityHash": user_name,
                    "identityType": "name",
                    "hashed": False,
                    "salt": "not-used",
                }
            ],
            "achievement": {
                # The ID is supposed to be an unambiguous URI corresponding to the course or program.
                # For now, we will just use the URL if we have it, but we need to figure out the proper way to do this
                # before we release anything
                "id": url or f"urn:uuid:{certificate.uuid}",
                "achievementType": achievement_type,
                "type": ["Achievement"],
                "criteria": {
                    # The `verifiable_credential_criteria` field of the certificate page
                    "narrative": narrative
                },
                "description": cert_page_description
                or f"The learner has successfully completed all modules and earned a {achievement_type} Certificate in {certificate_name}.",
                "name": certificate_name,
            },
        },
    }
    if achievement_image_url:
        payload["credentialSubject"]["achievement"]["image"] = {
            "id": achievement_image_url,
            "type": "Image",
            "caption": "MIT Learn Certificate logo",
        }
    return payload


def request_verifiable_credential(payload) -> dict:
    headers = {
        "content-type": "application/json",
        "Authorization": f"Bearer {settings.VERIFIABLE_CREDENTIAL_BEARER_TOKEN}",
    }
    resp = requests.post(
        settings.VERIFIABLE_CREDENTIAL_SIGNER_URL,
        json=payload,
        headers=headers,
        timeout=10,
    )
    resp.raise_for_status()

    # Save the returned value as BaseCertificate.verifiable_credential
    return resp.json()


def should_provision_verifiable_credential(
    certificate_page: CertificatePage | None,
) -> bool:
    if not certificate_page:
        return False

    return (
        certificate_page.should_provision_verifiable_credential
        and certificate_page.verifiable_credential_criteria
    )


def get_certificate_page(
    certificate: CourseRunCertificate | ProgramCertificate,
) -> CertificatePage | None:
    from cms.models import CertificatePage  # noqa: PLC0415

    certificate_page = None
    if certificate.certificate_page_revision:
        certificate_page = CertificatePage.objects.filter(
            pk=int(certificate.certificate_page_revision.object_id),
        ).first()
    return certificate_page


def create_verifiable_credential(
    certificate: ProgramCertificate | CourseRunCertificate,
    *,
    raise_on_error=False,
    replace_existing=False,
) -> VerifiableCredential | None:
    """
    Create a verifiable credential for the given course run or program certificate.

    Args:
        certificate (CourseRunCertificate | ProgramCertificate): The certificate for which to create the verifiable credential.
        raise_on_error (bool): If True, will re-raise any exceptions encountered during VC creation.
        replace_existing (bool): If True, replace the certificate's existing verifiable credential. The new
            credential is signed first, and the old one is only deleted in the same transaction that saves the
            new one, so a failure leaves the existing credential in place.

    Returns:
        VerifiableCredential | None: The new credential, or None if nothing was created (the certificate page
        isn't eligible, or an error was logged and not re-raised).
    """

    try:
        # We always look at the most recent certificate page revision for content and whether or not to provision
        # You can imagine that if we used the linked revision, if the certificate page was in a bad state
        # when the certificate was issued, we could never backfill the VC even if we fixed it later.
        certificate_page = get_certificate_page(certificate)

        if not should_provision_verifiable_credential(certificate_page):
            return None
        payload = get_verifiable_credentials_payload(certificate, certificate_page)

        # Call the signing service to create the new credential
        credential = request_verifiable_credential(payload)

        with transaction.atomic():
            if replace_existing and certificate.verifiable_credential_id:
                # The credential's uuid is its primary key and comes from the certificate uuid, so the old
                # row has to be deleted before the new one is created.
                VerifiableCredential.objects.filter(
                    pk=certificate.verifiable_credential_id
                ).delete()
            verifiable_credential = VerifiableCredential.objects.create(
                uuid=credential["id"], credential_data=credential
            )
            certificate.verifiable_credential = verifiable_credential
            certificate.save()
    except Exception:
        # We don't want to block certificate creation if VC creation fails, so we swallow and log all errors to sentry
        # We can revisit this later once we've ironed out some of the intended behavior around the json payload
        log.exception(
            "Error creating verifiable credential for certificate %s",
            certificate.uuid,
        )
        if raise_on_error:
            raise
        return None
    return verifiable_credential


def summarize_verifiable_credential_certificate_statuses(
    *, return_objects=False, ids=None
):
    from cms.models import CertificatePage  # noqa: PLC0415

    certificate_pages = CertificatePage.objects.all()
    if ids is not None:
        certificate_pages = certificate_pages.filter(id__in=ids)
    certificate_pages_by_status = defaultdict(list)
    for page in certificate_pages:
        is_enabled = page.should_provision_verifiable_credential
        verifiable_credential_criteria = page.verifiable_credential_criteria
        page_return_value = page if return_objects else f"{page.title} - {page.id}"
        if should_provision_verifiable_credential(page):
            certificate_pages_by_status[VERIFIABLE_CREDENTIAL_STATUS_ENABLED].append(
                page_return_value
            )
        elif is_enabled and not verifiable_credential_criteria:
            certificate_pages_by_status[
                VERIFIABLE_CREDENTIAL_STATUS_NO_CRITERIA
            ].append(page_return_value)
        elif not is_enabled and verifiable_credential_criteria:
            certificate_pages_by_status[VERIFIABLE_CREDENTIAL_STATUS_DISABLED].append(
                page_return_value
            )
        elif not is_enabled and not verifiable_credential_criteria:
            certificate_pages_by_status[
                VERIFIABLE_CREDENTIAL_STATUS_DISABLED_NO_CRITERIA
            ].append(page_return_value)

    return certificate_pages_by_status


def rerun_course_run(  # noqa: PLR0913
    base_run: CourseRun,
    run_tag: str,
    *,
    courseware_id: str | None = None,
    organization: str | None = None,
    title: str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    enrollment_start: datetime | None = None,
    enrollment_end: datetime | None = None,
    is_self_paced: bool | None = None,
    live: bool | None = None,
    enrollment_modes: list[EnrollmentMode] | None = None,
    skip_edx: bool = False,
    upgrade_deadline: datetime | None = None,
) -> CourseRun:
    """
    Re-run an existing course run.

    Takes the specified base run and re-runs it in edX with the specified run tag.
    The resulting run must not exist in edX.

    By default, the created run will share all the same parameters as the base
    run, other than the run tag and the upgrade deadline. The base run's deadline
    belongs to an earlier session, so the new run only gets one if it's passed in.

    When specifying start and end dates, be aware that course start and end must
    be set to set enrollment start and end, and the enrollment start and end dates
    must be before or equal to the course start and end dates respectively.

    The organization option has nothing to do with B2B organizations. This is the
    first part of the courseware ID after the `course-v1:` part.

    Specifying a custom courseware ID will override the run tag and organization
    settings passed in.

    Args:
    - base_run (CourseRun): the course to re-run
    - run_tag (str): the new run tag to use
    Keyword Args:
    - courseware_id (str): new courseware/readable ID to use
    - organization (str): new organization to use
    - title (str): new course title
    - start_date (DateTime): course start date
    - end_date (DateTime): course end date
    - enrollment_start (DateTime): enrollment start date
    - enrollment_end (DateTime): enrollment end date
    - is_self_paced (bool): course is self-paced
    - live (bool): course is live (in MITx Online)
    - enrollment_modes (list[EnrollmentMode]): modes to add to the new run
    - skip_edx (bool): skip cloning the course run in edX (default False)
    - upgrade_deadline (DateTime): upgrade deadline; also set on the verified mode
      when it's created in edX
    Returns:
    - CourseRun, the created run
    """

    if courseware_id:
        target_run_id = courseware_id
    else:
        base_key = CourseKey.from_string(base_run.courseware_id)

        base_key = base_key.replace(run=run_tag)
        if organization:
            base_key = base_key.replace(org=organization)

        target_run_id = str(base_key)

    with transaction.atomic():
        new_run = CourseRun.objects.create(
            course=base_run.course,
            title=title if title else base_run.title,
            courseware_id=target_run_id,
            run_tag=run_tag,
            start_date=start_date if start_date else base_run.start_date,
            end_date=end_date if end_date else base_run.end_date,
            enrollment_start=enrollment_start
            if enrollment_start
            else base_run.enrollment_start,
            enrollment_end=enrollment_end
            if enrollment_end
            else base_run.enrollment_end,
            is_self_paced=is_self_paced
            if is_self_paced is not None
            else base_run.is_self_paced,
            live=live if live is not None else base_run.live,
            upgrade_deadline=upgrade_deadline,
        )

        for mode in (
            enrollment_modes if enrollment_modes else base_run.enrollment_modes.all()
        ):
            new_run.enrollment_modes.add(mode)

        if not skip_edx:
            process_course_run_clone(new_run, base_run.courseware_id)

    return new_run
