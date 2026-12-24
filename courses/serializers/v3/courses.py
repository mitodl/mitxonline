"""Courses v3 serializers"""

from __future__ import annotations

import logging

from django.conf import settings
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from courses import models
from courses.api import create_run_enrollments
from courses.exceptions import EnrollmentError
from courses.serializers.v1.base import (
    BaseCourseRunEnrollmentSerializer,
    BaseCourseRunSerializer,
    BaseCourseSerializer,
)
from courses.serializers.v3.certificates import CourseRunCertificateSerializer
from main import features

log = logging.getLogger(__name__)


@extend_schema_serializer(component_name="CourseV3")
class CourseSerializer(BaseCourseSerializer):
    """Course serializer"""

    class Meta(BaseCourseSerializer.Meta):
        fields = [
            *BaseCourseSerializer.Meta.fields,
            "include_in_learn_catalog",
            "has_live_product_page",
        ]


@extend_schema_serializer(component_name="CourseRunWithCourseV3")
class CourseRunWithCourseSerializer(BaseCourseRunSerializer):
    """CourseRun serializer"""

    course = CourseSerializer(read_only=True)
    upgrade_product_id = serializers.SerializerMethodField()
    upgrade_product_price = serializers.SerializerMethodField()
    upgrade_product_is_active = serializers.SerializerMethodField()

    def _get_upgrade_product(self, obj):
        """Return the active upgrade product only if the run is currently upgradable."""
        if not obj.is_upgradable:
            return None

        prefetched_products = getattr(obj, "prefetched_products", None)
        if prefetched_products is not None:
            return prefetched_products[0] if prefetched_products else None

        return (
            obj.products.filter(is_active=True).only("id", "price", "is_active").first()
        )

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_upgrade_product_id(self, obj):
        product = self._get_upgrade_product(obj)
        return product.id if product else None

    @extend_schema_field(
        serializers.DecimalField(max_digits=7, decimal_places=2, allow_null=True)
    )
    def get_upgrade_product_price(self, obj):
        product = self._get_upgrade_product(obj)
        return str(product.price) if product else None

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_upgrade_product_is_active(self, obj):
        product = self._get_upgrade_product(obj)
        return product.is_active if product else None

    class Meta(BaseCourseRunSerializer.Meta):
        fields = [
            *BaseCourseRunSerializer.Meta.fields,
            "upgrade_product_id",
            "upgrade_product_price",
            "upgrade_product_is_active",
            "course",
        ]


@extend_schema_serializer(component_name="CourseRunEnrollmentV3")
class CourseRunEnrollmentSerializer(BaseCourseRunEnrollmentSerializer):
    """CourseRunEnrollment model serializer"""

    run = CourseRunWithCourseSerializer(read_only=True)
    certificate = CourseRunCertificateSerializer(read_only=True, allow_null=True)

    b2b_organization_id = serializers.SerializerMethodField(read_only=True)
    b2b_contract_id = serializers.SerializerMethodField(read_only=True)
    has_course_staff_role = serializers.SerializerMethodField(read_only=True)
    # Re-enrolling reactivates the same row, so created_on doesn't move.
    enrolled_on = serializers.DateTimeField(
        source="created_on",
        read_only=True,
        help_text="When MITx Online first recorded this enrollment. Re-enrolling keeps this date.",
    )

    @extend_schema_field(serializers.BooleanField())
    def get_has_course_staff_role(self, enrollment):
        """
        Whether the user holds an Open edX course staff role on this run.

        Open edX lets these users open the courseware before the run starts, so
        the dashboard needs the same fact to decide whether to offer the link.

        Read from the annotation the viewset's queryset adds, never queried
        here: this runs once per enrollment, so a lookup would be an N+1 across
        the dashboard.

        Read directly rather than through a defaulting getattr, so a route that
        serializes an enrollment without annotating it fails instead of
        reporting False for a user who does hold the role. That makes the
        annotation an invariant of this serializer, not a convention.
        """
        return enrollment.has_course_staff_role

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_b2b_organization_id(self, enrollment):
        """Get the B2B organization ID if this enrollment is associated with a B2B contract."""
        if enrollment.b2b_contract:
            return enrollment.b2b_contract.organization_id
        return None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_b2b_contract_id(self, enrollment):
        """Get the B2B contract ID if this enrollment is associated with a B2B contract."""
        return enrollment.b2b_contract_id

    def create(self, validated_data):
        """Create a new course run enrollment."""
        user = self.context["user"]
        run_id = validated_data["run_id"]
        run = models.CourseRun.objects.filter(id=run_id).first()

        if run is None or run.b2b_only:
            raise ValidationError({"run_id": f"Invalid course run id: {run_id}"})

        successful_enrollments, _ = create_run_enrollments(
            user,
            [run],
            keep_failed_enrollments=settings.FEATURES.get(
                features.IGNORE_EDX_FAILURES, False
            ),
        )

        if not successful_enrollments:
            log.error(
                "create_run_enrollments returned no enrollments for user=%s run=%s",
                user.id,
                run.id,
            )
            raise EnrollmentError

        return successful_enrollments[0]

    class Meta(BaseCourseRunEnrollmentSerializer.Meta):
        model = models.CourseRunEnrollment
        fields = [
            *BaseCourseRunEnrollmentSerializer.Meta.fields,
            "run",
            "b2b_organization_id",
            "b2b_contract_id",
            "certificate",
            "has_course_staff_role",
            "enrolled_on",
            "active",
            "change_status",
        ]
        read_only_fields = ["active", "change_status"]
        extra_kwargs = {
            "change_status": {
                "help_text": (
                    "The last change to this enrollment, or null. A refund on a run "
                    "with a free audit track, or a deferral, keeps it active, in "
                    "audit, with that status. Re-enrolling resets it to null, so "
                    "use active to tell whether the enrollment still counts."
                )
            }
        }


@extend_schema_serializer(component_name="CourseOutlineModuleCounts")
class CourseOutlineModuleCountsSerializer(serializers.Serializer):
    """Activity counts within a course outline module."""

    videos = serializers.IntegerField()
    readings = serializers.IntegerField()
    problems = serializers.IntegerField()
    assignments = serializers.IntegerField()
    app_items = serializers.IntegerField()


@extend_schema_serializer(component_name="CourseOutlineModule")
class CourseOutlineModuleSerializer(serializers.Serializer):
    """A single module within a course outline."""

    id = serializers.CharField()
    title = serializers.CharField()
    effort_time = serializers.IntegerField()
    effort_activities = serializers.IntegerField()
    counts = CourseOutlineModuleCountsSerializer()


@extend_schema_serializer(component_name="CourseOutlineResponse")
class CourseOutlineResponseSerializer(serializers.Serializer):
    """Course outline data fetched from Open edX."""

    course_id = serializers.CharField()
    generated_at = serializers.DateTimeField()
    modules = CourseOutlineModuleSerializer(many=True)


@extend_schema_serializer(component_name="CourseVariantRunsResponse")
class CourseVariantRunsResponseSerializer(serializers.Serializer):
    """Serializer for the course variant run API."""

    id = serializers.IntegerField()
    courseruns = BaseCourseRunSerializer(many=True)


@extend_schema_serializer(component_name="EnrollmentEligibility")
class EnrollmentEligibilitySerializer(serializers.Serializer):
    """Whether a user may enroll, and a support-facing code when they may not."""

    enrollable = serializers.BooleanField()
    reason_code = serializers.CharField(
        allow_null=True,
        help_text=(
            "Null when enrollable. CS_700 when an export compliance check "
            "rejected the learner; CS_701 when their profile is missing "
            "information the check needs, or has values CyberSource rejected."
        ),
    )
    missing_fields = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "With CS_701, the profile fields to fix: empty ones, or ones "
            "CyberSource rejected as invalid."
        ),
    )
