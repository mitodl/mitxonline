"""Course views version 1"""

import logging
from typing import Tuple, Union  # noqa: UP035

import django_filters
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from mitol.olposthog.features import is_enabled
from requests import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from reversion.models import Version

from compliance.exceptions import ExportComplianceCheckError
from courses.api import (
    create_run_enrollments,
    deactivate_run_enrollment,
    get_relevant_course_run_qset,
    get_user_relevant_program_course_run_qset,
    partner_schools_for_program,
)
from courses.constants import ENROLL_CHANGE_STATUS_UNENROLLED
from courses.exceptions import CountryBlockedError
from courses.models import (
    Course,
    CourseRun,
    CourseRunEnrollment,
    Department,
    LearnerProgramRecordShare,
    PaidCourseRun,
    PartnerSchool,
    Program,
    ProgramEnrollment,
)
from courses.serializers.v1.courses import (
    CourseRunEnrollmentSerializer,
    CourseRunWithCourseSerializer,
    CourseWithCourseRunsSerializer,
)
from courses.serializers.v1.departments import DepartmentWithCountSerializer
from courses.serializers.v1.programs import (
    LearnerRecordSerializer,
    PartnerSchoolSerializer,
    ProgramSerializer,
    UserProgramEnrollmentDetailSerializer,
)
from courses.tasks import send_partner_school_email
from courses.utils import (
    get_enrollable_courses,
    get_program_certificate_by_enrollment,
    get_unenrollable_courses,
)
from ecommerce.models import FulfilledOrder, OrderStatus, PendingOrder, Product
from hubspot_sync.task_helpers import sync_hubspot_deal
from main import features
from main.constants import (
    USER_MSG_COOKIE_MAX_AGE,
    USER_MSG_COOKIE_NAME,
    USER_MSG_TYPE_ENROLL_BLOCKED,
    USER_MSG_TYPE_ENROLL_DUPLICATED,
    USER_MSG_TYPE_ENROLL_FAILED,
    USER_MSG_TYPE_ENROLLED,
)
from main.pagination import Pagination
from main.utils import encode_json_cookie_value, redirect_with_user_message
from openapi.utils import extend_schema_get_queryset
from openedx.api import (
    create_user,
    subscribe_to_edx_course_emails,
    sync_enrollments_with_edx,
    unsubscribe_from_edx_course_emails,
)
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE
from openedx.exceptions import (
    EdxApiEmailSettingsErrorException,
    NoEdxApiAuthError,
    UnknownEdxApiEmailSettingsException,
)

log = logging.getLogger(__name__)


class UpdateCourseRunEnrollmentSerializer(serializers.Serializer):
    receive_emails = serializers.BooleanField(
        required=False, help_text="Whether to receive course emails"
    )


class ProgramViewSet(viewsets.ReadOnlyModelViewSet):
    """API view set for Programs"""

    permission_classes = []

    serializer_class = ProgramSerializer
    pagination_class = Pagination
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["id", "live", "readable_id"]

    def get_queryset(self):
        return (
            Program.objects.filter(b2b_only=False)
            .prefetch_related("departments", "enrollment_modes")
            .select_related("page")
        )

    def paginate_queryset(self, queryset):
        """
        Enable pagination if a 'page' parameter is included in the request,
        otherwise, do not use pagination.
        """
        if self.paginator and self.request.query_params.get("page", None) is None:
            return None
        return super().paginate_queryset(queryset)

    @extend_schema(
        operation_id="programs_retrieve_v1",
        description="API view set for Programs - v1",
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @extend_schema(operation_id="programs_list_v1", description="List Programs - v1")
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class CourseFilterSet(django_filters.FilterSet):
    courserun_is_enrollable = django_filters.BooleanFilter(
        field_name="courserun_is_enrollable",
        method="filter_courserun_is_enrollable",
    )

    def filter_courserun_is_enrollable(self, queryset, _, value):
        """
        courserun_is_enrollable filter to narrow down runs that are open for
        enrollments
        """
        if value:
            return get_enrollable_courses(queryset)
        return get_unenrollable_courses(queryset)

    class Meta:
        model = Course
        fields = ["id", "live", "readable_id", "page__live", "courserun_is_enrollable"]


class CourseViewSet(viewsets.ReadOnlyModelViewSet):
    """API view set for Courses"""

    pagination_class = Pagination
    permission_classes = []
    filter_backends = [DjangoFilterBackend]
    serializer_class = CourseWithCourseRunsSerializer
    filterset_class = CourseFilterSet

    def get_queryset(self):
        # Filtering by courserun_is_enrollable is CourseFilterSet's job; the
        # queryset is the same either way.
        return Course.objects.select_related("page").prefetch_related(
            "departments",
            "courseruns__products",
            Prefetch(
                "courseruns__enrollment_modes",
                to_attr="prefetched_enrollment_modes",
            ),
        )

    def get_serializer_context(self):
        added_context = {}
        if (
            self.request
            and self.request.query_params
            and self.request.query_params.get("readable_id", None)
        ):
            added_context["include_programs"] = True

        return {**super().get_serializer_context(), **added_context}

    def paginate_queryset(self, queryset):
        """
        Enable pagination if a 'page' parameter is included in the request,
        otherwise, do not use pagination.
        """
        if self.paginator and self.request.query_params.get("page", None) is None:
            return None
        return super().paginate_queryset(queryset)

    @extend_schema(
        operation_id="api_v1_courses_retrieve",
        description="Retrieve a specific course - API v1",
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @extend_schema(
        operation_id="api_v1_courses_list", description="List all courses - API v1"
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class CourseRunViewSet(viewsets.ReadOnlyModelViewSet):
    """API view set for CourseRuns"""

    serializer_class = CourseRunWithCourseSerializer
    permission_classes = []
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["id", "live"]

    def get_queryset(self):
        relevant_to = self.request.query_params.get("relevant_to", None)
        if relevant_to:
            course = Course.objects.filter(readable_id=relevant_to).first()
            if course:
                runs_qset = get_relevant_course_run_qset(course)
            else:
                program = Program.objects.filter(readable_id=relevant_to).first()
                runs_qset = (
                    get_user_relevant_program_course_run_qset(program)
                    if program
                    else CourseRun.objects.none()
                )
            return runs_qset.prefetch_related(
                Prefetch(
                    "enrollment_modes",
                    to_attr="prefetched_enrollment_modes",
                )
            )
        else:
            return (
                CourseRun.objects.select_related("course")
                .prefetch_related(
                    "course__departments",
                    "course__page",
                    Prefetch("enrollment_modes", to_attr="prefetched_enrollment_modes"),
                )
                .filter(live=True)
            )

    def get_serializer_context(self):
        added_context = {}
        if (
            self.request
            and self.request.query_params
            and self.request.query_params.get("relevant_to", None)
        ):
            added_context["include_enrolled_flag"] = True
        return {**super().get_serializer_context(), **added_context}


def _validate_enrollment_post_request(
    request: Request,
) -> Union[Tuple[HttpResponse | None, None, None], Tuple[None, User, CourseRun]]:  # noqa: UP006
    """
    Validates a request to create an enrollment. Returns a response if validation fails, or a user and course run
    if validation succeeds.
    """
    user = request.user
    run_id_str = request.data.get("run")
    if run_id_str is not None and str(run_id_str).isdigit():
        run = (
            CourseRun.objects.filter(id=int(run_id_str))
            .select_related("course")
            .first()
        )
    else:
        run = None
    if run is None:
        log.error(
            "Attempting to enroll in a non-existent run (id: %s)", str(run_id_str)
        )
        resp = redirect_with_user_message(
            reverse("user-dashboard"),
            {"type": USER_MSG_TYPE_ENROLL_FAILED},
        )
        return resp, None, None
    if (
        PaidCourseRun.fulfilled_paid_course_run_exists(user, run)
        or CourseRunEnrollment.objects.filter(
            user=user,
            run=run,
            change_status=None,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        ).exists()
    ):
        resp = redirect_with_user_message(
            reverse("user-dashboard"),
            {"type": USER_MSG_TYPE_ENROLL_DUPLICATED},
        )
        return resp, None, None
    return None, user, run


class CreateEnrollmentView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,  # No request body for this view
        responses={
            200: None,  # No response body or specify a serializer if needed
            302: None,  # Redirect response
        },
        operation_id="api_enrollments_create",
    )
    def post(self, request):
        """
        View to handle direct POST requests to enroll in a course run.
        """
        resp, user, run = _validate_enrollment_post_request(request)
        if resp is not None:
            return resp

        # Check early so a blocked learner isn't provisioned an edX account.
        # create_run_enrollments remains the authoritative check.
        if run.course.is_country_blocked(user):
            return redirect_with_user_message(
                reverse("user-dashboard"),
                {"type": USER_MSG_TYPE_ENROLL_BLOCKED},
            )

        if not user.openedx_user_exists:
            create_user(user)
            user.refresh_from_db()

        try:
            _, edx_request_success = create_run_enrollments(
                user=user,
                runs=[run],
                keep_failed_enrollments=settings.FEATURES.get(
                    features.IGNORE_EDX_FAILURES, False
                ),
            )
        except (CountryBlockedError, ExportComplianceCheckError):
            # Don't propagate the specifics of the compliance decision to the
            # client - the underlying cause is logged where it's raised.
            return redirect_with_user_message(
                reverse("user-dashboard"),
                {"type": USER_MSG_TYPE_ENROLL_BLOCKED},
            )

        def respond(data, status=True):  # noqa: FBT002
            """
            Either return a redirect or Ok/Fail based on status.
            """
            if "isapi" in request.data:
                return Response("Ok" if status else "Fail")
            return HttpResponseRedirect(data)

        if edx_request_success or settings.FEATURES.get(
            features.IGNORE_EDX_FAILURES, False
        ):
            resp = respond(reverse("user-dashboard"))
            cookie_value = {
                "type": USER_MSG_TYPE_ENROLLED,
                "run": run.course.title,
            }

            # Check for an existing fulfilled order prior, otherwise get or create a PendingOrder.
            product = Product.objects.filter(
                object_id=run.id,
                content_type=ContentType.objects.get_for_model(CourseRun),
            ).first()
            if product is None:
                log.exception(
                    "No product found for that course with courseware_id %s", run
                )
            else:
                product_version = Version.objects.get_for_object(product).first()
                product_object_id = product.object_id
                product_content_type = product.content_type_id
                order = FulfilledOrder.objects.filter(
                    state=OrderStatus.FULFILLED,
                    purchaser=user,
                    lines__purchased_object_id=product_object_id,
                    lines__purchased_content_type_id=product_content_type,
                    lines__product_version=product_version,
                )
                if not order:
                    # Create PendingOrder
                    order = PendingOrder.create_from_product(product, user)
                    sync_hubspot_deal(order)
                else:
                    sync_hubspot_deal(order.first())
        else:
            resp = respond(reverse("user-dashboard"))
            cookie_value = {
                "type": USER_MSG_TYPE_ENROLL_FAILED,
            }

        resp.set_cookie(
            key=USER_MSG_COOKIE_NAME,
            value=encode_json_cookie_value(cookie_value),
            max_age=USER_MSG_COOKIE_MAX_AGE,
        )
        return resp


class UserEnrollmentsApiViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """API view set for user enrollments"""

    serializer_class = CourseRunEnrollmentSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema_get_queryset(CourseRunEnrollment.objects.none())
    def get_queryset(self):
        return (
            CourseRunEnrollment.objects.filter(user=self.request.user)
            .select_related("run__course__page", "user", "run")
            .prefetch_related(
                Prefetch(
                    "run__enrollment_modes",
                    to_attr="prefetched_enrollment_modes",
                )
            )
            .prefetch("certificate", "grades")
        )

    def get_serializer_context(self):
        if self.action == "list":
            return {"include_page_fields": True}
        else:
            return {"user": self.request.user}

    def list(self, request, *args, **kwargs):
        if is_enabled(features.SYNC_ON_DASHBOARD_LOAD):
            try:
                sync_enrollments_with_edx(self.request.user)
            except Exception:  # pylint: disable=broad-except
                log.exception("Failed to sync user enrollments with edX")
        return super().list(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):  # noqa: ARG002
        enrollment = self.get_object()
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

    @extend_schema(
        request=UpdateCourseRunEnrollmentSerializer,
        operation_id="enrollments_partial_update",
        description="Update enrollment email preferences",
    )
    def partial_update(self, request, *args, **kwargs):  # noqa: ARG002
        enrollment = self.get_object()
        receive_emails = request.data.get("receive_emails")

        if receive_emails is not None:
            # means if receive_emails is passed in the request body
            with transaction.atomic():
                try:
                    if receive_emails:
                        response = subscribe_to_edx_course_emails(
                            request.user, enrollment.run
                        )
                        enrollment.edx_emails_subscription = True if response else False  # noqa: SIM210
                    else:
                        response = unsubscribe_from_edx_course_emails(
                            request.user, enrollment.run
                        )
                        enrollment.edx_emails_subscription = False if response else True  # noqa: SIM211
                    enrollment.save()
                    return Response(data=response, status=status.HTTP_200_OK)
                except (
                    EdxApiEmailSettingsErrorException,
                    UnknownEdxApiEmailSettingsException,
                    NoEdxApiAuthError,
                    HTTPError,
                    RequestsConnectionError,
                ):
                    # Log full details for debugging
                    log.exception(
                        "Failed to update email subscription for user %s, enrollment %s, receive_emails=%s",
                        request.user.id,
                        enrollment.id,
                        receive_emails,
                    )

                    # Return user-friendly error
                    return Response(
                        data={
                            "error": "Unable to update email preferences at this time. Please try again later or contact support."
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
        else:
            # only designed to update edx_emails_subscription field
            # TODO: In the future please add the implementation  # noqa: FIX002, TD002, TD003
            # to update the rest of the fields in the PATCH request
            # or separate out the APIs into function-based views.
            raise NotImplementedError


class UserProgramEnrollmentsViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    id_parameter = OpenApiParameter(
        name="id",
        type=OpenApiTypes.INT,
        location=OpenApiParameter.PATH,
        description="Program enrollment ID",
        required=True,
    )

    @extend_schema(
        responses={200: UserProgramEnrollmentDetailSerializer},
        parameters=[],
    )
    def list(self, request):
        """
        Returns a unified set of program and course enrollments for the current
        user.
        """

        program_enrollments = (
            ProgramEnrollment.objects.select_related(
                "program",
                "program__page",
            )
            .filter(user=request.user)
            .filter(~Q(change_status=ENROLL_CHANGE_STATUS_UNENROLLED))
            .order_by("-id")
        )

        program_list = []

        for enrollment in program_enrollments:
            courses = [course[0] for course in enrollment.program.courses]

            program_list.append(
                {
                    "enrollments": CourseRunEnrollment.objects.filter(
                        user=request.user, run__course__in=courses
                    )
                    .filter(~Q(change_status=ENROLL_CHANGE_STATUS_UNENROLLED))
                    .select_related("run__course__page")
                    .order_by("-id"),
                    "program": enrollment.program,
                    "certificate": get_program_certificate_by_enrollment(enrollment),
                }
            )

        return Response(
            UserProgramEnrollmentDetailSerializer(program_list, many=True).data
        )

    @extend_schema(
        responses={200: UserProgramEnrollmentDetailSerializer},
        parameters=[id_parameter],
    )
    def retrieve(self, request, pk=None):
        """
        Retrieve a specific program enrollment.
        """
        program = Program.objects.get(pk=pk)
        enrollment = ProgramEnrollment.objects.get(user=request.user, program=program)
        serializer = UserProgramEnrollmentDetailSerializer(
            enrollment, context={"request": request}
        )
        return Response(serializer.data)

    @extend_schema(
        responses={200: UserProgramEnrollmentDetailSerializer},
        parameters=[id_parameter],
    )
    def destroy(self, request, pk=None):
        """
        Unenroll the user from this program. This is simpler than the corresponding
        function for CourseRunEnrollments; edX doesn't really know what programs
        are so there's nothing to process there.
        """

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


class PartnerSchoolViewSet(viewsets.ReadOnlyModelViewSet):
    """API view set for PartnerSchools"""

    permission_classes = [
        IsAuthenticated,
    ]

    serializer_class = PartnerSchoolSerializer
    queryset = PartnerSchool.objects.all()

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="program",
                type=int,
                description="Only return schools assigned to this program id.",
                required=False,
            )
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        """Optionally scope the list to a single program."""
        queryset = super().get_queryset()
        program_id = self.request.query_params.get("program")
        if program_id:
            try:
                program_id = int(program_id)
            except ValueError:
                msg = "program must be an integer id."
                raise ValidationError({"program": msg}) from None
            queryset = queryset.filter(programs__id=program_id).distinct()
        return queryset


def get_enrolled_program_or_404(user, program_id: int) -> Program:
    """Return a program only if the user has an active enrollment for it."""

    enrollment = get_object_or_404(
        ProgramEnrollment.objects.select_related("program"),
        user=user,
        program_id=program_id,
    )
    return enrollment.program


class ListLearnerRecordsView(APIView):
    """View to list the learner records for every program the user is enrolled in"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="learner_records_list",
        description="List the user's learner records, one per enrolled program",
        responses={200: LearnerRecordSerializer(many=True)},
    )
    def get(self, request):
        """
        Retrieve the learner record for each program the user is enrolled in.
        """
        programs = [
            enrollment.program
            for enrollment in ProgramEnrollment.objects.filter(
                user=request.user
            ).select_related("program")
        ]
        serializer = LearnerRecordSerializer(
            programs, many=True, context={"request": request}
        )
        return Response(serializer.data)


class GetLearnerRecordView(APIView):
    """View to get learner record by program ID"""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="learner_record_retrieve_by_id",
        description="Get learner record using program ID",
        responses={200: LearnerRecordSerializer},
    )
    def get(self, request, pk):
        """
        Retrieve the learner record for a specific program.
        """
        program = get_enrolled_program_or_404(request.user, pk)
        serializer = LearnerRecordSerializer(program, context={"request": request})
        return Response(serializer.data)


class LearnerRecordShareView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="learner_record_share",
        request=PartnerSchoolSerializer,
        responses={200: LearnerRecordSerializer},
    )
    def post(self, request, pk):
        """
        Sets up a sharing link for the learner's record. Returns back the entire
        learner record.
        """
        program = get_enrolled_program_or_404(request.user, pk)

        school = None

        if (
            "partnerSchool" in request.data
            and request.data["partnerSchool"] is not None
        ):
            try:
                school = partner_schools_for_program(program).get(
                    pk=request.data["partnerSchool"]
                )
            except PartnerSchool.DoesNotExist:
                return Response("Partner school not found.", status.HTTP_404_NOT_FOUND)

            (ps_share, _) = LearnerProgramRecordShare.objects.filter(
                user=request.user, program=program, partner_school=school
            ).get_or_create(user=request.user, program=program, partner_school=school)
            ps_share.is_active = True
            ps_share.save()

            send_partner_school_email.delay(ps_share.share_uuid)
        else:
            LearnerProgramRecordShare.objects.filter(
                user=request.user, program=program, partner_school=None, is_active=True
            ).get_or_create(
                user=request.user, program=program, partner_school=None, is_active=True
            )

        return Response(
            LearnerRecordSerializer(program, context={"request": request}).data
        )


class RevokeLearnerRecordShareView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="learner_record_revoke",
        request=None,  # No request body for this view
        responses={200: LearnerRecordSerializer},  # Specify the response serializer
    )
    def post(self, request, pk: int):
        """
        Disables sharing links for the learner's record. This only applies to the
        anonymous ones; shares sent to partner schools are always allowed once they
        are sent.
        """
        program = get_enrolled_program_or_404(request.user, pk)

        LearnerProgramRecordShare.objects.filter(
            user=request.user, partner_school=None, program=program
        ).update(is_active=False)

        return Response(
            LearnerRecordSerializer(program, context={"request": request}).data
        )


class LearnerRecordFromUUIDView(GenericAPIView):
    """View to get learner record from UUID"""

    permission_classes = []
    serializer_class = LearnerRecordSerializer

    @extend_schema(
        operation_id="learner_record_retrieve_by_uuid",
        description="Get learner record using share UUID",
    )
    def get(self, _, uuid):
        """
        Get learner record from UUID. Sets context to skip the partner school
        and sharing information.
        """
        record = LearnerProgramRecordShare.objects.filter(
            is_active=True, share_uuid=uuid
        ).first()

        if record is None:
            return Response([], status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(
            record.program, context={"user": record.user, "anonymous_pull": True}
        )
        return Response(serializer.data)


@permission_classes([])
class DepartmentViewSet(viewsets.ReadOnlyModelViewSet):
    """API view set for Departments"""

    serializer_class = DepartmentWithCountSerializer

    def get_queryset(self):
        return Department.objects.annotate(
            course_count=Count("courses"), program_count=Count("programs")
        )

    @extend_schema(
        operation_id="departments_retrieve_v1",
        description="Get department details - v1",
    )
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @extend_schema(
        operation_id="departments_list_v1", description="List departments - v1"
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)
