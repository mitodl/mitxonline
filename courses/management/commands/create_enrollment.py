"""Management command to change enrollment status"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from compliance.exceptions import ExportComplianceError
from courses.api import create_run_enrollments, skip_export_compliance_check
from courses.exceptions import CountryBlockedError
from courses.models import CourseRun
from openedx.api import create_user
from users.api import fetch_user

User = get_user_model()


class Command(BaseCommand):
    """creates an enrollment for a course run"""

    help = "Creates an enrollment for a course run"

    def add_arguments(self, parser):
        parser.add_argument(
            "--user",
            type=str,
            help="The id, email, or username of the User",
            required=True,
        )
        parser.add_argument(
            "--run",
            type=str,
            help="The 'courseware_id' value for the CourseRun",
            required=True,
        )
        parser.add_argument(
            "-k",
            "--keep-failed-enrollments",
            action="store_true",
            dest="keep_failed_enrollments",
            help="If provided, enrollment records will be kept even if edX enrollment fails",
        )
        super().add_arguments(parser)

    @skip_export_compliance_check(block_unresolved_decline=True)
    def handle(self, *args, **options):  # noqa: ARG002
        """Handle command execution"""
        user = fetch_user(options["user"])

        run = CourseRun.objects.filter(courseware_id=options["run"]).first()
        if run is None:
            raise CommandError(
                "Could not find course run with courseware_id={}".format(options["run"])  # noqa: EM103
            )

        if not user.openedx_user_exists:
            create_user(user)
            user.refresh_from_db()

        with transaction.atomic():
            try:
                successful_enrollments, edx_request_success = create_run_enrollments(
                    user,
                    [run],
                    keep_failed_enrollments=options["keep_failed_enrollments"],
                )
            except CountryBlockedError:
                raise CommandError(  # noqa: B904
                    "Enrollment is blocked for this course with courseware_id={} for user {}".format(  # noqa: EM103
                        options["run"], options["user"]
                    )
                )
            except ExportComplianceError as exc:
                message = (
                    f"User {options['user']} has an unresolved export compliance "
                    "decline. Resolve it (manual approval in the "
                    "ExportComplianceLog admin) before enrolling them."
                )
                raise CommandError(message) from exc
            if not successful_enrollments:
                raise CommandError("Failed to create the enrollment record")  # noqa: EM101

        self.stdout.write(
            self.style.SUCCESS(
                "Enrollment created for user {} in {} (edX enrollment success: {})".format(
                    user, options["run"], edx_request_success
                )
            )
        )
