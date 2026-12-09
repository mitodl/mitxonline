import time
import uuid

from django.core.management import BaseCommand, CommandError

from courses.api import create_verifiable_credential
from courses.models import CourseRun, CourseRunCertificate, Program, ProgramCertificate


class Command(BaseCommand):
    """
    Backfill or repair verifiable credentials for program or course run certificates.
    """

    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "-t",
            "--type",
            choices=["program", "course"],
            help="Whether to backfill program certificates or course run certificates",
        )
        parser.add_argument(
            "-i",
            "--ids",
            type=str,
            default="",
            help="Comma-separated list of readable ids for the programs or course runs to backfill",
        )
        parser.add_argument(
            "-f",
            "--force",
            action="store_true",
            help="If specified, will regenerate credentials even if they already exist",
            default=False,
        )
        parser.add_argument(
            "-s",
            "--sleep",
            type=float,
            help="If specified, sleeps this many seconds between processing each certificate to avoid overloading external services",
            default=0.0,
        )
        parser.add_argument(
            "-e",
            "--execute",
            action="store_true",
            help="If specified, actually performs the backfill; otherwise, just simulates the process",
            default=False,
        )
        parser.add_argument(
            "-u",
            "--uuid",
            type=uuid.UUID,
            default=None,
            help="UUID for a certificate to generate a verifiable credential for",
        )

    def generate_credential_for_certificate(self, certificate, *, force=False):
        """
        Generate a verifiable credential for a given certificate.

        With force=True an existing credential is replaced, but only once the new one has been signed.
        A certificate whose page isn't set up to provision credentials is skipped and keeps what it has.
        """
        has_credential = bool(certificate.verifiable_credential)
        if has_credential and not force:
            self.stdout.write(
                self.style.WARNING(
                    f"Certificate {certificate} already has a verifiable credential; skipping."
                )
            )
            return

        if has_credential:
            self.stdout.write(
                self.style.WARNING(
                    f"Attempting to replace verifiable credential for certificate {certificate}"
                )
            )
        credential = create_verifiable_credential(
            certificate, raise_on_error=True, replace_existing=force
        )
        if not credential:
            self.stdout.write(
                self.style.WARNING(
                    f"Certificate {certificate} skipped: its certificate page isn't set up to provision "
                    "verifiable credentials. Any existing credential was left in place."
                )
            )
            return
        self.stdout.write(self.style.SUCCESS(f"Backfilled certificate {certificate}"))

    def validate_options(self, ids, certificate_uuid, courseware_type, sleep):
        """Fail if the options are invalid or do not select anything to backfill"""
        if sleep < 0:
            msg = "--sleep must be 0 or more."
            raise CommandError(msg)
        if certificate_uuid:
            return
        if not ids:
            msg = "You must provide either --ids or --uuid to backfill certificates."
            raise CommandError(msg)
        if not courseware_type:
            msg = "You must provide --type (program or course) with --ids."
            raise CommandError(msg)

    def certificates_for_ids(self, courseware_type, ids):
        """
        Return the certificates of the programs or course runs named by ids.

        Ids that match nothing are reported on stderr; if none match, fail.
        An id counts as matched when the program or course run exists, even with no certificates.
        """
        if courseware_type == "program":
            model, id_field = Program, "readable_id"
            cert_model, cert_field = ProgramCertificate, "program_id"
        else:
            model, id_field = CourseRun, "courseware_id"
            cert_model, cert_field = CourseRunCertificate, "course_run_id"
        found = dict(
            model.objects.filter(**{f"{id_field}__in": ids}).values_list(id_field, "id")
        )
        unmatched = [i for i in ids if i not in found]
        if unmatched:
            self.stderr.write(
                self.style.WARNING(
                    f"No {courseware_type} matched these ids: {', '.join(unmatched)}"
                )
            )
        if not found:
            msg = f"None of the given ids matched a {courseware_type}."
            raise CommandError(msg)
        return cert_model.objects.filter(**{f"{cert_field}__in": found.values()})

    def handle(self, *args, **options):  # noqa: ARG002
        # These are either the readable IDs of a program or the IDs of course runs to process
        ids = [i.strip() for i in options["ids"].split(",") if i.strip()]
        force = options["force"]
        sleep = options["sleep"]
        execute = options["execute"]
        certificate_uuid = options["uuid"]
        courseware_type = options["type"]
        self.validate_options(ids, certificate_uuid, courseware_type, sleep)

        certificates = []
        if certificate_uuid:
            certificate = ProgramCertificate.objects.filter(
                uuid=certificate_uuid
            ).first()
            if not certificate:
                certificate = CourseRunCertificate.objects.filter(
                    uuid=certificate_uuid
                ).first()
            if not certificate:
                msg = f"No certificate found with UUID {certificate_uuid}."
                raise CommandError(msg)
            certificates = [certificate]
        else:
            certificates = self.certificates_for_ids(courseware_type, ids)

        failed = 0
        for cert in certificates:
            try:
                if execute:
                    self.generate_credential_for_certificate(cert, force=force)
                else:
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"DRY RUN -- Would backfill certificate {cert}"
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                self.stderr.write(
                    self.style.ERROR(f"Failed to backfill certificate {cert}: {exc}")
                )
                failed += 1
            # Outside the try so a failing signer is still throttled
            time.sleep(sleep)

        # Every certificate is attempted first; a non-zero exit then lets cron or k8s jobs see the failure
        if failed:
            msg = f"Failed to backfill {failed} of {len(certificates)} certificates."
            raise CommandError(msg)
