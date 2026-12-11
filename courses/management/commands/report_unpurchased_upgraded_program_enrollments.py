"""
Report upgraded program enrollments with no purchase or B2B contract behind them.

An upgraded program enrollment entitles the learner to verified course run
enrollments in the program. Before hq#14063 the nightly auto-upgrade task also
upgraded learners who had collected enough verified run enrollments on their
own, and the 0115 migration carried those over as upgraded. This lists them so
they can be reviewed; it changes nothing.

An enrollment counts as backed when the learner has a fulfilled order for the
program or for any program above it in the requirements tree (PaidProgram), the
enrollment is tied to a B2B contract, or the learner belongs to a B2B contract
that includes the program. The ancestor case covers nested programs: enrolling
in a run through one upgrades the nested program's enrollment, and that
enrollment can in turn upgrade a program nested under it, but only the
purchased program at the top gets a PaidProgram.
"""

import csv
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from b2b.models import UserB2BContract
from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.models import (
    PaidProgram,
    ProgramCertificate,
    ProgramEnrollment,
    ProgramRequirement,
    ProgramRequirementNodeType,
)
from ecommerce.models import OrderStatus


def _program_ancestors():
    """
    Return {program_id: ids of every program above it in the requirements tree}.
    """
    parents = defaultdict(set)
    for parent_id, child_id in ProgramRequirement.objects.filter(
        node_type=ProgramRequirementNodeType.PROGRAM,
        required_program__isnull=False,
    ).values_list("program_id", "required_program_id"):
        parents[child_id].add(parent_id)

    ancestors = {}
    for program_id in parents:
        seen = set()
        stack = list(parents[program_id])
        while stack:
            parent_id = stack.pop()
            if parent_id not in seen:
                seen.add(parent_id)
                stack.extend(parents.get(parent_id, ()))
        ancestors[program_id] = seen
    return ancestors


def get_unpurchased_upgraded_program_enrollments():
    """
    Return upgraded program enrollments with no purchase or B2B contract behind them.

    Returns:
        QuerySet[ProgramEnrollment]: annotated with has_program_cert
    """
    fulfilled_paid_programs = PaidProgram.objects.filter(
        order__state=OrderStatus.FULFILLED
    )
    paid_program = fulfilled_paid_programs.filter(
        user_id=OuterRef("user_id"), program_id=OuterRef("program_id")
    )
    contract_with_program = UserB2BContract.objects.filter(
        user_id=OuterRef("user_id"),
        contract_page__contract_programs__program_id=OuterRef("program_id"),
    )
    program_cert = ProgramCertificate.all_objects.filter(
        user_id=OuterRef("user_id"),
        program_id=OuterRef("program_id"),
        is_revoked=False,
    )

    candidates = (
        ProgramEnrollment.all_objects.filter(
            enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
            b2b_contract__isnull=True,
        )
        .exclude(Exists(paid_program))
        .exclude(Exists(contract_with_program))
    )

    # A purchase of any ancestor program backs the enrollment. The tree can be
    # several levels deep, so walk it here rather than in the query.
    ancestors = _program_ancestors()
    candidate_rows = [
        (enrollment_id, user_id, program_id)
        for enrollment_id, user_id, program_id in candidates.values_list(
            "id", "user_id", "program_id"
        )
        if ancestors.get(program_id)
    ]
    paid_by_user = defaultdict(set)
    for user_id, program_id in fulfilled_paid_programs.filter(
        user_id__in={user_id for _, user_id, _ in candidate_rows}
    ).values_list("user_id", "program_id"):
        paid_by_user[user_id].add(program_id)
    ancestor_backed_ids = [
        enrollment_id
        for enrollment_id, user_id, program_id in candidate_rows
        if ancestors[program_id] & paid_by_user[user_id]
    ]

    return (
        candidates.exclude(id__in=ancestor_backed_ids)
        .annotate(has_program_cert=Exists(program_cert))
        .select_related("program")
        .order_by("program__readable_id", "id")
    )


class Command(BaseCommand):
    """Report upgraded program enrollments with no purchase or B2B contract behind them."""

    help = __doc__

    def add_arguments(self, parser):
        """Add the --list argument."""
        parser.add_argument(
            "--list",
            action="store_true",
            help="Also print one CSV row per enrollment (ids only, no learner PII).",
        )
        super().add_arguments(parser)

    def handle(self, *args, **options):  # noqa: ARG002
        """Print per-program counts, and optionally the enrollments themselves."""
        enrollments = get_unpurchased_upgraded_program_enrollments()

        per_program = Counter()
        writer = None
        if options["list"]:
            writer = csv.writer(self.stdout)
            writer.writerow(
                [
                    "enrollment_id",
                    "user_id",
                    "program",
                    "active",
                    "created_on",
                    "has_program_cert",
                ]
            )

        for enrollment in enrollments.iterator():
            per_program[enrollment.program.readable_id] += 1
            if writer:
                writer.writerow(
                    [
                        enrollment.id,
                        enrollment.user_id,
                        enrollment.program.readable_id,
                        enrollment.active,
                        enrollment.created_on.isoformat(),
                        enrollment.has_program_cert,
                    ]
                )

        self.stdout.write("")
        for readable_id, count in sorted(per_program.items()):
            self.stdout.write(f"{readable_id}: {count}")
        self.stdout.write(
            self.style.SUCCESS(
                f"{sum(per_program.values())} upgraded program enrollments "
                f"across {len(per_program)} programs have no purchase or "
                "B2B contract behind them."
            )
        )
