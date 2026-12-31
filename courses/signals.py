"""
Signals for mitxonline course certificates
"""

from django.conf import settings
from django.db import transaction
from django.db.models.signals import m2m_changed, post_save, pre_save
from django.dispatch import receiver
from mitol.olposthog.features import is_enabled

from courses.api import (
    generate_program_certificates_on_completion,
    get_live_programs_requiring,
    revoke_program_certificates_if_requirements_unmet,
)
from courses.models import (
    Course,
    CourseRun,
    CourseRunCertificate,
    CourseRunGrade,
    Program,
    ProgramCertificate,
)
from hubspot_sync import tasks as hubspot_tasks
from hubspot_sync.api import (
    upsert_custom_properties as _upsert_custom_properties,
)
from main import features
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE


def upsert_custom_properties():
    """Proxy kept for backward compatibility with tests patching this symbol."""
    return _upsert_custom_properties()


def _check_programs_with_course(user, course):
    """
    Once the transaction commits, enroll and certify the learner in the programs
    that passing the course may have completed.
    """
    direct_programs = list(
        Program.objects.filter(all_requirements__course=course).distinct()
    )
    programs = [program for program in direct_programs if program.live]
    if direct_programs:
        # Programs that require one of these can be completed by this course
        # too: a required program without a paid mode counts through its own
        # requirements, not a program certificate, so the program certificate
        # cascade below never reaches them. That holds for a required program
        # that isn't live too, so parents are found from every direct program.
        # Checking a parent before its child's certificate exists is harmless:
        # the child's certificate re-checks it.
        programs += get_live_programs_requiring(direct_programs)
    if programs:
        transaction.on_commit(
            lambda: generate_program_certificates_on_completion(user, programs)
        )


@receiver(
    post_save,
    sender=CourseRunCertificate,
    dispatch_uid="courseruncertificate_post_save",
)
def handle_create_course_run_certificate(
    sender,  # pylint: disable=unused-argument  # noqa: ARG001
    instance,
    created,
    **kwargs,  # pylint: disable=unused-argument  # noqa: ARG001
):
    """
    When a CourseRunCertificate model is created.
    """
    if created:
        _check_programs_with_course(instance.user, instance.course_run.course)

    if instance.is_revoked:
        user = instance.user
        # No live filter: an issued certificate stays reachable if its program
        # goes offline, so it must still be revocable.
        programs = list(
            Program.objects.filter(
                all_requirements__course=instance.course_run.course
            ).distinct()
        )
        if programs:
            transaction.on_commit(
                lambda: revoke_program_certificates_if_requirements_unmet(
                    user, programs
                ),
                robust=True,
            )

    transaction.on_commit(
        lambda: hubspot_tasks.sync_course_run_certificate_with_hubspot.delay(
            instance.id
        )
    )


@receiver(
    post_save,
    sender=CourseRunGrade,
    dispatch_uid="courserungrade_post_save",
)
def handle_passing_course_run_grade(
    sender,  # pylint: disable=unused-argument  # noqa: ARG001
    instance,
    **kwargs,  # pylint: disable=unused-argument  # noqa: ARG001
):
    """
    When a passing grade is saved in a run without the verified mode. It counts
    toward a program on its own, and no course certificate follows it.
    """
    if not instance.passed or not is_enabled(features.PROGRAM_COMPLETION_ENROLLMENT):
        return
    course_run = instance.course_run
    if course_run.enrollment_modes.filter(
        mode_slug=EDX_ENROLLMENT_VERIFIED_MODE
    ).exists():
        return
    _check_programs_with_course(instance.user, course_run.course)


@receiver(
    post_save,
    sender=ProgramCertificate,
    dispatch_uid="programcertificate_post_save",
)
def handle_create_program_certificate(
    sender,  # pylint: disable=unused-argument  # noqa: ARG001
    instance,
    created=None,
    **kwargs,  # pylint: disable=unused-argument  # noqa: ARG001
):
    """When a ProgramCertificate model is created."""
    # robust=True so a broker failure on the HubSpot enqueue can't interrupt a
    # revocation cascade.
    transaction.on_commit(
        lambda: hubspot_tasks.sync_program_certificate_with_hubspot.delay(instance.id),
        robust=True,
    )
    if created and not instance.is_revoked:
        user = instance.user
        # A new certificate can complete the programs that require this one.
        programs = get_live_programs_requiring([instance.program])
        if programs:
            transaction.on_commit(
                lambda: generate_program_certificates_on_completion(user, programs),
                robust=True,
            )
    if instance.is_revoked:
        user = instance.user
        programs = list(
            Program.objects.filter(
                all_requirements__required_program=instance.program
            ).distinct()
        )
        if programs:
            transaction.on_commit(
                lambda: revoke_program_certificates_if_requirements_unmet(
                    user, programs
                ),
                robust=True,
            )


@receiver(post_save, sender=Course, dispatch_uid="course_post_save_fastly_purge")
def purge_fastly_cache_on_course_save(
    sender,  # noqa: ARG001
    instance,
    **kwargs,  # noqa: ARG001
):
    """
    Purges the Fastly surrogate key for a Course when it is saved,
    so that MIT Learn product pages reflecting this course are invalidated.
    """
    from cms.tasks import queue_fastly_surrogate_key_purge  # noqa: PLC0415

    surrogate_key = f"mitxonline:course:{instance.readable_id}"
    transaction.on_commit(
        lambda: queue_fastly_surrogate_key_purge.delay(
            surrogate_key, settings.MIT_LEARN_FASTLY_SERVICE_ID
        )
    )


@receiver(post_save, sender=CourseRun, dispatch_uid="courserun_post_save_fastly_purge")
def purge_fastly_cache_on_course_run_save(
    sender,  # noqa: ARG001
    instance,
    **kwargs,  # noqa: ARG001
):
    """
    Purges the Fastly surrogate key for the parent Course when a CourseRun is
    saved (e.g. enrollment mode changes), so that MIT Learn
    product pages are invalidated.
    """
    from cms.tasks import queue_fastly_surrogate_key_purge  # noqa: PLC0415

    surrogate_key = f"mitxonline:course:{instance.course.readable_id}"
    transaction.on_commit(
        lambda: queue_fastly_surrogate_key_purge.delay(
            surrogate_key, settings.MIT_LEARN_FASTLY_SERVICE_ID
        )
    )


@receiver(
    m2m_changed,
    sender=CourseRun.b2b_contracts.through,
    dispatch_uid="courserun_b2b_contracts_changed",
)
def validate_course_run_b2b_contracts(
    sender,  # noqa: ARG001
    instance,
    action,
    pk_set,
    *,
    reverse,
    **kwargs,  # noqa: ARG001
):
    """
    Re-check the B2B contract group uniqueness rules whenever
    ``CourseRun.b2b_contracts`` gains associations.

    ``run.b2b_contracts.add(...)`` and ``contract.course_runs.add(...)`` bypass
    ``CourseRun.save()``/``clean()``, so this is where the rules that used to be
    database UniqueConstraints on the old ``b2b_contract`` FK get enforced for
    M2M writes.
    See ``CourseRun.validate_b2b_contract_group_uniqueness``.
    """
    if action != "pre_add":
        return

    if reverse:
        # instance is a ContractPage, pk_set holds the CourseRun ids being added
        for run in CourseRun.all_objects.filter(pk__in=pk_set or []):
            run.validate_b2b_contract_group_uniqueness(
                {*run.contract_group_ids, instance.pk}
            )
        return

    # instance is a CourseRun, pk_set holds the ContractPage ids being added
    instance.validate_b2b_contract_group_uniqueness(
        {*instance.contract_group_ids, *(pk_set or [])}
    )


@receiver(post_save, sender=Program, dispatch_uid="program_post_save_fastly_purge")
def purge_fastly_cache_on_program_save(
    sender,  # noqa: ARG001
    instance,
    **kwargs,  # noqa: ARG001
):
    """
    Purges the Fastly surrogate key for a Program when it is
    saved (e.g. program requirements, enrollment modes),
    so that MIT Learn product pages are invalidated.
    """
    from cms.tasks import queue_fastly_surrogate_key_purge  # noqa: PLC0415

    surrogate_key = f"mitxonline:program:{instance.readable_id}"
    transaction.on_commit(
        lambda: queue_fastly_surrogate_key_purge.delay(
            surrogate_key, settings.MIT_LEARN_FASTLY_SERVICE_ID
        )
    )


# Attribute used to hand the pre-save upgrade_deadline to the post_save
# receiver. Read it with getattr(..., PREVIOUS_UPGRADE_DEADLINE_ATTR, None): the
# pre_save receiver doesn't always set it.
PREVIOUS_UPGRADE_DEADLINE_ATTR = "_previous_upgrade_deadline"


@receiver(
    pre_save,
    sender=CourseRun,
    dispatch_uid="courserun_pre_save_capture_upgrade_deadline",
)
def capture_previous_upgrade_deadline(
    sender,  # noqa: ARG001
    instance,
    **kwargs,
):
    """
    Stash the currently-persisted upgrade_deadline so post_save can tell whether
    it actually changed.

    Reads the value straight from the database rather than snapshotting on
    post_init, which keeps this correct for instances built with .only()/.defer(),
    reused across saves, or refreshed in place. That costs one extra small query
    per save that may change the deadline; runs are saved by nightly syncs and
    staff edits, never in a per-learner hot path.
    """
    if kwargs.get("raw", False):
        # Fixture loading: the DB may not be consistent, and post_save ignores
        # raw saves anyway.
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "upgrade_deadline" not in update_fields:
        # This save can't change the deadline; post_save skips it too.
        return

    if instance.pk is None:
        # A brand new run has no previous value; post_save keys off `created`.
        setattr(instance, PREVIOUS_UPGRADE_DEADLINE_ATTR, None)
        return

    setattr(
        instance,
        PREVIOUS_UPGRADE_DEADLINE_ATTR,
        CourseRun.all_objects.filter(pk=instance.pk)
        .values_list("upgrade_deadline", flat=True)
        .first(),
    )


@receiver(
    post_save,
    sender=CourseRun,
    dispatch_uid="courserun_post_save_sync_upgrade_deadline",
)
def sync_upgrade_deadline_to_edx_on_save(
    sender,  # noqa: ARG001
    instance,
    created,
    **kwargs,
):
    """
    Push upgrade_deadline into the run's edX verified mode whenever it changes.

    MITx Online owns this date - it gates checkout via CourseRun.is_upgradable -
    but edX keeps a separate copy on the verified course mode that nothing was
    updating. Queueing the push here means the Django admin, management commands
    and the shell all propagate the change without each needing to remember to.

    Note that queryset.update() does not emit signals, so bulk edits are not
    pushed to edX. Save each run instead.
    """
    if kwargs.get("raw", False):
        # Fixture loading: the DB may not be in a consistent state and we
        # certainly do not want to call out to edX.
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "upgrade_deadline" not in update_fields:
        # The deadline wasn't saved, and pre_save didn't record its old value.
        return

    if "upgrade_deadline" in instance.get_deferred_fields():
        # The field was deferred, so instance.upgrade_deadline would trigger a
        # refetch and we have nothing meaningful to compare against anyway.
        return

    if created:
        # A new run usually has no edX course yet - rerun_course_run creates the
        # CourseRun first and clones it in edX afterwards - so there is no
        # verified mode to update. push_edx_modes_from_run sets the deadline
        # when it creates the modes for a rerun.
        return

    previous = getattr(instance, PREVIOUS_UPGRADE_DEADLINE_ATTR, None)
    if previous == instance.upgrade_deadline:
        return

    from courses.tasks import sync_courserun_upgrade_deadline  # noqa: PLC0415

    run_id = instance.id
    transaction.on_commit(lambda: sync_courserun_upgrade_deadline.delay(run_id))
