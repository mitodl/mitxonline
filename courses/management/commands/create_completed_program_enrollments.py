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
--program. Those enrollments are reported too, and say so when the certificate
wasn't issued with them (the nightly job issues it once it can be). --dry-run
can't predict them: it
reports a program that would complete this way as not complete, or not at all
when the program is outside --program.

A learner and program pair that fails is rolled back, reported as failed, and
makes the command exit with an error once the rest have been processed. Run it
again to retry. The exception is a failed pair that a later pair's certificate
then enrolled without a certificate: it is reported as such, a rerun skips it
as already enrolled, and the nightly certificate job issues its certificate.
"""

from collections import Counter

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from mitol.common.utils.datetime import now_in_utc

from courses.api import (
    ProgramCertificateSkipReason,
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
    ProgramCertificate,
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
RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE = (
    f"{RESULT_ENROLLED_BY_CASCADE}, no certificate yet"
)
RESULT_ERROR = "failed"
RESULT_ERROR_THEN_ENROLLED = (
    f"{RESULT_ERROR}, then {RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE}"
)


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
    """
    Return the live programs the user has progress in, with the programs that
    require them. Progress is a passed course, or an unrevoked program
    certificate (e.g. one imported from edX.org with no course records).
    """
    direct_programs = list(
        Program.objects.filter(
            all_requirements__course__in=_passed_courses(user)
        ).distinct()
    )
    certified_programs = list(
        Program.objects.filter(
            id__in=ProgramCertificate.all_objects.filter(
                user=user, is_revoked=False
            ).values("program_id")
        )
    )
    # get_live_programs_requiring leaves out the programs it is given, so the
    # certified programs are listed themselves: one can require another.
    programs = [
        *(program for program in direct_programs if program.live),
        *(program for program in certified_programs if program.live),
        *get_live_programs_requiring([*direct_programs, *certified_programs]),
    ]
    return list({program.id: program for program in programs}.values())


def _candidate_users(program):
    """
    Return the users who have passed a course of the program or of a program
    nested in it, or hold an unrevoked certificate for a nested program,
    ordered by id.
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
    nested_program_ids = Program.expand_nested_program_ids([program.id]) - {program.id}
    program_certificate_users = ProgramCertificate.all_objects.filter(
        is_revoked=False, program_id__in=nested_program_ids
    ).values("user_id")
    return (
        User.objects.filter(id__in=certificate_users)
        | User.objects.filter(id__in=grade_users)
        | User.objects.filter(id__in=program_certificate_users)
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
        reported = set()
        certified_user_ids = set()
        for user, program in self._pairs(users, programs):
            reported.add((user.id, program.id))
            result = self._process(user, program, dry_run=dry_run)
            if result == RESULT_ENROLLED_CERTIFIED:
                certified_user_ids.add(user.id)
            if not dry_run and result in (
                ProgramCompletionEnrollmentStatus.NOT_COMPLETE,
                ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS,
                RESULT_ERROR,
            ):
                # Issuing a required program's certificate, earlier or later in
                # this run, can enroll the learner in this program, even after
                # this pair failed. Decide what to report once everything has
                # been processed.
                deferred.append((user, program, result))
                continue
            self._report(counts, user, program, result)

        for user, program, first_result in deferred:
            self._report(
                counts,
                user,
                program,
                self._deferred_result(user, program, first_result, started),
            )

        self._report_cascaded(counts, reported, certified_user_ids, started)
        self._summarize(counts, dry_run=dry_run)

    def _report_cascaded(self, counts, reported, certified_user_ids, started):
        """
        Report the enrollments this run's certificates caused in programs the
        run never looked at, e.g. the parent of a --program.
        """
        cascaded = (
            ProgramEnrollment.all_objects.filter(
                user_id__in=certified_user_ids, created_on__gte=started
            )
            .select_related("user", "program")
            .order_by("user_id", "program_id")
        )
        for enrollment in cascaded:
            if (enrollment.user_id, enrollment.program_id) not in reported:
                self._report(
                    counts,
                    enrollment.user,
                    enrollment.program,
                    self._cascade_result(enrollment.user, enrollment.program),
                )

    def _deferred_result(self, user, program, first_result, started):
        """
        Return what to report for a pair set aside during the run: the cascade
        outcome if this run's certificates enrolled the learner since.
        """
        enrolled_by_this_run = ProgramEnrollment.all_objects.filter(
            user=user, program=program, created_on__gte=started
        ).exists()
        if not enrolled_by_this_run:
            return first_result
        cascade_result = self._cascade_result(user, program)
        # A failed pair is only recovered if the cascade gave the learner the
        # certificate as well as the enrollment.
        if (
            first_result == RESULT_ERROR
            and cascade_result != RESULT_ENROLLED_BY_CASCADE
        ):
            return RESULT_ERROR_THEN_ENROLLED
        return cascade_result

    @staticmethod
    def _cascade_result(user, program):
        """Say whether a cascade enrollment came with its certificate."""
        if ProgramCertificate.all_objects.filter(
            user=user, program=program, is_revoked=False
        ).exists():
            return RESULT_ENROLLED_BY_CASCADE
        return RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE

    def _summarize(self, counts, *, dry_run):
        """Print the counts, and fail the command if any pair failed."""
        self.stdout.write("")
        self.stdout.write("Dry run, nothing was changed:" if dry_run else "Done:")
        for result, count in sorted(counts.items()):
            self.stdout.write(f"  {count}  {result}")
        if not counts:
            self.stdout.write("  nothing to check")

        problems = []
        failed = counts[RESULT_ERROR]
        if failed:
            problems.append(
                f"{failed} learner and program pair{'s' if failed > 1 else ''} "
                "failed and were rolled back. Run the command again to retry."
            )
        retained = counts[RESULT_ERROR_THEN_ENROLLED]
        if retained:
            # The cascade keeps an enrollment it couldn't issue a certificate
            # for, so the nightly job, which scans enrollments, can.
            problems.append(
                f"{retained} failed and were then enrolled with no certificate. "
                "A rerun skips them as already enrolled; the nightly "
                "certificate job issues the certificate."
            )
        if problems:
            raise CommandError(" ".join(problems))

    def _fetch_users(self, values):
        users = []
        for value in values:
            try:
                users.append(fetch_user(value))
            except User.DoesNotExist:  # noqa: PERF203
                raise CommandError(  # noqa: B904
                    f"Could not find a user with id, email or username {value}."  # noqa: EM102
                )
        # In the order given, without repeats (the same learner can be named
        # by id, email and username).
        return list({user.id: user for user in users}.values())

    def _fetch_programs(self, readable_ids):
        found = {
            program.readable_id: program
            for program in Program.objects.filter(readable_id__in=readable_ids)
        }
        missing = set(readable_ids) - set(found)
        if missing:
            raise CommandError(
                f"Could not find programs with readable_id: {', '.join(sorted(missing))}."  # noqa: EM102
            )
        # In the order given, without repeats.
        return [found[readable_id] for readable_id in dict.fromkeys(readable_ids)]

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
            # One transaction for both writes: if the certificate can't be
            # written the enrollment is rolled back too, so a rerun retries the
            # learner instead of skipping them as already enrolled.
            with transaction.atomic():
                status = enroll_in_completed_program(user, program)
                if status != ProgramCompletionEnrollmentStatus.ELIGIBLE:
                    return status
                certificate, created, skip_reason = (
                    generate_program_certificate_with_result(user, program)
                )
                if skip_reason == ProgramCertificateSkipReason.SAVE_FAILED:
                    raise RuntimeError(skip_reason)  # noqa: TRY301
        except Exception as exc:  # noqa: BLE001
            self.stderr.write(
                f"{user.email} | {program.readable_id}: {RESULT_ERROR}: "
                f"{type(exc).__name__}: {exc}"
            )
            return RESULT_ERROR
        if certificate is None:
            # e.g. no live certificate page yet: the enrollment stands and the
            # nightly job issues the certificate later.
            return f"{RESULT_ENROLLED_NO_CERTIFICATE}: {skip_reason}"
        return RESULT_ENROLLED_CERTIFIED if created else RESULT_ENROLLED_HAS_CERTIFICATE

    def _report(self, counts, user, program, result):
        counts[str(result)] += 1
        if result != RESULT_ERROR:
            # A failure's line, with its error, was already written to stderr.
            self.stdout.write(f"{user.email} | {program.readable_id}: {result}")
