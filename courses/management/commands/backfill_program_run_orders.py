"""
Backfill $0 orders for verified course run enrollments from program purchases.

Before #4155, buying a program upgraded the learner's audit run enrollments
with no order behind them. This finds verified run enrollments with no
fulfilled order, for learners who hold a fulfilled purchase of a program that
includes the run's course, and gives each one the same fulfilled $0 order that
redeems the program's internal discount that a new upgrade now gets.

Enrollments tied to a B2B contract are skipped. Runs with no active product
can't be ordered and are reported as failures. Without --commit this only
reports what it would do.
"""

import logging
from collections import Counter

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.models import (
    CourseRunEnrollment,
    PaidCourseRun,
    PaidProgram,
    ProgramEnrollment,
)
from ecommerce.api import create_verified_program_course_run_order
from ecommerce.models import OrderStatus
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE

log = logging.getLogger(__name__)


def get_unordered_program_run_enrollments():
    """
    Return (enrollment, program) pairs for verified run enrollments that came
    from a program purchase but have no fulfilled order.

    Returns:
        list of (CourseRunEnrollment, Program)
    """
    fulfilled_run_order = PaidCourseRun.objects.filter(
        user_id=OuterRef("user_id"),
        course_run_id=OuterRef("run_id"),
        order__state=OrderStatus.FULFILLED,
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
                create_verified_program_course_run_order(
                    enrollment.user, enrollment.run, program
                )
            except Exception:
                log.exception("Could not create order: %s", label)
                self.stderr.write(f"Failed: {label}")
                results["failed"] += 1
            else:
                self.stdout.write(f"Created order: {label}")
                results["created"] += 1

        if commit:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Created {results['created']} orders, {results['failed']} failed."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"{len(pairs)} enrollments need orders. Re-run with --commit."
                )
            )
