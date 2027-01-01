"""
Give learners who completed a program without enrolling in it an audit program
enrollment and the program certificate.

This is the backfill for the check that runs when a course certificate is
created (courses.api.enroll_in_completed_program). It reaches learners that
check never saw, such as those whose certificates were imported from edX.org,
and applies the same rule.

1. Report what would change for a program, writing nothing
./manage.py create_completed_program_enrollments --program=<program_readable_id>

2. Enroll and certify every learner who completed a program
./manage.py create_completed_program_enrollments --program=<program_readable_id> --commit

3. The same for every program a learner has progress in
./manage.py create_completed_program_enrollments --user=<id, email or username> --commit

--user and --program can each be given more than once, and together. At least
one is required.

Issuing a certificate also checks the programs that require that program, as
it does in normal operation, so a learner can be enrolled in a program outside
--program. Those enrollments are reported too. Required programs are processed
before the programs that require them, so this has already happened by the
time the requiring program is reached. A run without --commit can't predict
these: it reports a program that would complete this way as not complete, or
not at all when the program is outside --program. This check only enrolls
learners while the PROGRAM_COMPLETION_ENROLLMENT feature flag is on. With it
off, name the requiring programs with --program too, or use --user alone, which
covers them.

The flag doesn't stop this command: running it with --commit is a decision to
enroll the learners it finds. Deactivated learners are skipped.

An enrollment is kept when its certificate isn't issued (no live certificate
page, or the write failed): the nightly certificate job issues it later. A
learner and program pair that raises is rolled back, reported as failed, and
makes the command exit with an error once the rest have been processed. Run it
again to retry. A learner left out of a requiring program outside --program,
because that check failed, is reported as failed too: retry that one with
--program for the requiring program, and --commit. If the learner was already
enrolled in it and only the certificate failed, the nightly certificate job
retries it.
"""

import logging
from collections import Counter

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from mitol.common.utils.datetime import now_in_utc
from mitol.olposthog.features import is_enabled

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
from main import features
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE
from users.api import fetch_user

log = logging.getLogger(__name__)
User = get_user_model()

RESULT_INACTIVE_USER = "skipped, the learner's account is deactivated"
RESULT_WOULD_ENROLL = "would get an enrollment and a certificate"
RESULT_WOULD_ENROLL_HAS_CERTIFICATE = (
    "would get an enrollment, already has a certificate"
)
RESULT_WOULD_ENROLL_REVOKED = "would get an enrollment, has a revoked certificate"
RESULT_WOULD_ENROLL_NO_CERTIFICATE = "would get an enrollment, no certificate"
RESULT_ENROLLED_CERTIFIED = "enrolled, certificate created"
RESULT_ENROLLED_HAS_CERTIFICATE = "enrolled, already had a certificate"
RESULT_ENROLLED_REVOKED = "enrolled, has a revoked certificate"
RESULT_ENROLLED_NO_CERTIFICATE = "enrolled, no certificate"
RESULT_ENROLLED_BY_CASCADE = (
    "enrolled after a required program's certificate was issued"
)
RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE = (
    f"{RESULT_ENROLLED_BY_CASCADE}, no certificate yet"
)
RESULT_ENROLLED_BY_CASCADE_REVOKED = (
    f"{RESULT_ENROLLED_BY_CASCADE}, has a revoked certificate"
)
RESULT_CERTIFIED_BY_CASCADE = (
    "already enrolled, certificate created after a required program's certificate"
)
RESULT_ERROR = "failed"


def _required_first(programs):
    """
    Order the programs so each comes after the programs it requires. A program
    nests strictly more programs than any program nested in it.
    """
    return sorted(
        programs,
        key=lambda program: len(Program.expand_nested_program_ids([program.id])),
    )


def _passing_records():
    """
    Return what can count toward a program certificate: the unrevoked course
    certificates, and the passing grades in runs without the verified mode.
    """
    certificates = CourseRunCertificate.all_objects.filter(is_revoked=False)
    grades = CourseRunGrade.objects.filter(passed=True).exclude(
        course_run__enrollment_modes__mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
    )
    return certificates, grades


def _passed_courses(user):
    """Return the courses the user has passed (see _passing_records)."""
    certificates, grades = (records.filter(user=user) for records in _passing_records())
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
    return _required_first({program.id: program for program in programs}.values())


def _candidate_users(program):
    """
    Return the users who have passed a course of the program or of a program
    nested in it, or hold an unrevoked certificate for a nested program,
    ordered by id.
    """
    courses = program.courses_qset_recursive.values("id")
    certificate_users, grade_users = (
        records.filter(course_run__course__in=courses).values("user_id")
        for records in _passing_records()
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
            "--commit",
            action="store_true",
            help="Make the changes. Without this, only report what would change.",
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
        dry_run = not options["commit"]

        started = now_in_utc()
        counts = Counter()
        seen = set()
        certified = {}
        for user, program in self._pairs(users, programs):
            seen.add((user.id, program.id))
            result = self._process(user, program, dry_run=dry_run)
            if result == RESULT_ENROLLED_CERTIFIED:
                certified.setdefault(user, []).append(program)
            elif (
                result == ProgramCompletionEnrollmentStatus.ENROLLMENT_EXISTS
                and user in certified
                and program in get_live_programs_requiring(certified[user])
            ):
                # A certificate this run issued for a required program may have
                # already enrolled or certified the learner here.
                result = self._cascade_outcome(user, program, started) or result
            self._report(counts, user, program, result)

        self._report_cascaded(counts, seen, certified, started)
        self._summarize(counts, dry_run=dry_run)

    def _report_cascaded(self, counts, seen, certified, started):
        """
        Report what this run's certificates did in requiring programs the run
        never looked at, e.g. the parent of a --program.
        """
        for user, certified_programs in certified.items():
            # In this order because retrying a certificate can complete the
            # programs that require it, at any depth.
            for program in _required_first(
                get_live_programs_requiring(certified_programs)
            ):
                if (user.id, program.id) in seen:
                    continue
                result = self._cascade_outcome(user, program, started)
                if result is not None:
                    self._report(counts, user, program, result)

    @staticmethod
    def _cascade_result(user, program, started):
        """
        Say what this run's certificate for a required program did here, or
        None if it changed nothing.
        """
        certificate = ProgramCertificate.all_objects.filter(
            user=user, program=program
        ).first()
        if ProgramEnrollment.all_objects.filter(
            user=user, program=program, created_on__gte=started
        ).exists():
            if certificate is None:
                return RESULT_ENROLLED_BY_CASCADE_NO_CERTIFICATE
            if certificate.is_revoked:
                return RESULT_ENROLLED_BY_CASCADE_REVOKED
            return RESULT_ENROLLED_BY_CASCADE
        if certificate is not None and certificate.created_on >= started:
            return RESULT_CERTIFIED_BY_CASCADE
        return None

    def _cascade_outcome(self, user, program, started):
        """
        Say what this run's certificate for a required program did here,
        including that it failed, or None if it had nothing to do.

        The check that certificate triggers logs its errors instead of raising
        them. So look for what it should have done: enroll a learner who is
        still eligible, or certify one who is enrolled. The certificate is tried
        again here, which either issues it or raises the error.
        """
        result = self._cascade_result(user, program, started)
        if result is not None:
            return result
        enrolled = program.enrollments.filter(user=user, active=True).exists()
        try:
            if enrolled:
                _, created, _ = generate_program_certificate_with_result(user, program)
                return RESULT_CERTIFIED_BY_CASCADE if created else None
            if (
                not is_enabled(features.PROGRAM_COMPLETION_ENROLLMENT)
                or get_program_completion_enrollment_status(user, program)
                != ProgramCompletionEnrollmentStatus.ELIGIBLE
            ):
                return None
            error = (
                "completed, but not enrolled after a required program's "
                "certificate was issued"
            )
        except Exception as exc:
            log.exception(
                "Failed to check program completion for user=%s program=%s",
                user.id,
                program.readable_id,
            )
            error = f"{type(exc).__name__}: {exc}"
        advice = (
            "Already enrolled, so the nightly certificate job retries the certificate"
            if enrolled
            else f"Retry with --program={program.readable_id} --commit"
        )
        self.stderr.write(
            f"{user.email} | {program.readable_id}: {RESULT_ERROR}: {error}. {advice}"
        )
        return RESULT_ERROR

    def _summarize(self, counts, *, dry_run):
        """Print the counts, and fail the command if any pair failed."""
        self.stdout.write("")
        self.stdout.write("Dry run:" if dry_run else "Done:")
        for result, count in sorted(counts.items()):
            self.stdout.write(f"  {count}  {result}")
        if not counts:
            self.stdout.write("  nothing to check")
        if dry_run:
            self.stdout.write("Nothing was changed. Run again with --commit to apply.")

        failed = counts[RESULT_ERROR]
        if failed:
            raise CommandError(
                f"{failed} learner and program pair{'s' if failed > 1 else ''} "  # noqa: EM102
                "failed. Run the command again to retry, unless the pair's error "
                "says how."
            )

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
        # Without repeats, and with each program after the programs it requires.
        # The order given only holds between programs that nest the same number
        # of programs, so unrelated programs can be reordered too.
        return _required_first(
            found[readable_id] for readable_id in dict.fromkeys(readable_ids)
        )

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
        if not user.is_active:
            return RESULT_INACTIVE_USER
        try:
            # One transaction, so a pair that raises leaves nothing behind.
            with transaction.atomic():
                if dry_run:
                    return self._preview(user, program)
                status = enroll_in_completed_program(user, program)
                if status != ProgramCompletionEnrollmentStatus.ELIGIBLE:
                    return status
                return self._certificate_result(
                    generate_program_certificate_with_result(user, program)
                )
        except Exception as exc:
            log.exception(
                "Failed to backfill program enrollment for user=%s program=%s",
                user.id,
                program.readable_id,
            )
            self.stderr.write(
                f"{user.email} | {program.readable_id}: {RESULT_ERROR}: "
                f"{type(exc).__name__}: {exc}"
            )
            return RESULT_ERROR

    @staticmethod
    def _certificate_result(certificate_result):
        """Say what happened to the certificate of a learner just enrolled."""
        certificate, created, skip_reason = certificate_result
        if certificate is None:
            # No live certificate page yet, or the write failed: the enrollment
            # stands and the nightly job issues the certificate later.
            return f"{RESULT_ENROLLED_NO_CERTIFICATE}: {skip_reason}"
        if created:
            return RESULT_ENROLLED_CERTIFIED
        if certificate.is_revoked:
            return RESULT_ENROLLED_REVOKED
        return RESULT_ENROLLED_HAS_CERTIFICATE

    @staticmethod
    def _preview(user, program):
        """Say what a real run would do for the learner and program."""
        status = get_program_completion_enrollment_status(user, program)
        if status != ProgramCompletionEnrollmentStatus.ELIGIBLE:
            return status
        # The same order as certificate generation: an existing certificate, then
        # the certificate page.
        certificate = ProgramCertificate.all_objects.filter(
            user=user, program=program
        ).first()
        if certificate is not None:
            return (
                RESULT_WOULD_ENROLL_REVOKED
                if certificate.is_revoked
                else RESULT_WOULD_ENROLL_HAS_CERTIFICATE
            )
        if not program.get_certificate_page_revision():
            return (
                f"{RESULT_WOULD_ENROLL_NO_CERTIFICATE}: "
                f"{ProgramCertificateSkipReason.NO_CERTIFICATE_PAGE}"
            )
        return RESULT_WOULD_ENROLL

    def _report(self, counts, user, program, result):
        counts[str(result)] += 1
        if result != RESULT_ERROR:
            # A failure's line, with its error, was already written to stderr.
            self.stdout.write(f"{user.email} | {program.readable_id}: {result}")
