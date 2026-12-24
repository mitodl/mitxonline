"""
Give learners who completed a program without enrolling in it an audit program
enrollment and the program certificate.

This is the backfill for the check that runs when a course certificate is
created (courses.api.enroll_in_completed_program). It reaches learners that
check never saw, such as those whose certificates were imported from edX.org,
and applies the same rule.

1. Report what would change for a program, writing nothing
./manage.py create_completed_program_enrollments --program=<program_readable_id> --dry-run

2. Enroll and certify every learner who completed a program
./manage.py create_completed_program_enrollments --program=<program_readable_id>

3. Check every program a learner has progress in
./manage.py create_completed_program_enrollments --user=<id, email or username>

--user and --program can each be given more than once, and together. At least
one is required.

Issuing a certificate also checks the programs that require that program, as
it does in normal operation, so a learner can be enrolled in a program outside
--program. --dry-run can't see those: it reports such a program as not complete.
"""

from collections import Counter

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from mitol.common.utils.datetime import now_in_utc

from courses.api import (
    ProgramCompletionEnrollmentStatus,
    enroll_in_completed_program,
    generate_program_certificate_with_result,
    get_live_programs_requiring,
    get_program_completion_enrollment_block,
    get_program_completion_enrollment_status,
)
from courses.models import (
    Course,
    CourseRunCertificate,
    CourseRunGrade,
    Program,
    ProgramEnrollment,
)
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE
from users.api import fetch_user

User = get_user_model()

RESULT_WOULD_ENROLL = "would get an enrollment and a certificate"
RESULT_ENROLLED_CERTIFIED = "enrolled, certificate created"
RESULT_ENROLLED_HAS_CERTIFICATE = "enrolled, already had a certificate"
RESULT_ENROLLED_NO_CERTIFICATE = "enrolled, no certificate"
RESULT_ENROLLED_BY_CASCADE = (
    "enrolled after a required program's certificate was issued"
)
RESULT_ERROR = "failed"


def _passed_courses(user=None):
    """
    Return the courses with an unrevoked certificate, or a passing grade in a
    run that doesn't offer the verified mode - what can count toward a
    program certificate - for the user, or for anyone.
    """
    certificates = CourseRunCertificate.all_objects.filter(is_revoked=False)
    grades = CourseRunGrade.objects.filter(passed=True).exclude(
        course_run__enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
    )
    if user is not None:
        certificates = certificates.filter(user=user)
        grades = grades.filter(user=user)
    return Course.objects.filter(
        id__in=certificates.values("course_run__course_id")
    ) | Course.objects.filter(id__in=grades.values("course_run__course_id"))


def _candidate_programs(user):
    """Return the live programs the user has progress in, with the programs that require them."""
    direct_programs = list(
        Program.objects.filter(
            all_requirements__course__in=_passed_courses(user)
        ).distinct()
    )
    return [
        *(program for program in direct_programs if program.live),
        *get_live_programs_requiring(direct_programs),
    ]


def _candidate_users(program):
    """
    Return the users who have passed a course of the program, or of a program
    nested in it, ordered by id.
    """
    courses = program.courses_qset_recursive.values("id")
    certificate_users = CourseRunCertificate.all_objects.filter(
        is_revoked=False, course_run__course__in=courses
    ).values("user_id")
    grade_users = (
        CourseRunGrade.objects.filter(passed=True, course_run__course__in=courses)
        .exclude(course_run__enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE)
        .values("user_id")
    )
    return (
        User.objects.filter(id__in=certificate_users)
        | User.objects.filter(id__in=grade_users)
    ).order_by("id")


class Command(BaseCommand):
    """
    Invoke with:

        python manage.py create_completed_program_enrollments
    """

    help = (
        "Create an audit program enrollment and a program certificate for "
        "learners who completed a program without enrolling in it"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--user",
            action="append",
            default=[],
            help="The id, email or username of a learner. Can be repeated.",
        )
        parser.add_argument(
            "--program",
            action="append",
            default=[],
            help="The readable_id of a program. Can be repeated.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Write nothing; report what would change.",
        )

    def handle(self, *args, **options):  # noqa: ARG002
        """Handle command execution"""
        if not options["user"] and not options["program"]:
            raise CommandError(
                "Give at least one --user or --program. "  # noqa: EM101
                "This command won't run against every learner and program."
            )
        users = self._fetch_users(options["user"])
        programs = self._fetch_programs(options["program"])
        dry_run = options["dry_run"]

        started = now_in_utc()
        counts = Counter()
        deferred = []
        for user, program in self._pairs(users, programs):
            result = self._process(user, program, dry_run=dry_run)
            if not dry_run and result in (
                ProgramCompletionEnrollmentStatus.NOT_COMPLETE,
                ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS,
            ):
                # Issuing a required program's certificate, earlier or later in
                # this run, can enroll the learner in this program. Decide what
                # to report once everything has been processed.
                deferred.append((user, program, result))
                continue
            self._report(counts, user, program, result)

        for user, program, result in deferred:
            enrolled_by_this_run = ProgramEnrollment.all_objects.filter(
                user=user, program=program, created_on__gte=started
            ).exists()
            self._report(
                counts,
                user,
                program,
                RESULT_ENROLLED_BY_CASCADE if enrolled_by_this_run else result,
            )

        self.stdout.write("")
        self.stdout.write("Dry run, nothing was changed:" if dry_run else "Done:")
        for result, count in sorted(counts.items()):
            self.stdout.write(f"  {count}  {result}")
        if not counts:
            self.stdout.write("  nothing to check")

    def _fetch_users(self, values):
        users = []
        for value in values:
            try:
                users.append(fetch_user(value))
            except User.DoesNotExist:  # noqa: PERF203
                raise CommandError(  # noqa: B904
                    f"Could not find a user with id, email or username {value}."  # noqa: EM102
                )
        return users

    def _fetch_programs(self, readable_ids):
        programs = list(Program.objects.filter(readable_id__in=readable_ids))
        missing = set(readable_ids) - {program.readable_id for program in programs}
        if missing:
            raise CommandError(
                f"Could not find programs with readable_id: {', '.join(sorted(missing))}."  # noqa: EM102
            )
        return programs

    def _pairs(self, users, programs):
        """Yield each (user, program) to check, from whichever filters were given."""
        if not programs:
            for user in users:
                for program in _candidate_programs(user):
                    yield user, program
            return

        for program in programs:
            # A program that can't take these enrollments is reported once,
            # without looking for its learners.
            status = get_program_completion_enrollment_block(program)
            if status is not None:
                self.stdout.write(f"{program.readable_id}: skipped, {status}")
                continue
            for user in users or _candidate_users(program).iterator():
                yield user, program

    def _process(self, user, program, *, dry_run):
        """Check one learner and program, enrolling and certifying unless dry_run."""
        if dry_run:
            status = get_program_completion_enrollment_status(user, program)
            if status == ProgramCompletionEnrollmentStatus.ELIGIBLE:
                return RESULT_WOULD_ENROLL
            return status

        try:
            status = enroll_in_completed_program(user, program)
            if status != ProgramCompletionEnrollmentStatus.ELIGIBLE:
                return status
            certificate, created, skip_reason = (
                generate_program_certificate_with_result(user, program)
            )
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(
                f"{user.email} | {program.readable_id}: {type(exc).__name__}: {exc}"
            )
            return RESULT_ERROR
        if certificate is None:
            return f"{RESULT_ENROLLED_NO_CERTIFICATE}: {skip_reason}"
        return RESULT_ENROLLED_CERTIFIED if created else RESULT_ENROLLED_HAS_CERTIFICATE

    def _report(self, counts, user, program, result):
        counts[str(result)] += 1
        self.stdout.write(f"{user.email} | {program.readable_id}: {result}")
