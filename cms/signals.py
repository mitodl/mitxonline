import logging

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from wagtail.images.models import Image
from wagtail.signals import page_published

from cms.models import (
    CoursePage,
    FlexiblePricingRequestForm,
    ProgramPage,
    SignatoryPage,
)
from cms.signature_images import (
    get_signature_images,
    keep_moved_path,
    protect_signature_image,
)
from flexiblepricing.utils import ensure_flexprice_form_fields

logger = logging.getLogger("cms.signalreceiver")


def flex_pricing_field_check(sender, **kwargs):  # noqa: ARG001
    """
    Receives the Wagtail page_published signal and, if it's for a flexible
    pricing request form, ensures the form has the fields required to make
    this work.

    If the fields exist with correct name/type names, it will leave them alone. If the
    fields don't exist, it will create new ones and append them to the form. If
    there are fields "in between" (name or type matches but not both), we'll
    log an error.
    """
    instance = kwargs["instance"]

    if isinstance(instance, FlexiblePricingRequestForm):
        logger.info(
            f"Checking fields for Flexible Pricing Request Form {instance.id} - {instance.title}"  # noqa: G004
        )

        if ensure_flexprice_form_fields(instance):
            logger.info("Form was OK!")
        else:
            logger.info("Form changed (or needs changes)")


def purge_fastly_cache_on_publish(sender, **kwargs):  # noqa: ARG001
    """
    Receives the Wagtail page_published signal and purges the corresponding
    Fastly surrogate key so that MIT Learn product pages are invalidated.

    Key format:
        CoursePage   -> mitxonline:course:<readable_id>
        ProgramPage  -> mitxonline:program:<readable_id>
    """
    from cms.tasks import queue_fastly_surrogate_key_purge  # noqa: PLC0415

    instance = kwargs["instance"]

    if isinstance(instance, CoursePage):
        surrogate_key = f"mitxonline:course:{instance.course.readable_id}"
    elif isinstance(instance, ProgramPage):
        surrogate_key = f"mitxonline:program:{instance.program.readable_id}"
    else:
        return

    logger.info(
        "Scheduling Fastly surrogate key purge on page publish: %s", surrogate_key
    )
    transaction.on_commit(
        lambda: queue_fastly_surrogate_key_purge.delay(
            surrogate_key, settings.MIT_LEARN_FASTLY_SERVICE_ID
        )
    )


def protect_signature_on_signatory_save(sender, instance, raw=False, **kwargs):  # noqa: ARG001, FBT002
    """Move a signatory's signature image out of the public S3 prefix; draft saves count too."""
    if raw or not instance.signature_image_id:
        return
    # robust (Django 4.2+): a storage failure is logged, not raised, so it can't
    # fail the editor's save.
    transaction.on_commit(
        lambda: protect_signature_image(instance.signature_image), robust=True
    )


def protect_signature_on_image_save(
    sender,  # noqa: ARG001
    instance,
    created=False,  # noqa: FBT002
    raw=False,  # noqa: FBT002
    **kwargs,  # noqa: ARG001
):
    """Replacing an image's file uploads to the public prefix again, so move it back."""
    # Nothing can reference a new image yet.
    if raw or created or not get_signature_images().filter(pk=instance.pk).exists():
        return
    transaction.on_commit(lambda: protect_signature_image(instance), robust=True)


def keep_moved_signature_path(
    sender,  # noqa: ARG001
    instance,
    raw=False,  # noqa: FBT002
    update_fields=None,
    **kwargs,  # noqa: ARG001
):
    """Stop an edit that began before a move from restoring the deleted file's path."""
    if not raw and (update_fields is None or "file" in update_fields):
        keep_moved_path(instance)


pre_save.connect(keep_moved_signature_path, sender=Image)
post_save.connect(protect_signature_on_signatory_save, sender=SignatoryPage)
post_save.connect(protect_signature_on_image_save, sender=Image)
page_published.connect(flex_pricing_field_check)
page_published.connect(purge_fastly_cache_on_publish)
