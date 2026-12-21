"""
Backfill $0 orders for verified course run enrollments from program purchases.

Before #4155, buying a program upgraded the learner's audit run enrollments
with no order behind them. This finds verified run enrollments with no
fulfilled order, for learners who hold a fulfilled purchase of a program that
includes the run's course, and gives each one the same fulfilled $0 order that
redeems the program's internal discount that a new upgrade now gets.

Only the order is created. The learner's existing enrollment is left as it is:
no edX call, no enrollment email, and no country-block or export-compliance
check, since the learner was already enrolled and verified.

Only a program that directly includes the run's course is matched, because that
is all the pre-#4155 upgrade covered (and what the order helper accepts), so
runs reached through a nested program are not backfilled. Enrollments tied to a
B2B contract are skipped. Runs with no active product
can't be ordered and are reported as failures, and the command exits non-zero
if any order failed. Each funding order and enrollment is locked and rechecked before its order is
made, so overlapping runs don't create duplicate orders. Without --commit this
only reports what it would do.
"""

import logging
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef

from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.models import (
    CourseRunEnrollment,
    PaidCourseRun,
    PaidProgram,
    ProgramEnrollment,
)
from ecommerce.api import create_verified_program_course_run_order
from ecommerce.models import Order, OrderStatus
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE

log = logging.getLogger(__name__)


def _create_order_if_still_unordered(enrollment, program):
    """
    Create the order for an enrollment, unless it no longer needs one.

    The scan that found the enrollment is only candidate discovery. In the
    transaction that creates the order, this locks a still-fulfilled order
    that funds the program (the same row a program refund locks) and then the
    enrollment row, and rechecks. An overlapping run that got there first, or a
    program refund that got there first, makes this one skip.

    Returns:
        bool: True if an order was created, False if it was skipped
    """
    with transaction.atomic():
        funded = (
            Order.objects.select_for_update()
            .filter(
                paid_programs__user_id=enrollment.user_id,
                paid_programs__program=program,
                state=OrderStatus.FULFILLED,
            )
            .exists()
        )
        if not funded:
            return False

        still_eligible = (
            CourseRunEnrollment.objects.select_for_update()
            .filter(
                pk=enrollment.pk,
                enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
                active=True,
                b2b_contract__isnull=True,
            )
            .exists()
        )
        if (
            not still_eligible
            or PaidCourseRun.fulfilled_for(
                enrollment.user_id, enrollment.run_id
            ).exists()
        ):
            return False
        create_verified_program_course_run_order(
            enrollment.user, enrollment.run, program, order_only=True
        )
    return True


def get_unordered_program_run_enrollments():
    """
    Return (enrollment, program) pairs for verified run enrollments that came
    from a program purchase but have no fulfilled order.

    Returns:
        list of (CourseRunEnrollment, Program)
    """
    fulfilled_run_order = PaidCourseRun.fulfilled_for(
        OuterRef("user_id"), OuterRef("run_id")
    )

    enrollments = (
        CourseRunEnrollment.objects.filter(
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
            b2b_contract__isnull=True,
        )
        .exclude(Exists(fulfilled_run_order))
        .select_related("user", "run__course")
        .order_by("id")
    )

    paid_programs = {}
    for paid in (
        PaidProgram.objects.filter(order__state=OrderStatus.FULFILLED)
        .select_related("program")
        .order_by("id")
    ):
        paid_programs.setdefault(paid.user_id, []).append(paid.program)

    pairs = []
    for enrollment in enrollments.filter(user_id__in=paid_programs.keys()):
        for program in paid_programs[enrollment.user_id]:
            if (
                program.courses_qset.filter(courseruns=enrollment.run).exists()
                and ProgramEnrollment.objects.filter(
                    user_id=enrollment.user_id,
                    program=program,
                    enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
                    active=True,
                ).exists()
            ):
                pairs.append((enrollment, program))
                break
    return pairs


class Command(BaseCommand):
    """Backfill $0 orders for verified course run enrollments from program purchases."""

    help = __doc__

    def add_arguments(self, parser):
        """Add the --commit argument."""
        parser.add_argument(
            "--commit",
            action="store_true",
            help="Create the orders. Without this, only report what would be done.",
        )
        super().add_arguments(parser)

    def handle(self, *args, **options):  # noqa: ARG002
        """Create a $0 program order for each unordered enrollment."""
        commit = options["commit"]
        pairs = get_unordered_program_run_enrollments()

        results = Counter()
        for enrollment, program in pairs:
            label = (
                f"enrollment={enrollment.id} user={enrollment.user_id} "
                f"run={enrollment.run.courseware_id} program={program.readable_id}"
            )
            if not commit:
                self.stdout.write(f"Would create order: {label}")
                continue
            try:
                created = _create_order_if_still_unordered(enrollment, program)
            except Exception:
                log.exception("Could not create order: %s", label)
                self.stderr.write(f"Failed: {label}")
                results["failed"] += 1
            else:
                if created:
                    self.stdout.write(f"Created order: {label}")
                    results["created"] += 1
                else:
                    self.stdout.write(f"Skipped, no longer needs an order: {label}")
                    results["skipped"] += 1

        if commit:
            summary = (
                f"Created {results['created']} orders, "
                f"{results['skipped']} skipped, {results['failed']} failed."
            )
            if results["failed"]:
                self.stdout.write(summary)
                msg = f"{results['failed']} orders could not be created."
                raise CommandError(msg)
            self.stdout.write(self.style.SUCCESS(summary))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"{len(pairs)} enrollments need orders. Re-run with --commit."
                )
            )
