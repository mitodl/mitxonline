"""
Keep certificate signature images out of the publicly readable S3 prefix.

Wagtail uploads every image to `original_images/`, which has to stay public
because issued verifiable credentials link to feature images there. An image is
only known to be a signature once a SignatoryPage uses it, so signatures are
moved to their own prefix at that point.

This closes direct S3 access only. The files are still served through `/media/`,
because certificates are public; Fastly marks that path noindex.
"""

import logging
import re
from uuid import uuid4

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils.encoding import filepath_to_uri
from wagtail.images.models import Image
from wagtail.models import Revision

from cms.models import CoursePage, ProgramPage, SignatoryPage
from courses.models import VerifiableCredential

log = logging.getLogger(__name__)

SIGNATURE_PREFIX = "signatures/"


class SignatureImageMoveError(Exception):
    """A signature image could not be moved cleanly."""


def get_signature_images():
    """Return the images used by any signatory page, now or in a past or draft revision."""
    revision_image_ids = Revision.objects.filter(
        content_type=ContentType.objects.get_for_model(SignatoryPage)
    ).values_list("content__signature_image", flat=True)
    image_ids = {
        *SignatoryPage.objects.values_list("signature_image_id", flat=True),
        *revision_image_ids,
    } - {None}
    return Image.objects.filter(pk__in=image_ids)


def is_feature_image(image):
    """
    Return True if a course or program page uses the image, now or in any revision,
    or an issued credential links to it.

    Past use counts because credentials issued at the time still link to the file.
    They are checked directly too, since old revisions can be purged.
    """
    page_models = (CoursePage, ProgramPage)
    return (
        any(model.objects.filter(feature_image=image).exists() for model in page_models)
        or Revision.objects.filter(
            content_type__in=ContentType.objects.get_for_models(*page_models).values(),
            content__feature_image=image.pk,
        ).exists()
        or VerifiableCredential.objects.filter(
            credential_data__credentialSubject__achievement__image__id__regex=(
                rf"/{re.escape(filepath_to_uri(image.file.name))}([?#]|$)"
            )
        ).exists()
    )


def _set_file_name(image, name):
    """Point the instance at another stored file, dropping any open handle to the old one."""
    if hasattr(image.file, "_file"):
        image.file.close()
        del image.file.file
    image.file.name = name


def move_signature_image(image):
    """
    Move the image's file under SIGNATURE_PREFIX and drop its renditions.

    The old file is deleted last, once the copy is verified and the new path is
    committed, because a deleted file may not be recoverable. Call
    this outside a transaction.

    Raises:
        SignatureImageMoveError: the copy didn't match (nothing changed), the image
            changed meanwhile (nothing changed), or the old file couldn't be deleted.
    """
    storage = image.file.storage
    old_name = image.file.name
    max_length = image.file.field.max_length

    with storage.open(old_name) as old_file:
        content = old_file.read()
        old_file.seek(0)
        # S3 checks for a free name separately from uploading, so concurrent moves
        # could share a plain name, and the one that loses would delete the other's
        # file. A unique folder means each move only ever deletes its own copy.
        new_name = storage.save(
            f"{SIGNATURE_PREFIX}{uuid4().hex}/{image.filename}",
            old_file,
            max_length=max_length,
        )

    try:
        with storage.open(new_name) as new_file:
            if new_file.read() != content:
                msg = f"The copy at {new_name} does not match {old_name}"
                raise SignatureImageMoveError(msg)  # noqa: TRY301
        # durable: fail if a caller has a transaction open, since the old file would
        # then be deleted before the new path is committed.
        with transaction.atomic(durable=True):
            # Matching on the old name keeps a concurrent edit or move from being undone.
            if not Image.objects.filter(pk=image.pk, file=old_name).update(
                file=new_name
            ):
                msg = f"{old_name} was replaced while it was being moved"
                raise SignatureImageMoveError(msg)  # noqa: TRY301
            image.renditions.all().delete()
    except Exception:
        storage.delete(new_name)
        raise

    # Callers may go on using this instance.
    _set_file_name(image, new_name)

    try:
        storage.delete(old_name)
    except Exception as exc:
        msg = f"Moved to {new_name}, but {old_name} could not be deleted; delete it by hand"
        raise SignatureImageMoveError(msg) from exc


def protect_signature_image(image):
    """Move a signature image to SIGNATURE_PREFIX unless it's there or can't be moved."""
    # The caller may have loaded the image before another save moved it.
    try:
        image.refresh_from_db(fields=["file"])
    except Image.DoesNotExist:
        return
    if image.file.name.startswith(SIGNATURE_PREFIX):
        return
    if is_feature_image(image):
        log.warning(
            "Signature image %s stays public: it is also a course or program feature image",
            image.pk,
        )
        return
    move_signature_image(image)


def keep_moved_path(image):
    """
    Before a save, replace a stale public path with the one the image was moved to.

    An edit that loaded the image before a move would otherwise write back the path
    of a deleted file. A newly uploaded file isn't committed yet, and is left alone.
    """
    if (
        not image.pk
        or not image.file
        or not image.file._committed  # noqa: SLF001
        or image.file.name.startswith(SIGNATURE_PREFIX)
    ):
        return
    # Lock the row, so this waits for a move that hasn't committed. Wagtail saves
    # edits in a transaction, which keeps the lock until the save commits, so a later
    # move waits too. Match on the pk only: a filter on the path would be checked
    # against the row as it was before the move, and skip the wait.
    with transaction.atomic():
        current = (
            Image.objects.select_for_update()
            .filter(pk=image.pk)
            .values_list("file", flat=True)
            .first()
        )
    if current and current.startswith(SIGNATURE_PREFIX):
        _set_file_name(image, current)
