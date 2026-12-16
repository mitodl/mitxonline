from collections import defaultdict

from django.db.models import Q
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from mitol.common.utils import now_in_utc
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from cms.serializers import ProgramPageSerializer
from courses import models
from courses.api import partner_schools_for_program
from courses.constants import LEARNER_RECORD_REQUIREMENT_NODE_TYPES
from courses.serializers.base import (
    BaseProgramRequirementTreeSerializer,
    get_thumbnail_url,
)
from courses.serializers.v1.base import (
    CourseRunCertificateSerializer,
    CourseRunGradeSerializer,
    EnrollmentModeSerializer,
)
from courses.serializers.v1.courses import (
    CourseRunEnrollmentSerializer,
    CourseWithCourseRunsSerializer,
)
from courses.serializers.v1.departments import DepartmentSerializer
from main.serializers import StrictFieldsSerializer
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE
from users.models import User


@extend_schema_serializer(component_name="V1ProgramRequirementData")
class ProgramRequirementDataSerializer(StrictFieldsSerializer):
    """Serializer for ProgramRequirement data"""

    node_type = serializers.ChoiceField(
        choices=(
            models.ProgramRequirementNodeType.OPERATOR,
            models.ProgramRequirementNodeType.COURSE,
            models.ProgramRequirementNodeType.PROGRAM,
            models.ProgramRequirementNodeType.TRACK,
        )
    )
    course = serializers.CharField(source="course_id", allow_null=True, default=None)
    required_program = serializers.CharField(
        source="required_program_id", allow_null=True, default=None
    )
    program = serializers.CharField(source="program_id", required=False)
    title = serializers.CharField(allow_null=True, default=None)
    operator = serializers.CharField(allow_null=True, default=None)
    operator_value = serializers.CharField(allow_null=True, default=None)
    elective_flag = serializers.BooleanField(allow_null=True, default=False)
    description = serializers.CharField(allow_blank=True, required=False, default="")


@extend_schema_serializer(component_name="V1ProgramRequirement")
class ProgramRequirementSerializer(StrictFieldsSerializer):
    """Serializer for a ProgramRequirement"""

    id = serializers.IntegerField(required=False, allow_null=True, default=None)
    data = ProgramRequirementDataSerializer()

    def get_fields(self):
        """Override because 'children' is a recursive structure"""
        fields = super().get_fields()
        fields["children"] = ProgramRequirementSerializer(many=True, default=[])
        return fields


class ProgramRequirementTreeSerializer(BaseProgramRequirementTreeSerializer):
    child = ProgramRequirementSerializer()


class PartnerSchoolSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.PartnerSchool
        fields = ["id", "name"]


@extend_schema_serializer(component_name="V1LearnerRecordShare")
class LearnerRecordShareRequestSerializer(serializers.Serializer):
    """Body of the learner record share request"""

    partnerSchool = serializers.IntegerField(  # noqa: N815
        required=False,
        allow_null=True,
        help_text="ID of the partner school to send the record to. "
        "Leave empty to create the anonymous share link.",
    )


class LearnerProgramRecordShareSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.LearnerProgramRecordShare
        fields = "__all__"


@extend_schema_serializer(component_name="V1ProgramSerializer")
class ProgramSerializer(serializers.ModelSerializer):
    """Program model serializer"""

    courses = serializers.SerializerMethodField()
    requirements = serializers.SerializerMethodField()
    req_tree = serializers.SerializerMethodField()
    page = serializers.SerializerMethodField()
    departments = DepartmentSerializer(many=True, read_only=True)
    enrollment_modes = EnrollmentModeSerializer(many=True, read_only=True)

    @extend_schema_field(CourseWithCourseRunsSerializer)
    def get_courses(self, instance):
        """Serializer for courses"""
        return CourseWithCourseRunsSerializer(
            [course[0] for course in instance.courses if course[0].live],
            many=True,
            context={"include_page_fields": True},
        ).data

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "required": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "integer"},
                        ]
                    },
                    "description": "List of required course IDs",
                },
                "electives": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "integer"},
                        ]
                    },
                    "description": "List of elective course IDs",
                },
            },
        }
    )
    def get_requirements(self, instance):
        return {
            "required": [course.id for course in instance.required_courses],
            "electives": [course.id for course in instance.elective_courses],
        }

    @extend_schema_field(ProgramRequirementTreeSerializer)
    def get_req_tree(self, instance):
        req_root = instance.get_requirements_root()

        if req_root is None:
            return []

        return ProgramRequirementTreeSerializer(instance=req_root).data

    @extend_schema_field(ProgramPageSerializer)
    def get_page(self, instance):
        page = instance.program_page
        if page:
            return ProgramPageSerializer(page).data
        return {"feature_image_src": get_thumbnail_url(None)}

    class Meta:
        model = models.Program
        fields = [
            "title",
            "readable_id",
            "id",
            "courses",
            "requirements",
            "req_tree",
            "page",
            "program_type",
            "departments",
            "live",
            "enrollment_modes",
        ]


@extend_schema_serializer(component_name="V1ProgramCertificate")
class ProgramCertificateSerializer(serializers.ModelSerializer):
    """ProgramCertificate model serializer"""

    class Meta:
        model = models.ProgramCertificate
        fields = ["uuid", "link"]


class UserProgramEnrollmentDetailSerializer(serializers.Serializer):
    program = ProgramSerializer()
    enrollments = CourseRunEnrollmentSerializer(many=True)
    certificate = serializers.SerializerMethodField(read_only=True)

    @extend_schema_field(ProgramCertificateSerializer(allow_null=True))
    def get_certificate(self, user_program_enrollment):
        """
        Resolve a certificate for this enrollment if it exists
        """
        certificate = user_program_enrollment.get("certificate")
        return ProgramCertificateSerializer(certificate).data if certificate else None


@extend_schema_serializer(component_name="V1LearnerRecordRequirementData")
class LearnerRecordRequirementDataSerializer(serializers.Serializer):
    """A requirement node as the learner record returns it, including the root"""

    node_type = serializers.ChoiceField(choices=LEARNER_RECORD_REQUIREMENT_NODE_TYPES)
    course = serializers.IntegerField(allow_null=True)
    required_program = serializers.IntegerField(allow_null=True)
    program = serializers.IntegerField()
    title = serializers.CharField(allow_blank=True)
    operator = serializers.CharField(allow_null=True)
    operator_value = serializers.CharField(allow_null=True)
    elective_flag = serializers.BooleanField()
    description = serializers.CharField(allow_blank=True)


@extend_schema_serializer(component_name="V1LearnerRecordRequirement")
class LearnerRecordRequirementSerializer(serializers.Serializer):
    """A node of the requirement tree. Leaf nodes have no children."""

    id = serializers.IntegerField()
    data = LearnerRecordRequirementDataSerializer()

    def get_fields(self):
        """Override because 'children' is a recursive structure"""
        fields = super().get_fields()
        fields["children"] = LearnerRecordRequirementSerializer(
            many=True, required=False
        )
        return fields


@extend_schema_serializer(component_name="V1LearnerRecordNotFound")
class LearnerRecordNotFoundSerializer(serializers.Serializer):
    """Error body for a record that does not exist or is no longer shared"""

    detail = serializers.CharField()


@extend_schema_serializer(component_name="V1LearnerRecordUser")
class LearnerRecordUserSerializer(serializers.Serializer):
    """Learner details shown on a program record"""

    name = serializers.CharField()
    email = serializers.CharField()


@extend_schema_serializer(component_name="V1LearnerRecordCourse")
class LearnerRecordCourseSerializer(serializers.Serializer):
    """A program course with the learner's best grade and latest certificate"""

    title = serializers.CharField()
    id = serializers.IntegerField()
    readable_id = serializers.CharField()
    reqtype = serializers.CharField()
    enrolled = serializers.BooleanField(
        help_text="Whether the learner has an active enrollment in a run of the course"
    )
    grade = CourseRunGradeSerializer(allow_null=True)
    certificate = CourseRunCertificateSerializer(allow_null=True)
    date_earned = serializers.DateTimeField(
        allow_null=True,
        help_text="When the latest certificate was issued, if the learner has one",
    )


@extend_schema_serializer(component_name="V1LearnerRecordProgram")
class LearnerRecordProgramSerializer(serializers.Serializer):
    """Program details shown on a program record"""

    title = serializers.CharField()
    readable_id = serializers.CharField()
    courses = LearnerRecordCourseSerializer(many=True)
    requirements = LearnerRecordRequirementSerializer(many=True)


@extend_schema_serializer(component_name="V1LearnerRecord")
class LearnerRecordSerializer(serializers.Serializer):
    """
    Gathers the various data needed to display the learner's program record.
    Pass the program you want the record for and attach the learner via context
    object.

    The declared fields only describe the output for the OpenAPI schema;
    `to_representation` builds the response itself.
    """

    user = LearnerRecordUserSerializer(
        help_text="User information including name and email",
    )
    program = LearnerRecordProgramSerializer(
        help_text="Program details including title, readable_id, courses, and requirements",
    )
    sharing = LearnerProgramRecordShareSerializer(
        many=True, help_text="Active program record shares for this user"
    )
    partner_schools = PartnerSchoolSerializer(
        many=True, help_text="List of partner schools"
    )

    def to_representation(self, instance):
        """
        Returns formatted data.

        Args:
        - instance (Program): The program to retrieve data for.
        """
        user = self.context.get("user") or getattr(
            self.context.get("request"), "user", None
        )
        if not isinstance(user, User):
            raise ValidationError("Valid user object not found")  # noqa: EM101

        program_courses = instance.courses
        course_ids = [course.id for course, _ in program_courses]

        # Fetch certificates, verified enrollments and grades for every course in
        # three queries, then pick per course in Python. Certificates are newest issued first.
        certs_by_course = defaultdict(list)
        for cert in (
            models.CourseRunCertificate.objects.filter(
                user=user, course_run__course__in=course_ids, is_revoked=False
            )
            .select_related("course_run")
            .order_by("-issue_date", "-created_on")
        ):
            certs_by_course[cert.course_run.course_id].append(cert)

        # if there are no certificates then show verified enrollment grades that either
        # certificate available date has passed or course has ended if no certificate available date
        now = now_in_utc()
        enrolled_runs_by_course = defaultdict(set)
        for course_id, run_id in models.CourseRunEnrollment.objects.filter(
            Q(user=user)
            & Q(run__course__in=[c for c in course_ids if c not in certs_by_course])
            & Q(enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE)
            & Q(change_status=None)
            & (
                Q(run__certificate_available_date__lt=now)
                | (Q(run__certificate_available_date=None) & Q(run__end_date__lt=now))
            )
        ).values_list("run__course_id", "run__id"):
            enrolled_runs_by_course[course_id].add(run_id)

        grades_by_course = defaultdict(list)
        for grade in (
            models.CourseRunGrade.objects.filter(
                user=user, course_run__course__in=course_ids
            )
            .select_related("course_run")
            .order_by("-grade")
        ):
            grades_by_course[grade.course_run.course_id].append(grade)

        enrolled_course_ids = set(
            models.CourseRunEnrollment.objects.filter(
                user=user, run__course__in=course_ids
            ).values_list("run__course_id", flat=True)
        )

        courses = []
        for course, requirement_type in program_courses:
            fmt_course = {
                "title": course.title,
                "id": course.id,
                "readable_id": course.readable_id,
                "reqtype": requirement_type,
                "enrolled": course.id in enrolled_course_ids,
                "grade": None,
                "certificate": None,
                "date_earned": None,
            }
            certs = certs_by_course.get(course.id)
            runs_ids = (
                {c.course_run_id for c in certs}
                if certs
                else enrolled_runs_by_course.get(course.id, set())
            )

            # grades are ordered highest first, so the first match is the best
            grade = next(
                (
                    g
                    for g in grades_by_course.get(course.id, [])
                    if g.course_run_id in runs_ids
                ),
                None,
            )

            if grade:
                grade_data = CourseRunGradeSerializer(grade).data
                grade_data["grade"] = round(grade_data["grade"], 2)
                fmt_course["grade"] = grade_data

            if certs:
                fmt_course["certificate"] = CourseRunCertificateSerializer(
                    certs[0]
                ).data
                fmt_course["date_earned"] = (
                    serializers.DateTimeField().to_representation(certs[0].issue_date)
                )

            courses.append(fmt_course)

        shares = models.LearnerProgramRecordShare.objects.filter(
            user=user, program=instance, is_active=True
        )
        anonymous = "anonymous_pull" in self.context

        return {
            "user": {
                "name": user.name,
                "email": user.email,
            },
            "program": {
                "title": instance.title,
                "readable_id": instance.readable_id,
                "courses": courses,
                "requirements": ProgramRequirementTreeSerializer(
                    instance.requirements_root
                ).data,
            },
            "sharing": []
            if anonymous
            else LearnerProgramRecordShareSerializer(shares, many=True).data,
            "partner_schools": []
            if anonymous
            else PartnerSchoolSerializer(
                partner_schools_for_program(instance), many=True
            ).data,
        }
