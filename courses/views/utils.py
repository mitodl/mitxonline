"""
View utility functions.

These were in the views themselves, and have been moved so they're more intuitive
to import elsewhere.
"""

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response

from b2b.models import ContractPage
from courses.api import deactivate_run_enrollment
from courses.constants import ENROLL_CHANGE_STATUS_UNENROLLED
from ecommerce.models import Product
from main import features
from main.pagination import Pagination

__all__ = ["Pagination", "ReadableIdLookupMixin", "build_course_run_prefetch"]


class ReadableIdLookupMixin:
    """
    Mixin to support lookup by either integer pk or readable_id string.
    """

    def get_object(self):
        """
        Returns the object the view is displaying.
        Supports lookup by either integer pk or readable_id string.
        """
        queryset = self.filter_queryset(self.get_queryset())
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        identifier = self.kwargs[lookup_url_kwarg]

        filter_kwargs = (
            {"pk": int(identifier)}
            if identifier.isdigit()
            else {"readable_id": identifier}
        )

        obj = get_object_or_404(queryset, **filter_kwargs)
        self.check_object_permissions(self.request, obj)
        return obj


def unenroll_run_enrollment(enrollment):
    """
    Unenroll the user from a course run enrollment.

    Returns a 204 response on success. Returns a 400 response if the edX
    unenroll fails and IGNORE_EDX_FAILURES is off; with the flag on, an edX
    failure still deactivates the enrollment locally and returns 204.
    """
    deactivated_enrollment = deactivate_run_enrollment(
        enrollment,
        change_status=ENROLL_CHANGE_STATUS_UNENROLLED,
        keep_failed_enrollments=settings.FEATURES.get(
            features.IGNORE_EDX_FAILURES, False
        ),
    )
    if deactivated_enrollment is None:
        return Response(status=status.HTTP_400_BAD_REQUEST)
    return Response(status=status.HTTP_204_NO_CONTENT)


def build_course_run_prefetch(run_manager):
    """
    Build the ``courseruns`` Prefetch used by the course list viewsets.

    ``run_manager`` is the CourseRun manager to read runs from: ``objects`` for
    the public viewsets, ``all_objects`` where runs the default manager hides
    must be included.

    The runs carry their products, enrollment modes and active B2B contracts so
    that serializing a page of courses does not issue queries per run.
    """
    # Use Prefetch for reverse GenericRelation (products on CourseRun). The
    # queryset only fetches products related to the CourseRun content type.
    courserun_content_type = ContentType.objects.get_for_model(run_manager.model)
    products_prefetch = Prefetch(
        "products",
        queryset=Product.objects.filter(content_type=courserun_content_type),
        to_attr="prefetched_products",
    )
    modes_prefetch = Prefetch(
        "enrollment_modes",
        to_attr="prefetched_enrollment_modes",
    )
    # b2b_contracts is prefetched because get_first_unexpired_b2b_run and
    # get_filtered_runs match contracts in Python over the loaded runs rather
    # than with a b2b_contracts__in filter - without it each run costs a query.
    #
    # Narrowed to organization_id because that and the pk are all those two
    # methods read. ContractPage is a Wagtail Page, so the unnarrowed prefetch
    # selects the whole multi-table row - ~50 columns including two
    # RichTextFields - once per (run, contract) pair.
    #
    # active_objects, not objects: the M2M related manager filters to active,
    # in-window contracts (see ContractPageManager), so this prefetch always
    # has, and the unfiltered ContractPage.objects would silently widen it.
    #
    # ``contract.id`` stays free under only(): it is the MTI parent's pk, so
    # DeferredAttribute._check_parent_chain resolves it from the loaded
    # page_ptr_id rather than reloading the row.
    contracts_prefetch = Prefetch(
        "b2b_contracts",
        queryset=ContractPage.active_objects.only("organization_id"),
    )
    return Prefetch(
        "courseruns",
        queryset=run_manager.order_by("id").prefetch_related(
            contracts_prefetch, modes_prefetch, products_prefetch
        ),
    )
