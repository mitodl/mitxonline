"""
View utility functions.

These were in the views themselves, and have been moved so they're more intuitive
to import elsewhere.
"""

from django.conf import settings
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response

from courses.api import deactivate_run_enrollment
from courses.constants import ENROLL_CHANGE_STATUS_UNENROLLED
from courses.models import Program, ProgramEnrollment
from main import features
from main.pagination import Pagination

__all__ = ["Pagination", "ProgramEnrollmentActionsMixin", "ReadableIdLookupMixin"]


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


class ProgramEnrollmentActionsMixin:
    """
    Shared ``retrieve`` and ``destroy`` bodies for the program enrollment
    viewsets.

    The viewsets keep their own decorated ``retrieve``/``destroy`` methods (so
    each API version keeps its own OpenAPI metadata) and delegate to these.
    Subclasses set ``detail_serializer_class`` and implement ``list``.
    """

    detail_serializer_class = None

    def retrieve_program_enrollment(self, request, pk=None):
        """
        Retrieve a specific program enrollment.

        Unlike ``destroy_program_enrollment``, this uses a bare ``.get()``, so an
        unknown program pk or a user with no enrollment in the program raises
        ``DoesNotExist`` and surfaces as a 500 rather than a 404. That behavior
        predates the move to this mixin and is kept so the refactor doesn't
        change API responses.
        """
        program = Program.objects.get(pk=pk)
        enrollment = ProgramEnrollment.objects.get(user=request.user, program=program)
        serializer = self.detail_serializer_class(
            enrollment, context={"request": request}
        )
        return Response(serializer.data)

    def destroy_program_enrollment(self, request, pk=None):
        """Unenroll the user from a program, then return their enrollments."""
        program = get_object_or_404(Program, pk=pk)
        enrollment = ProgramEnrollment.objects.filter(
            user=request.user, program=program
        ).first()
        if enrollment:
            if not enrollment.can_unenroll:
                return Response(
                    {
                        "message": "Cannot unenroll from a purchased program, contact support."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            enrollment.deactivate_and_save(ENROLL_CHANGE_STATUS_UNENROLLED)

        return self.list(request)
