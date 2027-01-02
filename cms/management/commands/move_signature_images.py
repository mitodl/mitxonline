"""
Move existing certificate signature images out of the public `original_images/` prefix.

Images that are, or ever were, a course or program feature image are reported and
left in place, because issued verifiable credentials link to them. Safe to rerun.
"""

from django.core.management.base import BaseCommand, CommandError

from cms.signature_images import (
    SIGNATURE_PREFIX,
    get_signature_images,
    is_feature_image,
    move_signature_image,
)


class Command(BaseCommand):
    """Move existing signature images out of the public S3 prefix."""

    help = __doc__

    def add_arguments(self, parser):
        """Register --commit."""
        parser.add_argument(
            "--commit",
            action="store_true",
            help="Move the files and delete the old copies. Without this flag the command is a dry run.",
        )

    def handle(self, *args, **options):  # noqa: ARG002
        """Move each signature image, reporting the ones that are skipped or fail."""
        commit = options["commit"]
        moved = skipped = failed = 0

        images = get_signature_images().exclude(file__startswith=SIGNATURE_PREFIX)
        for image in images.order_by("pk"):
            old_name = image.file.name
            label = f"Image {image.pk} ({image.title}): {old_name}"
            if is_feature_image(image):
                skipped += 1
                self.stdout.write(
                    self.style.WARNING(f"{label} skipped, also a feature image")
                )
                continue
            if commit:
                try:
                    move_signature_image(image)
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    self.stderr.write(self.style.ERROR(f"{label} failed: {exc}"))
                    continue
                self.stdout.write(f"{label} -> {image.file.name}")
            else:
                self.stdout.write(f"{label} would be moved")
            moved += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"{'Moved' if commit else '[DRY RUN] Would move'} {moved}, "
                f"skipped {skipped}, failed {failed}"
            )
        )
        if failed:
            msg = f"{failed} signature image(s) could not be moved cleanly"
            raise CommandError(msg)
