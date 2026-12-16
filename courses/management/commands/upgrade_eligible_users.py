"""
Upgrades legacy users in the enrollment.
This is for learners that have paid for a course and are enrolled in an upcoming
course run with a remaining exam attempt.
The list is generated outside this
command and is passed to it as a CSV file. The format of the file is:
```
learner email,courserun readable id
```
"""

import csv

from django.conf import settings
from django.core.management import BaseCommand

from compliance.exceptions import ExportComplianceError
from courses.api import create_run_enrollments, skip_export_compliance_check
from courses.exceptions import CountryBlockedError
from courses.models import CourseRun, CourseRunEnrollment
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.models import User


class Command(BaseCommand):
    """
    Upgrade enrollment for legacy paid learners
    """

    help = "Upgrade enrollment for legacy paid learners"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "input_file",
            type=str,
            help="Input file. See documentation for file format.",
        )

    @skip_export_compliance_check(block_unresolved_decline=True)
    def handle(self, *args, **kwargs):  # pylint: disable=unused-argument  # noqa: ARG002
        upgrade_count = 0
        users_no_enrollment = []
        with open(kwargs["input_file"], newline="") as csvfile:  # noqa: PTH123
            reader = csv.reader(csvfile, delimiter=",", quotechar="\\")

            for row in reader:
                user = User.objects.filter(email=row[0]).first()

                if user is None:
                    self.stderr.write(
                        self.style.ERROR(
                            f"Can't find account for user {row[0]}, skipping row"
                        )
                    )
                    continue

                course_run = CourseRun.objects.filter(courseware_id=row[1]).first()

                if course_run is None:
                    self.stderr.write(
                        self.style.ERROR(
                            f"Can't find courserun for {row[1]}, skipping row"
                        )
                    )
                    continue
                enrollment = CourseRunEnrollment.objects.filter(
                    user=user, run=course_run
                ).first()
                if enrollment is None:
                    users_no_enrollment.append((row[0], row[1]))
                    self.stderr.write(
                        self.style.ERROR(
                            f"Can't find enrollment for user {row[0]}, course run {row[1]} skipping row"
                        )
                    )
                    continue
                upgraded = self._upgrade_enrollment(user, course_run, enrollment)
                if upgraded is None:
                    continue
                upgrade_count += upgraded
        if users_no_enrollment:
            file_name = "users_eligible_for_coupon.csv"
            path = f"{settings.BASE_DIR}/{file_name}"
            with open(path, "w") as f:  # noqa: PTH123
                for email, course_id in users_no_enrollment:
                    f.write(f"{email},{course_id}\n")

            self.stdout.write(
                self.style.SUCCESS(
                    f"{len(users_no_enrollment)} are missing enrollments. Successfully created {file_name}."
                )
            )

        self.stdout.write(self.style.SUCCESS(f"Upgraded {upgrade_count} learners."))

    def _upgrade_enrollment(self, user, course_run, enrollment):
        """Attempt to upgrade one audit enrollment to verified.

        Returns 1 on success, 0 if already verified, None to signal skip.
        """
        if enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE:
            self.stdout.write(
                self.style.ERROR(f"User {user} has already verified enrollment.")
            )
            return 0
        if enrollment.enrollment_mode != EDX_ENROLLMENT_AUDIT_MODE:
            return None
        try:
            _, edx_request_success = create_run_enrollments(
                user, [course_run], mode=EDX_ENROLLMENT_VERIFIED_MODE
            )
        except CountryBlockedError:
            self.stdout.write(
                self.style.ERROR(
                    f"Enrollment for user {user} is blocked due to country restrictions."
                )
            )
            return None
        except ExportComplianceError:
            self.stdout.write(
                self.style.ERROR(
                    f"Enrollment for user {user} is blocked by an unresolved "
                    "export compliance decline."
                )
            )
            return None
        if edx_request_success is False:
            self.stdout.write(
                self.style.ERROR(f"Enrollment for user {user} has failed.")
            )
            return None
        self.stdout.write(
            self.style.SUCCESS(
                f"User {user} was upgraded for {course_run.courseware_id}, edx request {edx_request_success}"
            )
        )
        return 1
