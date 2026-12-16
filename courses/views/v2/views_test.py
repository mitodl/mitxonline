"""
Tests for courses api views v2
"""

import logging
import random
import uuid
from datetime import timedelta

import pytest
import responses
import reversion
from anys import ANY_STR
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import Exists, Q
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from faker import Faker
from mitol.common.serializers import THIS_IS_NOT_AN_API
from mitol.common.utils import now_in_utc
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient

from b2b.api import create_contract_run
from b2b.factories import ContractPageFactory, OrganizationPageFactory
from b2b.models import ContractProgramItem, UserOrganization
from cms.factories import (
    CoursePageFactory,
    FlexiblePricingFormFactory,
    ProgramPageFactory,
)
from cms.models import CoursePage
from cms.serializers import ProgramPageSerializer
from compliance.api import verify_user_with_exports
from compliance.exceptions import ExportComplianceDataError, ExportComplianceError
from courses.constants import (
    ENROLL_CHANGE_STATUS_UNENROLLED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    DepartmentFactory,
    ProgramCertificateFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.models import (
    Course,
    CourseRunEnrollment,
    CoursesTopic,
    PaidProgram,
    Program,
    ProgramEnrollment,
)
from courses.serializers.utils import get_topics_from_page
from courses.serializers.v1.base import EnrollmentModeSerializer
from courses.serializers.v2.certificates import (
    CourseRunCertificateSerializer,
    ProgramCertificateSerializer,
)
from courses.serializers.v2.courses import (
    CourseRunWithCourseSerializer,
    CourseWithCourseRunsSerializer,
    _get_canonical_runs_per_tag,
)
from courses.serializers.v2.departments import (
    DepartmentWithCoursesAndProgramsSerializer,
)
from courses.serializers.v2.programs import (
    ProgramDetailSerializer,
    ProgramRequirementTreeSerializer,
    ProgramSerializer,
)
from courses.test_utils import maybe_serialize_course_cert, maybe_serialize_program_cert
from courses.utils import (
    get_enrollable_courses,
    get_unenrollable_courses,
)
from courses.views.test_utils import (
    num_queries_from_course,
    num_queries_from_department,
    num_queries_from_programs,
)
from courses.views.v2 import CourseViewSet, Pagination, ProgramFilterSet
from ecommerce.factories import OrderFactory, ProductFactory
from ecommerce.models import OrderStatus, Product
from main import features
from main.test_utils import assert_drf_json_equal, duplicate_queries_check
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]
logger = logging.getLogger(__name__)
faker = Faker()

# Ceiling for GET /api/v2/courses/. This is a per-request budget, not a
# per-course one: it must stay constant as the number of courses on the page
# grows. Tighten it as the remaining N+1s are removed; never scale it by row
# count.
COURSES_LIST_QUERY_BUDGET = 18


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("course_catalog_course_count", [100], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [12], indirect=True)
def test_get_programs(
    user_drf_client, django_assert_max_num_queries, course_catalog_data
):
    """Test the view that handles requests for all Programs"""
    course_catalog_data  # noqa: B018

    # Fetch programs after running the fixture so they're in the right order
    programs = Program.objects.order_by("title").prefetch_related("departments").all()
    program_ids = programs.values_list("title", flat=True).all()

    num_queries = num_queries_from_programs(programs, "v2")
    with django_assert_max_num_queries(num_queries) as context:
        resp = user_drf_client.get(reverse("v2:programs_api-list"))
    duplicate_queries_check(context)
    programs_data = resp.json()["results"]
    assert len(programs_data) == Pagination.page_size
    # Assert that things are in the correct order by checking the IDs
    assert [result["title"] for result in programs_data] == list(program_ids)

    for program_data in programs_data:
        program = programs.get(pk=program_data["id"])
        # Clear cached property to ensure consistent data between API and serializer
        if hasattr(program, "_courses_with_requirements_data"):
            delattr(program, "_courses_with_requirements_data")
        assert_drf_json_equal(
            program_data, ProgramDetailSerializer(program).data, ignore_order=True
        )


@pytest.mark.parametrize("course_catalog_course_count", [100], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [15], indirect=True)
def test_get_departments(
    user_drf_client, mock_context, django_assert_max_num_queries, course_catalog_data
):
    departments = DepartmentFactory.create_batch(size=10)
    empty_departments_from_fixture = []
    for department in departments:
        empty_departments_from_fixture.append(  # noqa: PERF401
            DepartmentWithCoursesAndProgramsSerializer(
                instance=department, context=mock_context
            ).data
        )
    with django_assert_max_num_queries(
        num_queries_from_department(len(departments))
    ) as context:
        resp = user_drf_client.get(reverse("v2:departments_api-list"))
    duplicate_queries_check(context)
    empty_departments_data = resp.json()
    assert_drf_json_equal(
        empty_departments_data, empty_departments_from_fixture, ignore_order=True
    )

    courses, programs, _ = course_catalog_data
    for course in courses:
        course.departments.add(random.choice(departments))  # noqa: S311
    for program in programs:
        program.departments.add(random.choice(departments))  # noqa: S311
    with django_assert_max_num_queries(
        num_queries_from_department(len(departments))
    ) as context:
        resp = user_drf_client.get(reverse("v2:departments_api-list"))
    duplicate_queries_check(context)
    departments_data = resp.json()
    departments_from_fixture = []
    for department in departments:
        departments_from_fixture.append(  # noqa: PERF401
            DepartmentWithCoursesAndProgramsSerializer(
                instance=department, context=mock_context
            ).data
        )
    assert_drf_json_equal(departments_data, departments_from_fixture, ignore_order=True)


@pytest.mark.parametrize("course_catalog_course_count", [1], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [1], indirect=True)
def test_get_program(
    user_drf_client, django_assert_max_num_queries, course_catalog_data
):
    """Test the view that handles a request for single Program"""
    _, programs, _ = course_catalog_data
    program = programs[0]
    num_queries = num_queries_from_programs([program], "v2")
    with django_assert_max_num_queries(num_queries) as context:
        resp = user_drf_client.get(
            reverse("v2:programs_api-detail", kwargs={"pk": program.id})
        )
    duplicate_queries_check(context)
    program_data = resp.json()
    assert_drf_json_equal(
        program_data,
        ProgramDetailSerializer(program, context={"include_programs": True}).data,
        ignore_order=True,
    )


def test_get_program_includes_topics_from_required_courses(user_drf_client):
    """Program detail API should return unique topics from required courses."""
    program = ProgramFactory.create()
    course1, course2 = CourseFactory.create_batch(2)

    program.add_requirement(course1)
    program.add_requirement(course2)

    topics = [CoursesTopic.objects.create(name=f"topic{num}") for num in range(3)]
    course1.page.topics.set([topics[0], topics[1]])
    course2.page.topics.set([topics[1], topics[2]])
    course1.page.save()
    course2.page.save()

    resp = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": program.id})
    )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["topics"] == [{"name": topic.name} for topic in topics]


@pytest.mark.parametrize("course_catalog_course_count", [1], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [1], indirect=True)
def test_create_program(
    user_drf_client, django_assert_max_num_queries, course_catalog_data
):
    """Test the view that handles a request to create a Program"""
    _, programs, _ = course_catalog_data
    program = programs[0]
    program_data = ProgramSerializer(program).data
    del program_data["id"]
    program_data["title"] = "New Program Title"
    request_url = reverse("v2:programs_api-list")
    with django_assert_max_num_queries(1) as context:
        resp = user_drf_client.post(request_url, program_data)
    duplicate_queries_check(context)
    assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


@pytest.mark.parametrize("course_catalog_course_count", [1], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [1], indirect=True)
def test_patch_program(
    user_drf_client, django_assert_max_num_queries, course_catalog_data
):
    """Test the view that handles a request to patch a Program"""
    _, programs, _ = course_catalog_data
    program = programs[0]
    request_url = reverse("v2:programs_api-detail", kwargs={"pk": program.id})
    with django_assert_max_num_queries(1) as context:
        resp = user_drf_client.patch(request_url, {"title": "New Program Title"})
    duplicate_queries_check(context)
    assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


@pytest.mark.parametrize("course_catalog_course_count", [1], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [1], indirect=True)
def test_delete_program(
    user_drf_client, django_assert_max_num_queries, course_catalog_data
):
    """Test the view that handles a request to delete a Program"""
    _, programs, _ = course_catalog_data
    program = programs[0]
    with django_assert_max_num_queries(1) as context:
        resp = user_drf_client.delete(
            reverse("v2:programs_api-detail", kwargs={"pk": program.id})
        )
    duplicate_queries_check(context)
    assert resp.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


def test_course_queryset_avoids_courserun_aggregate_annotations():
    """Course pagination should not aggregate over every related course run."""
    annotations = CourseViewSet().get_queryset().query.annotations

    assert isinstance(annotations["has_verified_courserun"], Exists)
    assert {"count_b2b_courseruns", "count_courseruns"}.isdisjoint(annotations)


@pytest.mark.usefixtures("course_catalog_data")
@pytest.mark.parametrize("course_catalog_course_count", [100], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [2], indirect=True)
@pytest.mark.parametrize("include_finaid", [None, True, False])
@pytest.mark.parametrize("courserun_is_enrollable", [None, True, False])
def test_get_courses(
    user_drf_client,
    mock_context,
    django_assert_max_num_queries,
    include_finaid,
    courserun_is_enrollable,
):
    """Test the view that handles requests for all Courses"""
    courses_from_fixture = []
    num_queries = 3  # django_site + content type + course count as a minimum
    params = {"page_size": 100}

    courses = (
        Course.objects.order_by("title")
        .prefetch_related("departments")
        .prefetch("programs")
    )
    if include_finaid is not None:
        mock_context["include_approved_financial_aid"] = include_finaid
        params["include_approved_financial_aid"] = include_finaid

    if courserun_is_enrollable is not None:
        params["courserun_is_enrollable"] = courserun_is_enrollable

        if courserun_is_enrollable:
            courses = get_enrollable_courses(courses)
        else:
            courses = get_unenrollable_courses(courses)

    for course in courses:
        courses_from_fixture.append(
            CourseWithCourseRunsSerializer(instance=course, context=mock_context).data
        )
        num_queries += num_queries_from_course(course, "v1")

    with django_assert_max_num_queries(num_queries) as context:
        query_count_start = len(connection.queries)
        resp = user_drf_client.get(reverse("v2:courses_api-list"), params)
        query_count_end = len(connection.queries)
        logger.info(
            f"test_get_course logged {query_count_end - query_count_start} queries"  # noqa: G004
        )
    #     This will become an assert rather than a warning in the future, for now this function is informational
    duplicate_queries_check(context)
    courses_data = resp.json()["results"]
    assert len(courses_data) == len(courses_from_fixture)
    """
    Due to the number of relations in our current course endpoint, and the potential for re-ordering of those nested
    objects, deepdiff has an ignore_order flag which I've added with an optional boolean argument to the assert_drf_json
    function.
    """
    assert_drf_json_equal(courses_data, courses_from_fixture, ignore_order=True)


@pytest.mark.parametrize("course_catalog_course_count", [1], indirect=True)
@pytest.mark.parametrize("course_catalog_program_count", [1], indirect=True)
@pytest.mark.parametrize("include_finaid", [True, False])
def test_get_course(
    user_drf_client,
    course_catalog_data,
    mock_context,
    django_assert_max_num_queries,
    include_finaid,
):
    """Test the view that handles a request for single Course"""
    courses, _, _ = course_catalog_data
    course = Course.objects.prefetch("programs").get(id=courses[0].id)
    num_queries = num_queries_from_course(course, "v2")

    if include_finaid:
        mock_context["include_approved_financial_aid"] = True

    with django_assert_max_num_queries(num_queries) as context:
        query_count_start = len(connection.queries)
        resp = user_drf_client.get(
            reverse("v2:courses_api-detail", kwargs={"pk": course.id}),
            {"include_approved_financial_aid": include_finaid},
        )
        query_count_end = len(connection.queries)
        logger.info(
            f"test_get_course logged {query_count_end - query_count_start} queries"  # noqa: G004
        )
    duplicate_queries_check(context)
    course_data = resp.json()
    course_from_fixture = dict(
        CourseWithCourseRunsSerializer(instance=course, context=mock_context).data
    )
    assert_drf_json_equal(course_data, course_from_fixture, ignore_order=True)


@pytest.mark.django_db
def test_retrievinng_single_course_by_pk_or_readable_id_includes_programs(
    user_drf_client,
):
    """
    Test that course can be requested by PK or readable_id, and either way, it
    includes program info
    """
    # Create a course and a program that includes it
    course = CourseFactory.create()
    CourseRunFactory.create(course=course)

    program = ProgramFactory.create()
    program.add_requirement(course)
    program.refresh_from_db()

    # Request the course with readable_id query param
    resp = user_drf_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": course.id}),
    )

    assert resp.status_code == status.HTTP_200_OK
    course_data = resp.json()

    # Verify that programs are included in the response
    assert "programs" in course_data
    assert course_data["programs"] is not None
    assert len(course_data["programs"]) == 1
    assert course_data["programs"][0]["id"] == program.id
    assert course_data["programs"][0]["readable_id"] == program.readable_id
    assert course_data["programs"][0]["title"] == program.title

    ## Check result is same if retrieving by readable_id:
    resp1 = user_drf_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": course.readable_id}),
    )
    resp2 = user_drf_client.get(
        reverse("v2:courses_api-list"), {"readable_id": course.readable_id}
    )

    assert resp1.json() == resp.json()
    assert resp2.json()["results"][0] == resp.json()


@pytest.mark.django_db
def test_retrieving_single_program_by_pk_or_readable_id_includes_parent_programs(
    user_drf_client,
):
    """Programs retrieved via v2 API should include parent programs when applicable."""

    # Create a child program that will be treated as a course in Learn
    child_program = ProgramFactory.create(display_mode="course")

    # Create a parent program and add the child as a required program
    parent_program = ProgramFactory.create()
    parent_program.add_requirement(child_program)
    parent_program.refresh_from_db()

    # Request the child program by primary key
    resp = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": child_program.id}),
    )

    assert resp.status_code == status.HTTP_200_OK
    program_data = resp.json()

    # Verify that parent programs are included in the response
    assert "programs" in program_data
    assert program_data["programs"] is not None
    assert len(program_data["programs"]) == 1
    assert program_data["programs"][0]["id"] == parent_program.id
    assert program_data["programs"][0]["readable_id"] == parent_program.readable_id
    assert program_data["programs"][0]["title"] == parent_program.title

    # Check result is same if retrieving by readable_id or via list filter
    resp_by_readable = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": child_program.readable_id}),
    )
    resp_list = user_drf_client.get(
        reverse("v2:programs_api-list"), {"readable_id": child_program.readable_id}
    )

    assert resp_by_readable.json() == program_data
    assert resp_list.json()["results"][0] == program_data


@pytest.mark.django_db
def test_filter_with_org_id_anonymous():
    org = OrganizationPageFactory(name="Test Org")

    client = APIClient()

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    assert response.data["results"] == []


def test_courses_list_certificate_available_gated_via_annotation():
    """
    certificate_available in the list endpoint must reflect the annotated
    has_live_certificate_page queryset field, not just the model flag, since
    the list serializer never falls back to the (N+1-prone) certificate_page
    property.
    """
    client = APIClient()
    course = CourseRunFactory.create().course

    response = client.get(reverse("v2:courses_api-list"))
    result = next(r for r in response.data["results"] if r["id"] == course.id)
    assert result["certificate_available"] is True

    course.page.certificate_page.delete()
    response = client.get(reverse("v2:courses_api-list"))
    result = next(r for r in response.data["results"] if r["id"] == course.id)
    assert result["certificate_available"] is False


def test_programs_list_certificate_available_gated_via_annotation():
    """certificate_available in the program list endpoint must reflect certificates_disabled and the live certificate page."""
    client = APIClient()
    program = ProgramFactory.create()

    response = client.get(reverse("v2:programs_api-list"))
    result = next(r for r in response.data["results"] if r["id"] == program.id)
    assert result["certificate_available"] is True

    program.certificates_disabled = True
    program.save()
    response = client.get(reverse("v2:programs_api-list"))
    result = next(r for r in response.data["results"] if r["id"] == program.id)
    assert result["certificate_available"] is False


@pytest.mark.django_db
def test_filter_with_org_id_returns_contracted_course(
    mocker, contract_ready_course, mock_course_run_clone
):
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    titles = [result["title"] for result in response.data["results"]]
    assert course.title in titles
    assert unrelated_course.title not in titles


@pytest.mark.django_db
def test_filter_with_org_id_user_not_associated_with_org_returns_no_courses(
    contract_ready_course, mock_course_run_clone
):
    org = OrganizationPageFactory(name="Test Org")
    user = UserFactory()
    contract = ContractPageFactory(organization=org, active=True)
    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    titles = [result["title"] for result in response.data["results"]]
    assert course.title not in titles
    assert unrelated_course.title not in titles


@pytest.mark.django_db
def test_filter_with_org_id_multiple_courses_same_org(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by org_id returns all contracted courses for that org"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    # Create multiple courses for the same org
    (course1, _) = contract_ready_course
    create_contract_run(contract, course1)

    course2 = CourseFactory()
    CourseRunFactory(
        course=course2, is_source_run=True, language="en", is_primary_language=True
    )
    create_contract_run(contract, course2)

    course3 = CourseFactory()
    CourseRunFactory(
        course=course3, is_source_run=True, language="en", is_primary_language=True
    )
    create_contract_run(contract, course3)

    # Create unrelated course (no contract_run - should not appear in results)
    unrelated_course = CourseFactory()
    CourseRunFactory(course=unrelated_course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    course_ids = [result["id"] for result in response.data["results"]]
    assert course1.id in course_ids
    assert course2.id in course_ids
    assert course3.id in course_ids
    assert unrelated_course.id not in course_ids
    assert len(course_ids) == 3


@pytest.mark.django_db
def test_filter_with_org_id_inactive_contract_excluded(
    contract_ready_course, mock_course_run_clone
):
    """Test that courses from inactive contracts are not returned"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    contract.active = False
    contract.save()

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    assert response.data["results"] == []


@pytest.mark.django_db
def test_filter_with_org_id_multiple_orgs(contract_ready_course, mock_course_run_clone):
    """Test that filtering by org_id returns courses only for that specific org"""
    org1 = OrganizationPageFactory(name="Test Org 1")
    org2 = OrganizationPageFactory(name="Test Org 2")
    contract1 = ContractPageFactory(organization=org1, active=True)
    contract2 = ContractPageFactory(organization=org2, active=True)

    user = UserFactory()
    user.b2b_organizations.add(org1, org2)
    user.b2b_contracts.add(contract1, contract2)
    user.refresh_from_db()

    (course1, _) = contract_ready_course
    create_contract_run(contract1, course1)

    course2 = CourseFactory()
    CourseRunFactory(
        course=course2, is_source_run=True, language="en", is_primary_language=True
    )
    create_contract_run(contract2, course2)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")

    # Filter for org1
    response = client.get(url, {"org_id": org1.id})
    course_ids = [result["id"] for result in response.data["results"]]
    assert course1.id in course_ids
    assert course2.id not in course_ids

    # Filter for org2
    response = client.get(url, {"org_id": org2.id})
    course_ids = [result["id"] for result in response.data["results"]]
    assert course2.id in course_ids
    assert course1.id not in course_ids


@pytest.mark.django_db
def test_filter_with_org_id_user_in_org_but_no_contract(
    contract_ready_course, mock_course_run_clone
):
    """Test that user in org can see org's contracted courses"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    # User is in org but NOT added to contract
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    titles = [result["title"] for result in response.data["results"]]
    assert course.title in titles


@pytest.mark.django_db
def test_filter_with_org_id_nonexistent_org_id(user_drf_client):
    """Test that filtering with a nonexistent org_id returns no results"""
    course = CourseFactory(title="Test Course")
    CourseRunFactory(course=course)

    url = reverse("v2:courses_api-list")
    response = user_drf_client.get(url, {"org_id": 99999})

    assert response.data["results"] == []


@pytest.mark.django_db
def test_filter_with_org_id_returns_detail_view(
    contract_ready_course, mock_course_run_clone
):
    """Test that org_id filter works on detail view endpoint"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-detail", kwargs={"pk": course.id})
    response = client.get(url, {"org_id": org.id})

    assert response.status_code == status.HTTP_200_OK
    assert response.data["id"] == course.id
    assert response.data["title"] == course.title


@pytest.mark.django_db
def test_filter_with_org_id_detail_view_unauthorized_user(
    contract_ready_course, mock_course_run_clone
):
    """Test that org_id filter prevents unauthorized users from viewing contracted courses"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    # User NOT added to org
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-detail", kwargs={"pk": course.id})
    response = client.get(url, {"org_id": org.id})

    # User doesn't have access to this org, so should get 404
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_filter_with_org_id_respects_course_live_status(
    contract_ready_course, mock_course_run_clone
):
    """Test that org_id filter returns contracted courses regardless of live status"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    # Make course page not live - org_id filter doesn't filter by live status
    course.page.live = False
    course.page.save()

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    # Course should appear even though it's not live
    course_ids = [result["id"] for result in response.data["results"]]
    assert course.id in course_ids


@pytest.mark.django_db
def test_filter_with_org_id_pagination(contract_ready_course, mock_course_run_clone):
    """Test that org_id filter works correctly with pagination"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course1, _) = contract_ready_course
    create_contract_run(contract, course1)

    # Create more courses to test pagination
    for i in range(15):
        course = CourseFactory(title=f"Org Course {i}")
        CourseRunFactory(
            course=course, is_source_run=True, language="en", is_primary_language=True
        )
        create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id, "page_size": 5})

    assert response.status_code == status.HTTP_200_OK
    assert response.data["count"] >= 15
    assert len(response.data["results"]) == 5
    assert "next" in response.data
    assert response.data["next"] is not None


@pytest.mark.django_db
def test_filter_with_org_id_combined_with_other_filters(
    contract_ready_course, mock_course_run_clone
):
    """Test that org_id filter can be combined with other filters"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course1, _) = contract_ready_course
    create_contract_run(contract, course1)

    course2 = CourseFactory()
    CourseRunFactory(
        course=course2, is_source_run=True, language="en", is_primary_language=True
    )
    create_contract_run(contract, course2)

    unrelated_course = CourseFactory()
    CourseRunFactory(course=unrelated_course)

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    # Filter by org_id and specific course readable_id
    response = client.get(url, {"org_id": org.id, "readable_id": course1.readable_id})

    assert response.status_code == status.HTTP_200_OK
    course_ids = [result["id"] for result in response.data["results"]]
    assert course1.id in course_ids
    assert course2.id not in course_ids
    assert unrelated_course.id not in course_ids


@pytest.mark.django_db
def test_filter_without_org_id_authenticated_user(user_drf_client):
    course_with_contract = CourseFactory(title="Contract Course")
    contract = ContractPageFactory(active=True)
    CourseRunFactory(course=course_with_contract, b2b_contracts=[contract])

    course_no_contract = CourseFactory(title="No Contract Course")
    CourseRunFactory(course=course_no_contract)

    url = reverse("v2:courses_api-list")
    response = user_drf_client.get(url)

    titles = [result["title"] for result in response.data["results"]]

    assert course_no_contract.title in titles
    assert course_with_contract.title in titles


@pytest.mark.django_db
def test_filter_by_org_id_with_contracted_user(
    contract_ready_course, mock_course_run_clone
):
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_contracts.add(contract)

    program_with_contract = ProgramFactory.create()
    (course, _) = contract_ready_course
    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    # Unrelated program (should not be included)
    ProgramFactory()

    client = APIClient()
    client.force_authenticate(user=user)
    url = reverse("v2:programs_api-list")
    response = client.get(url, {"org_id": org.id})

    assert program_with_contract.title in [
        program["title"] for program in response.data["results"]
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("factory", "url_name"),
    [
        (ProgramFactory, "v2:programs_api-list"),
        (CourseFactory, "v2:courses_api-list"),
    ],
)
def test_filter_by_multiple_ids(user_drf_client, factory, url_name):
    """A comma-separated id filter returns each of the objects it names"""
    first, second, _other = factory.create_batch(3)

    response = user_drf_client.get(reverse(url_name), {"id": f"{first.id},{second.id}"})

    assert {result["id"] for result in response.data["results"]} == {
        first.id,
        second.id,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("param", ["org_id", "contract_id"])
def test_filter_by_org_or_contract_includes_nested_programs(param):
    """
    Filtering by org or contract also returns the programs nested in the
    contract's programs, including b2b-only ones, but no other b2b-only program.
    """
    org = OrganizationPageFactory()
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    UserOrganization.objects.create(user=user, organization=org)
    user.b2b_contracts.add(contract)

    program = ProgramFactory.create(b2b_only=True)
    module = ProgramFactory.create(b2b_only=True)
    program.add_program_requirement(module)
    ContractProgramItem(contract=contract, program=program).save(skip_run_creation=True)
    unrelated = ProgramFactory.create(b2b_only=True)

    client = APIClient()
    client.force_authenticate(user=user)
    response = client.get(
        reverse("v2:programs_api-list"),
        {param: org.id if param == "org_id" else contract.id},
    )

    ids = {result["id"] for result in response.data["results"]}
    assert {program.id, module.id} <= ids
    assert unrelated.id not in ids


@pytest.mark.django_db
def test_filter_by_org_id_without_contract_access(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by org_id does nothing if the user isn't in the org"""
    org = OrganizationPageFactory()
    user = UserFactory()

    program_with_contract = ProgramFactory()
    (course, _) = contract_ready_course
    contract = ContractPageFactory(active=True, organization=org)
    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    # Another program without contract (should be included)
    public_program = ProgramFactory()

    request = Request(RequestFactory().get("v2:programs_api-list", {"org_id": org.id}))
    request.user = user  # Not associated with org

    filterset = ProgramFilterSet(
        data={"org_id": org.id},
        queryset=Program.objects.all(),
        request=request,
    )

    filtered = filterset.qs
    assert public_program in filtered
    assert program_with_contract in filtered
    assert filtered.count() == 2


@pytest.mark.django_db
def test_filter_by_org_id_unauthenticated_user(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by org_id does nothing if the user is unauthenticated"""
    org = OrganizationPageFactory()

    program_with_contract = ProgramFactory()
    (course, _) = contract_ready_course
    contract = ContractPageFactory(active=True, organization=org)

    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    public_program = ProgramFactory()

    request = Request(RequestFactory().get("v2:programs_api-list", {"org_id": org.id}))
    request.user = AnonymousUser()

    filterset = ProgramFilterSet(
        data={"org_id": org.id},
        queryset=Program.objects.all(),
        request=request,
    )

    filtered = filterset.qs
    assert public_program in filtered
    assert program_with_contract in filtered
    assert filtered.count() == 2


@pytest.mark.django_db
def test_next_run_id_with_org_filter(  # noqa: PLR0915
    mock_course_run_clone,
    contract_ready_course,
):
    """
    Test that next_run_id returns the correct value according to the org filter.

    If the org filter is not specified, we should get a next_run_id that only
    considers non-B2B course runs.
    If the org filter _is_ specified, we should get the next valid run for the
    current user.
    """

    api_client = APIClient()
    orgs = []

    org = OrganizationPageFactory.create()
    org.org_key = "Org1"
    org.name = "Test Org 1"
    org.save()
    orgs.append(org)
    org = OrganizationPageFactory.create()
    org.org_key = "Org2"
    org.name = "Test Org 2"
    org.save()
    orgs.append(org)

    contract = ContractPageFactory.create(organization=orgs[0])
    second_contract = ContractPageFactory.create(organization=orgs[1])
    third_contract_first_org = ContractPageFactory.create(organization=orgs[0])
    test_user = UserFactory()
    test_user.b2b_organizations.add(contract.organization)
    test_user.b2b_contracts.add(contract)
    test_user.save()
    test_user.refresh_from_db()
    auth_api_client = APIClient()
    auth_api_client.force_authenticate(user=test_user)

    one_month_prior = now_in_utc() - timedelta(days=31)
    one_month_ahead = now_in_utc() + timedelta(days=31)

    b2b_course, _ = contract_ready_course
    regular_course_run = CourseRunFactory(
        start_date=one_month_prior,
        enrollment_start=one_month_prior,
        course=b2b_course,
    )

    # make the B2B run start a day further away from now than the regular run
    # if this weren't a B2B run, then that would give it precedence
    [
        (b2b_run, _),
    ] = create_contract_run(contract, b2b_course)
    b2b_run.start_date = one_month_prior - timedelta(days=1)
    b2b_run.enrollment_start = one_month_prior - timedelta(days=1)
    b2b_run.save()

    # first, test to make sure we get the regular run's ID
    resp = api_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": b2b_course.id}),
    )

    assert resp.status_code < 300
    resp_course = resp.json()
    assert resp_course["next_run_id"] == regular_course_run.id

    # if the regular run is in the future, we shouldn't get anything
    regular_course_run.enrollment_start = one_month_ahead
    regular_course_run.save()

    resp = api_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": b2b_course.id}),
    )

    assert resp.status_code < 300
    resp_course = resp.json()
    assert not resp_course["next_run_id"]
    assert b2b_run.enrollment_start < regular_course_run.enrollment_start

    # now, test with the org filter
    # we should get the B2B run
    url = reverse(
        "v2:courses_api-detail",
        kwargs={"pk": b2b_course.id},
    )

    resp = auth_api_client.get(f"{url}?org_id={contract.organization.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert resp_course["next_run_id"] == b2b_run.id

    # kick the B2B run into the future and now we should get nothing again
    b2b_run.enrollment_start = one_month_ahead
    b2b_run.save()

    resp = auth_api_client.get(f"{url}?org_id={contract.organization.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert not resp_course["next_run_id"]

    # put the first run's date back
    b2b_run.start_date = one_month_prior - timedelta(days=1)
    b2b_run.enrollment_start = one_month_prior - timedelta(days=1)
    b2b_run.save()

    # create a run for the other org, same course, and starting before b2b_run
    second_eligible_b2b_run = CourseRunFactory.create(
        b2b_contracts=[third_contract_first_org],
        b2b_only=True,
        start_date=one_month_prior - timedelta(days=5),
        enrollment_start=one_month_prior - timedelta(days=5),
        course=b2b_run.course,
    )
    second_eligible_b2b_run.b2b_contracts.add(third_contract_first_org)

    # we're not in this contract so we should get the b2b_run id next
    resp = auth_api_client.get(f"{url}?org_id={contract.organization.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert resp_course["next_run_id"] == b2b_run.id

    # add to the other contract
    test_user.b2b_contracts.add(third_contract_first_org)
    test_user.save()

    # we should now get the second eligible run - our user is in both contracts
    resp = auth_api_client.get(f"{url}?org_id={contract.organization.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert resp_course["next_run_id"] == second_eligible_b2b_run.id

    # same test as above, but filter on contract ID

    resp = auth_api_client.get(f"{url}?contract_id={contract.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert resp_course["next_run_id"] == b2b_run.id

    # kick the B2B run into the future and now we should get nothing again
    b2b_run.enrollment_start = one_month_ahead
    b2b_run.save()

    resp = auth_api_client.get(f"{url}?contract_id={contract.id}")

    assert resp.status_code < 300
    resp_course = resp.json()
    assert not resp_course["next_run_id"]

    # finally, make a new contract and don't assign the user to it.
    # we should get a 404, since we're filtering on an org we're not in.

    [
        (second_b2b_run, _),
    ] = create_contract_run(second_contract, b2b_course)
    second_b2b_run.enrollment_start = one_month_prior
    second_b2b_run.save()

    resp = auth_api_client.get(f"{url}?org_id={second_contract.organization.id}")

    assert resp.status_code == 404


@pytest.mark.skip_nplusone_check
def test_user_enrollments_b2b_organization_filter(user_drf_client, user):
    """Test that user enrollments can be filtered by B2B organization ID"""

    org = OrganizationPageFactory.create()
    contract = ContractPageFactory.create(organization=org)

    regular_course = CourseFactory.create()
    regular_run = CourseRunFactory.create(course=regular_course)

    b2b_course = CourseFactory.create()
    b2b_run = CourseRunFactory.create(course=b2b_course, b2b_contracts=[contract])

    CourseRunEnrollmentFactory.create(user=user, run=regular_run)
    b2b_enrollment = CourseRunEnrollmentFactory.create(
        user=user, run=b2b_run, b2b_contract=contract
    )

    resp = user_drf_client.get(reverse("v2:user-enrollments-api-list"))
    assert resp.status_code == status.HTTP_200_OK
    assert len(resp.json()) == 2

    resp = user_drf_client.get(
        reverse("v2:user-enrollments-api-list"), {"org_id": org.id}
    )
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert len(data) == 1
    assert data[0]["id"] == b2b_enrollment.id
    assert data[0]["b2b_organization_id"] == org.id
    assert data[0]["b2b_contract_id"] == contract.id

    resp = user_drf_client.get(
        reverse("v2:user-enrollments-api-list"), {"org_id": 99999}
    )
    assert resp.status_code == status.HTTP_200_OK
    assert len(resp.json()) == 0


@pytest.mark.parametrize("b2b_only", [True, False])
def test_user_enrollments_create_b2b_run_v2(mocker, user_drf_client, user, b2b_only):
    """
    v2 enrollments API should reject B2B-only course runs, but a run that is
    attached to a contract and not B2B-only is still publicly enrollable.
    """
    mock_edx_client = mocker.patch("openedx.api.get_edx_api_service_client")
    mock_edx_client.return_value.enrollments.create_student_enrollment.return_value.is_active = True
    contract = ContractPageFactory.create()
    course = CourseFactory.create()
    run = CourseRunFactory.create(
        course=course, b2b_only=b2b_only, b2b_contracts=[contract]
    )

    resp = user_drf_client.post(
        reverse("v2:user-enrollments-api-list"), data={"run_id": run.id}
    )

    if b2b_only:
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert resp.json() == {"errors": {"run_id": f"Invalid course run id: {run.id}"}}
        assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()
    else:
        assert resp.status_code == status.HTTP_201_CREATED
        assert CourseRunEnrollment.objects.filter(
            user=user, run=run, active=True
        ).exists()


def test_user_enrollments_create_closed_run_invalid_v2(user_drf_client, user):
    """v2 enrollments API should reject runs that are outside their enrollment window."""
    course = CourseFactory.create()
    run = CourseRunFactory.create(course=course, past_enrollment_end=True)

    resp = user_drf_client.post(
        reverse("v2:user-enrollments-api-list"), data={"run_id": run.id}
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "errors": {"run_id": f"Course run is not open for enrollment: {run.id}"}
    }
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_user_enrollments_create_closed_run_existing_enrollment_v2(
    mocker, user_drf_client, user
):
    """
    A learner who already holds an active seat isn't blocked by a closed window.

    The window governs getting into a run; mode changes and idempotent retries
    for an existing enrollment must keep working after it closes.
    """
    course = CourseFactory.create()
    run = CourseRunFactory.create(course=course, past_enrollment_end=True)
    enrollment = CourseRunEnrollmentFactory.create(user=user, run=run, active=True)
    patched_enroll = mocker.patch(
        "courses.serializers.v2.courses.create_run_enrollments",
        return_value=([enrollment], True),
    )

    resp = user_drf_client.post(
        reverse("v2:user-enrollments-api-list"), data={"run_id": run.id}
    )

    assert resp.status_code == status.HTTP_201_CREATED
    patched_enroll.assert_called_once()


def test_user_enrollments_create_export_compliance_blocked_v2(
    mocker, user_drf_client, user
):
    """v2 enrollments API should fail closed when the export compliance check rejects the user."""
    run = CourseRunFactory.create()
    exc = ExportComplianceError(user, "REJECT", "102")
    mocker.patch(
        "courses.serializers.v2.courses.create_run_enrollments",
        side_effect=exc,
    )
    resp = user_drf_client.post(
        reverse("v2:user-enrollments-api-list"), data={"run_id": run.id}
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "detail": "Unable to complete enrollment. Error code: CS_700.",
        "reason_code": "CS_700",
    }
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_user_enrollments_create_export_compliance_missing_data_v2(
    mocker, user_drf_client, user
):
    """Missing profile data carries the fixable-data code and the fields to fix."""
    run = CourseRunFactory.create()
    exc = ExportComplianceDataError(user, ["country"])
    mocker.patch(
        "courses.serializers.v2.courses.create_run_enrollments",
        side_effect=exc,
    )
    resp = user_drf_client.post(
        reverse("v2:user-enrollments-api-list"), data={"run_id": run.id}
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "detail": "Unable to complete enrollment. Error code: CS_701.",
        "reason_code": "CS_701",
        "missing_fields": ["country"],
    }
    assert not CourseRunEnrollment.objects.filter(user=user, run=run).exists()


def test_program_filter_for_b2b_org(user, mock_course_run_clone):
    """Test that filtering programs by org works as expected."""

    org = OrganizationPageFactory.create()
    contract = ContractPageFactory.create(organization=org)

    regular_program = ProgramFactory.create()
    b2b_program = ProgramFactory.create(b2b_only=True)

    regular_course = CourseFactory.create()
    CourseRunFactory.create(course=regular_course)
    regular_program.add_requirement(regular_course)
    regular_program.save()

    b2b_course = CourseFactory.create()
    CourseRunFactory.create(
        course=b2b_course, is_source_run=True, language="en", is_primary_language=True
    )
    b2b_program.add_requirement(b2b_course)
    b2b_program.add_requirement(regular_course)
    b2b_program.b2b_only = True
    b2b_program.save()

    contract.add_program_courses(b2b_program)
    contract.save()

    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.save()

    client = APIClient()
    client.force_authenticate(user=user)

    resp = client.get(reverse("v2:programs_api-list"))
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == regular_program.id

    resp = client.get(reverse("v2:programs_api-list"), data={"org_id": org.id})
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == b2b_program.id

    resp = client.get(reverse("v2:programs_api-detail", kwargs={"pk": b2b_program.id}))
    assert resp.status_code == status.HTTP_404_NOT_FOUND

    resp = client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": b2b_program.id}),
        data={"org_id": org.id},
    )
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["id"] == b2b_program.id


def test_program_filter_multiple_ids(user_drf_client):
    """Test that filtering programs by multiple IDs works as expected."""
    # Create several programs
    program1 = ProgramFactory.create(title="Program 1")
    program2 = ProgramFactory.create(title="Program 2")
    program3 = ProgramFactory.create(title="Program 3")
    program4 = ProgramFactory.create(title="Program 4")

    # Test fetching multiple programs by IDs
    resp = user_drf_client.get(
        reverse("v2:programs_api-list"),
        data={"id": f"{program1.id},{program3.id},{program4.id}"},
    )
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["count"] == 3

    # Extract IDs from response
    returned_ids = [result["id"] for result in data["results"]]

    # Verify that only the requested programs are returned
    assert program1.id in returned_ids
    assert program2.id not in returned_ids
    assert program3.id in returned_ids
    assert program4.id in returned_ids

    # Test with single ID (should still work)
    resp = user_drf_client.get(
        reverse("v2:programs_api-list"), data={"id": str(program2.id)}
    )
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["count"] == 1
    assert data["results"][0]["id"] == program2.id

    # Test with non-existent ID
    resp = user_drf_client.get(reverse("v2:programs_api-list"), data={"id": "99999"})
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["count"] == 0


def test_get_course_certificate():
    """
    Test that the get_course_certificate handles valid, invalid, and not-found
    """
    courseware_page = CoursePageFactory.create()
    cert_page = courseware_page.certificate_page
    cert_page.save_revision()  # we need at least one
    certificate = CourseRunCertificateFactory.create(
        certificate_page_revision=cert_page.revisions.last(),
        past_issue_date=True,
    )

    client = APIClient()
    resp = client.get(
        reverse("v2:course_certificates_api-detail", kwargs={"uuid": certificate.uuid})
    )
    assert resp.status_code == status.HTTP_200_OK
    assert (
        resp.data
        == CourseRunCertificateSerializer(
            certificate, context={"skip_prefetch_checks": THIS_IS_NOT_AN_API}
        ).data
    )

    resp404 = client.get(
        reverse("v2:course_certificates_api-detail", kwargs={"uuid": uuid.uuid4()})
    )
    assert resp404.status_code == status.HTTP_404_NOT_FOUND


def test_get_course_certificate_future_issue_date():
    """Test that get_course_certificate returns 404 for certificates with a future issue_date."""
    courseware_page = CoursePageFactory.create()
    cert_page = courseware_page.certificate_page
    cert_page.save_revision()
    certificate = CourseRunCertificateFactory.create(
        certificate_page_revision=cert_page.revisions.last(),
        future_issue_date=True,
    )
    client = APIClient()
    resp = client.get(
        reverse("v2:course_certificates_api-detail", kwargs={"uuid": certificate.uuid})
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_get_program_certificate():
    """
    Test that the get_course_certificate handles valid, invalid, and not-found
    """
    courseware_page = ProgramPageFactory.create()
    cert_page = courseware_page.certificate_page
    cert_page.save_revision()  # we need at least one
    certificate = ProgramCertificateFactory.create(
        certificate_page_revision=cert_page.revisions.last(),
        past_issue_date=True,
    )

    client = APIClient()
    resp = client.get(
        reverse("v2:program_certificates_api-detail", kwargs={"uuid": certificate.uuid})
    )
    assert resp.status_code == status.HTTP_200_OK
    assert resp.data == ProgramCertificateSerializer(certificate).data

    resp404 = client.get(
        reverse("v2:program_certificates_api-detail", kwargs={"uuid": uuid.uuid4()})
    )
    assert resp404.status_code == status.HTTP_404_NOT_FOUND


def test_get_program_certificate_future_issue_date():
    """Test that get_program_certificate returns 404 for certificates with a future issue_date."""
    courseware_page = ProgramPageFactory.create()
    cert_page = courseware_page.certificate_page
    cert_page.save_revision()
    certificate = ProgramCertificateFactory.create(
        certificate_page_revision=cert_page.revisions.last(),
        future_issue_date=True,
    )
    client = APIClient()
    resp = client.get(
        reverse("v2:program_certificates_api-detail", kwargs={"uuid": certificate.uuid})
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_program_enrollments_future_program_cert(user_drf_client, user):
    """
    Test that v2 program enrollments returns null for a ProgramCertificate with a
    future issue_date, treating it as though no certificate exists.
    """
    program_page = ProgramPageFactory.create()
    program = program_page.program
    ProgramEnrollmentFactory.create(user=user, program=program)
    ProgramCertificateFactory.create(
        user=user,
        program=program,
        future_issue_date=True,
    )

    resp = user_drf_client.get(reverse("v2:user_program_enrollments_api-list"))
    assert resp.status_code == status.HTTP_200_OK

    enrollment_data = next(e for e in resp.json() if e["program"]["id"] == program.id)
    assert enrollment_data["certificate"] is None


def test_program_enrollments_future_course_cert(user_drf_client, user):
    """
    Test that v2 program enrollments returns null for a CourseRunCertificate with a
    future issue_date in the nested course run enrollment, treating it as though no
    certificate exists.
    """
    program = ProgramFactory.create()
    course = CourseFactory.create()
    run = CourseRunFactory.create(course=course)
    program.add_requirement(course)

    ProgramEnrollmentFactory.create(user=user, program=program)
    run_enrollment = CourseRunEnrollmentFactory.create(user=user, run=run)
    CourseRunCertificateFactory.create(
        user=user,
        course_run=run,
        future_issue_date=True,
    )

    resp = user_drf_client.get(reverse("v2:user_program_enrollments_api-list"))
    assert resp.status_code == status.HTTP_200_OK

    enrollment_data = next(e for e in resp.json() if e["program"]["id"] == program.id)
    run_enrollment_data = next(
        e for e in enrollment_data["enrollments"] if e["id"] == run_enrollment.id
    )
    assert run_enrollment_data["certificate"] is None


@pytest.mark.django_db
def test_filter_by_contract_id_with_contracted_user(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by contract_id returns only programs in that contract for authorized users"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_contracts.add(contract)

    program_with_contract = ProgramFactory.create()
    (course, _) = contract_ready_course
    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    # Unrelated program (should not be included)
    ProgramFactory()

    client = APIClient()
    client.force_authenticate(user=user)
    url = reverse("v2:programs_api-list")
    response = client.get(url, {"contract_id": contract.id})

    assert program_with_contract.title in [
        program["title"] for program in response.data["results"]
    ]


@pytest.mark.django_db
def test_filter_by_contract_id_without_contract_access(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by contract_id returns only non-B2B programs if user doesn't have access"""
    org = OrganizationPageFactory()
    user = UserFactory()

    program_with_contract = ProgramFactory()
    (course, _) = contract_ready_course
    contract = ContractPageFactory(active=True, organization=org)
    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    # Another program without contract (should be included)
    public_program = ProgramFactory()

    request = Request(
        RequestFactory().get("v2:programs_api-list", {"contract_id": contract.id})
    )
    request.user = user  # Not associated with contract

    filterset = ProgramFilterSet(
        data={"contract_id": contract.id},
        queryset=Program.objects.all(),
        request=request,
    )

    filtered = filterset.qs
    assert public_program in filtered
    assert program_with_contract in filtered
    assert filtered.count() == 2


@pytest.mark.django_db
def test_filter_by_contract_id_unauthenticated_user(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering by contract_id returns only non-B2B programs if user is unauthenticated"""
    org = OrganizationPageFactory()

    program_with_contract = ProgramFactory()
    (course, _) = contract_ready_course
    contract = ContractPageFactory(active=True, organization=org)

    program_with_contract.add_requirement(course)
    program_with_contract.refresh_from_db()

    contract.add_program_courses(program_with_contract)

    public_program = ProgramFactory()

    request = Request(
        RequestFactory().get("v2:programs_api-list", {"contract_id": contract.id})
    )
    request.user = AnonymousUser()

    filterset = ProgramFilterSet(
        data={"contract_id": contract.id},
        queryset=Program.objects.all(),
        request=request,
    )

    filtered = filterset.qs
    assert public_program in filtered
    assert program_with_contract in filtered
    assert filtered.count() == 2


@pytest.mark.django_db
def test_filter_programs_by_org_and_contract_no_duplicates(
    contract_ready_course, mock_course_run_clone
):
    """Filtering by both org_id and contract_id should not return duplicate programs."""

    org = OrganizationPageFactory()
    user = UserFactory()
    user.b2b_organizations.add(org)

    # Two active contracts for the same organization
    contract_primary = ContractPageFactory(active=True, organization=org)
    contract_other = ContractPageFactory(active=True, organization=org)

    # User only has access to the primary contract
    user.b2b_contracts.add(contract_primary)

    # Program shared by both contracts
    program = ProgramFactory()
    (course, _) = contract_ready_course
    program.add_requirement(course)
    program.refresh_from_db()

    contract_primary.add_program_courses(program)
    contract_other.add_program_courses(program)

    request = Request(
        RequestFactory().get(
            "v2:programs_api-list",
            {"org_id": org.id, "contract_id": contract_primary.id},
        )
    )
    request.user = user

    filterset = ProgramFilterSet(
        data={"org_id": org.id, "contract_id": contract_primary.id},
        queryset=Program.objects.all(),
        request=request,
    )

    filtered = list(filterset.qs)
    # The shared program should only appear once
    assert program in filtered
    assert len(filtered) == 1


@pytest.mark.django_db
@pytest.mark.usefixtures("mock_course_run_clone")
def test_filter_courses_with_contract_id_authenticated_user(make_contract_ready_course):
    """Test that filtering courses by contract_id returns contracted courses for authorized users"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    courses = [make_contract_ready_course()[0] for _ in range(5)]

    for course in courses:
        create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"contract_id": contract.id})

    titles = [result["title"] for result in response.data["results"]]
    for course in courses:
        assert course.title in titles
    assert unrelated_course.title not in titles

    # Test that the contract runs are filtered according to the contract ID as well

    other_contract = ContractPageFactory(organization=org, active=True)
    unrelated_course_runs = [
        CourseRunFactory(course=course, b2b_contracts=[other_contract])
        for course in courses
    ]

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"contract_id": contract.id})

    test_course_runs = [
        (
            run["courseware_id"]
            for run in test_course["courseruns"]
            if test_course["id"] == course.id
        )
        for test_course in response.data["results"]
    ]

    for unrelated_course_run in unrelated_course_runs:
        assert unrelated_course_run.courseware_id not in test_course_runs


@pytest.mark.django_db
def test_filter_courses_with_contract_id_no_access(
    contract_ready_course, mock_course_run_clone
):
    """Test that filtering courses by contract_id returns no courses if user lacks access"""
    org = OrganizationPageFactory(name="Test Org")
    user = UserFactory()
    contract = ContractPageFactory(organization=org, active=True)
    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"contract_id": contract.id})

    assert response.data["results"] == []


@pytest.mark.django_db
def test_filter_courses_with_contract_id_anonymous():
    """Test that filtering courses by contract_id returns no courses for anonymous users"""
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)

    client = APIClient()

    unrelated_course = Course.objects.create(title="Other Course")
    CourseRunFactory(course=unrelated_course)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"contract_id": contract.id})

    assert response.data["results"] == []


@pytest.mark.skip_nplusone_check
@pytest.mark.usefixtures("b2b_courses")
def test_program_enrollments(user_drf_client, user_with_enrollments_and_certificates):
    """
    Tests the program enrollments API, which should show the user's enrollment
    in programs with the course runs that apply.
    """
    user = user_with_enrollments_and_certificates.user

    program_enrollments = (
        ProgramEnrollment.objects.filter(user=user)
        .filter(~Q(change_status=ENROLL_CHANGE_STATUS_UNENROLLED))
        .order_by("-id")
    )

    courses_by_program_id = {
        program_enrollment.program_id: Course.objects.filter(
            in_programs__program=program_enrollment.program
        ).order_by("in_programs__path")
        for program_enrollment in program_enrollments
    }

    run_enrollments_by_program_id = {
        program_enrollment.program_id: CourseRunEnrollment.objects.filter(
            user=user, run__course__in_programs__program=program_enrollment.program
        )
        .filter(~Q(change_status=ENROLL_CHANGE_STATUS_UNENROLLED))
        .order_by("-id")
        for program_enrollment in program_enrollments
    }

    # Assert that we ended up with data, covering both cases: a program the user
    # has course run enrollments in, and one they have none in. Enrolling in a
    # program does not imply enrolling in its courses, so the response has to be
    # right either way.
    assert len(program_enrollments) > 0
    runs_per_program = list(run_enrollments_by_program_id.values())
    assert [runs for runs in runs_per_program if len(runs) > 0]
    assert [runs for runs in runs_per_program if len(runs) == 0]

    resp = user_drf_client.get(reverse("v2:user_program_enrollments_api-list"))

    assert resp.status_code == status.HTTP_200_OK

    def _get_page_prop(program_enrollment, prop, default=None):
        program = program_enrollment.program
        if hasattr(program, "page") and hasattr(program.page, prop):
            return getattr(program.page, prop, default)
        return default

    assert resp.json() == [
        {
            "program": {
                "id": program_enrollment.program.id,
                "title": program_enrollment.program.title,
                "live": program_enrollment.program.live,
                "departments": [],
                "readable_id": program_enrollment.program.readable_id,
                "req_tree": list(
                    ProgramRequirementTreeSerializer(
                        program_enrollment.program.get_requirements_root()
                    ).data
                ),
                "collections": [],
                "availability": "anytime",
                "certificate_type": "Certificate of Completion",
                "certificate_available": True,
                "required_prerequisites": _get_page_prop(
                    program_enrollment, "prerequisites", ""
                )
                != "",
                "topics": [],
                "display_mode": None,
                "programs": None,
                "start_date": ANY_STR,
                "end_date": None,
                "enrollment_end": None,
                "enrollment_start": None,
                "enrollment_modes": EnrollmentModeSerializer(
                    program_enrollment.program.enrollment_modes, many=True
                ).data,
                "duration": _get_page_prop(program_enrollment, "length"),
                "time_commitment": _get_page_prop(program_enrollment, "effort"),
                "min_price": _get_page_prop(program_enrollment, "min_price"),
                "max_price": _get_page_prop(program_enrollment, "max_price"),
                "min_weeks": _get_page_prop(program_enrollment, "min_weeks"),
                "max_weeks": _get_page_prop(program_enrollment, "max_weeks"),
                "min_weekly_hours": _get_page_prop(
                    program_enrollment, "min_weekly_hours"
                ),
                "max_weekly_hours": _get_page_prop(
                    program_enrollment, "max_weekly_hours"
                ),
                "requirements": {
                    "courses": {
                        "electives": [
                            {"id": course.id, "readable_id": course.readable_id}
                            for course in program_enrollment.program.elective_courses
                        ],
                        "required": [
                            {"id": course.id, "readable_id": course.readable_id}
                            for course in program_enrollment.program.required_courses
                        ],
                    },
                    "programs": {
                        "electives": [
                            {"id": program.id, "readable_id": program.readable_id}
                            for program in program_enrollment.program.elective_programs
                        ],
                        "required": [
                            {"id": program.id, "readable_id": program.readable_id}
                            for program in program_enrollment.program.required_programs
                        ],
                    },
                },
                "program_type": program_enrollment.program.program_type,
                "page": dict(
                    ProgramPageSerializer(program_enrollment.program.page).data
                ),
                "courses": [
                    course.id
                    for course in courses_by_program_id[program_enrollment.program.id]
                ],
            },
            "certificate": maybe_serialize_program_cert(
                program_enrollment.program, user
            ),
            "enrollments": [
                {
                    "approved_flexible_price_exists": False,
                    "edx_emails_subscription": True,
                    "certificate": maybe_serialize_course_cert(
                        run_enrollment.run, user
                    ),
                    "grades": [],
                    "id": run_enrollment.id,
                    "enrollment_mode": run_enrollment.enrollment_mode,
                    "run": dict(
                        CourseRunWithCourseSerializer(
                            run_enrollment.run,
                            context={"skip_prefetch_checks": THIS_IS_NOT_AN_API},
                        ).data
                    ),
                    **(
                        {
                            "b2b_contract_id": run_enrollment.b2b_contract.id,
                            "b2b_organization_id": run_enrollment.b2b_contract.organization_id,
                        }
                        if run_enrollment.b2b_contract
                        else {
                            "b2b_contract_id": None,
                            "b2b_organization_id": None,
                        }
                    ),
                }
                for run_enrollment in run_enrollments_by_program_id[
                    program_enrollment.program_id
                ]
            ],
        }
        for program_enrollment in program_enrollments
    ]


@pytest.mark.skip_nplusone_check
@responses.activate
@pytest.mark.parametrize(
    (
        "program_enrollment_type",
        "requirement_type",
    ),
    [
        (
            None,
            "requirement",
        ),
        (
            EDX_ENROLLMENT_AUDIT_MODE,
            "requirement",
        ),
        (
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            "requirement",
        ),
        (
            EDX_ENROLLMENT_AUDIT_MODE,
            "elective",
        ),
        (
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            "elective",
        ),
        (
            EDX_ENROLLMENT_AUDIT_MODE,
            "elective-extra",
        ),
        (
            PROGRAM_ENROLLMENT_UPGRADE_MODE,
            "elective-extra",
        ),
        # A program enrollment left in edX's verified mode isn't upgraded
        (
            EDX_ENROLLMENT_VERIFIED_MODE,
            "requirement",
        ),
    ],
)
def test_add_verified_program_course_enrollment(
    user, user_drf_client, program_enrollment_type, requirement_type
):
    """
    Test that the endpoint works as expected.

    The codepath for creating the verified enrollments has its own tests, so
    this is testing the setup and check processes.
    """

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={
            "results": [
                {
                    "mode": EDX_ENROLLMENT_VERIFIED_MODE
                    if program_enrollment_type == PROGRAM_ENROLLMENT_UPGRADE_MODE
                    else program_enrollment_type,
                    "is_active": True,
                },
            ],
        },
        status=status.HTTP_200_OK,
    )

    if program_enrollment_type:
        prog_enrollment = ProgramEnrollmentFactory.create(
            user=user, enrollment_mode=program_enrollment_type
        )
        program = prog_enrollment.program

        if program_enrollment_type == PROGRAM_ENROLLMENT_UPGRADE_MODE:
            program_content_type = ContentType.objects.get_for_model(program)
            with reversion.create_revision():
                Product.objects.create(
                    price=10,
                    is_active=True,
                    object_id=program.id,
                    content_type=program_content_type,
                )
    else:
        program = ProgramFactory.create()

    course_run = CourseRunFactory.create()
    program.add_requirement(
        course_run.course
    ) if requirement_type == "requirement" else program.add_elective(course_run.course)

    if program_enrollment_type == PROGRAM_ENROLLMENT_UPGRADE_MODE:
        course_run_content_type = ContentType.objects.get_for_model(course_run)
        with reversion.create_revision():
            Product.objects.create(
                price=10,
                is_active=True,
                object_id=course_run.id,
                content_type=course_run_content_type,
            )

    if requirement_type == "elective-extra":
        # Add another elective, adjust the requirement to only require one, and
        # give the user a verified enrollment in that course. This should result
        # in the learner getting a verified enrollment in the course created
        # earlier.
        second_elective = CourseRunFactory.create()
        program.add_elective(second_elective.course)
        CourseRunEnrollmentFactory.create(
            user=user,
            run=second_elective,
            active=True,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        )

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={
                "courserun_id": course_run.courseware_id,
            },
        ),
        data=[
            program.readable_id,
        ],
    )

    if program_enrollment_type:
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["run"]["id"] == course_run.id

        if program_enrollment_type == PROGRAM_ENROLLMENT_UPGRADE_MODE:
            order = user.orders.last()
            line = order.lines.last()
            assert course_run == line.purchased_object
            assert resp.json()["enrollment_mode"] == EDX_ENROLLMENT_VERIFIED_MODE
        else:
            assert not user.orders.exists()
            assert resp.json()["enrollment_mode"] == EDX_ENROLLMENT_AUDIT_MODE


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("enrollment_change", ["set_to_audit", "deleted", "deferred"])
def test_add_verified_program_course_enrollment_restores_paid_run(
    user, user_drf_client, enrollment_change
):
    """
    If the learner already paid for the run but no longer has a verified
    enrollment in it, upgrading restores the verified enrollment instead of
    failing checkout as a duplicate purchase, unless it was deferred.
    """
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={"results": [{"mode": EDX_ENROLLMENT_VERIFIED_MODE, "is_active": True}]},
        status=status.HTTP_200_OK,
    )
    program = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    ).program
    course_run = CourseRunFactory.create()
    program.add_requirement(course_run.course)
    with reversion.create_revision():
        for purchasable in (program, course_run):
            Product.objects.create(
                price=10,
                is_active=True,
                object_id=purchasable.id,
                content_type=ContentType.objects.get_for_model(purchasable),
            )
    url = reverse(
        "v2:add_verified_program_course_enrollment",
        kwargs={"courserun_id": course_run.courseware_id},
    )

    assert (
        user_drf_client.post(url, data=[program.readable_id]).status_code
        == status.HTTP_201_CREATED
    )
    enrollments = CourseRunEnrollment.all_objects.filter(user=user, run=course_run)
    if enrollment_change == "deleted":
        enrollments.delete()
    else:
        enrollments.update(
            enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
            change_status="deferred" if enrollment_change == "deferred" else None,
        )
    order_count = user.orders.count()

    resp = user_drf_client.post(url, data=[program.readable_id])

    assert user.orders.count() == order_count
    if enrollment_change == "deferred":
        # A deferral keeps the payment for a later run, so it isn't restored.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert enrollments.get().change_status == "deferred"
    else:
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["enrollment_mode"] == EDX_ENROLLMENT_VERIFIED_MODE


@pytest.mark.skip_nplusone_check
def test_add_verified_program_course_enrollment_keeps_verified_run(
    mocker, user, user_drf_client
):
    """
    A request that would give the learner an audit enrollment (here, through an
    audit program enrollment) doesn't downgrade a verified seat they already hold.
    """
    mock_enroll = mocker.patch("courses.views.v2.create_run_enrollments")
    program = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    ).program
    course_run = CourseRunFactory.create()
    program.add_requirement(course_run.course)
    CourseRunEnrollmentFactory.create(
        user=user, run=course_run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    mock_enroll.assert_not_called()
    assert (
        CourseRunEnrollment.objects.get(user=user, run=course_run).enrollment_mode
        == EDX_ENROLLMENT_VERIFIED_MODE
    )


@pytest.mark.skip_nplusone_check
def test_add_verified_program_course_enrollment_incomplete_profile(
    mocker, mocked_export_compliance, user, user_drf_client
):
    """An incomplete profile should be a 400, not a 500, on the verified program path."""
    mocked_export_compliance.side_effect = verify_user_with_exports
    mocker.patch("compliance.api.get_cybersource_client")
    program = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    ).program
    course_run = CourseRunFactory.create()
    program.add_requirement(course_run.course)
    with reversion.create_revision():
        for courseware in (program, course_run):
            Product.objects.create(
                price=10,
                is_active=True,
                object_id=courseware.id,
                content_type=ContentType.objects.get_for_model(courseware),
            )
    # A country that doesn't require state/postal code, so only this is missing
    user.legal_address.country = "GB"
    user.legal_address.street_address_1 = ""
    user.legal_address.save()

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "detail": "Unable to complete enrollment. Error code: CS_701.",
        "reason_code": "CS_701",
        "missing_fields": ["street_address_1"],
    }
    assert not CourseRunEnrollment.objects.filter(user=user, run=course_run).exists()


@pytest.mark.skip_nplusone_check
@responses.activate
def test_add_verified_program_course_enrollment_audit_only_run_falls_back_to_audit(
    user, user_drf_client
):
    """Verify we fall back to audit when a program is verified but the run isn't upgradable."""

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={
            "results": [
                {"mode": EDX_ENROLLMENT_VERIFIED_MODE, "is_active": True},
            ],
        },
        status=status.HTTP_200_OK,
    )

    prog_enrollment = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    program = prog_enrollment.program

    # Match existing verified setup: programs generally have a product.
    program_content_type = ContentType.objects.get_for_model(program)
    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=program.id,
            content_type=program_content_type,
        )

    course_run = CourseRunFactory.create()
    program.add_requirement(course_run.course)

    # Intentionally do NOT create a Product for the course run. This makes the run
    # not upgradable (audit-only), and the endpoint should create an audit enrollment
    # instead of erroring while trying to generate a verified order.

    initial_order_count = user.orders.count()

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={
                "courserun_id": course_run.courseware_id,
            },
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_201_CREATED
    assert resp.json()["run"]["id"] == course_run.id
    assert resp.json()["enrollment_mode"] == EDX_ENROLLMENT_AUDIT_MODE
    assert user.orders.count() == initial_order_count


def _verified_program_enrollment_with_product(user):
    """Set up a verified program enrollment whose program has a product."""

    prog_enrollment = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    program = prog_enrollment.program

    program_content_type = ContentType.objects.get_for_model(program)
    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=program.id,
            content_type=program_content_type,
        )

    return program


@pytest.mark.skip_nplusone_check
@responses.activate
def test_add_verified_program_course_enrollment_rejects_closed_non_upgradable_run(
    user_drf_client, user
):
    """
    A run whose enrollment window has closed must be rejected on the audit
    fallback path, even for a learner enrolled in the program.

    This is the shape reported in #12813: the run is closed and not upgradable
    (no product), so it used to fall through to the audit branch and enroll the
    learner with no enrollment-window check at all.
    """

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={"results": [{"mode": EDX_ENROLLMENT_VERIFIED_MODE, "is_active": True}]},
        status=status.HTTP_200_OK,
    )

    program = _verified_program_enrollment_with_product(user)

    # No product for the run, so it is not upgradable -> audit fallback branch.
    course_run = CourseRunFactory.create(past_enrollment_end=True)
    program.add_requirement(course_run.course)

    assert not course_run.is_upgradable
    assert not course_run.is_enrollable

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert not CourseRunEnrollment.objects.filter(user=user, run=course_run).exists()


@pytest.mark.skip_nplusone_check
@responses.activate
def test_add_verified_program_course_enrollment_rejects_closed_upgradable_run(
    user_drf_client, user
):
    """
    A closed run must also be rejected on the verified path, and no order should
    be generated for it.

    is_upgradable guards upgrade_deadline while is_enrollable guards
    enrollment_end, so a run can be closed for enrollment and still upgradable.
    That combination reaches the verified branch, which creates an order.
    """

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={"results": [{"mode": EDX_ENROLLMENT_VERIFIED_MODE, "is_active": True}]},
        status=status.HTTP_200_OK,
    )

    program = _verified_program_enrollment_with_product(user)

    course_run = CourseRunFactory.create(past_enrollment_end=True)
    program.add_requirement(course_run.course)

    course_run_content_type = ContentType.objects.get_for_model(course_run)
    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=course_run.id,
            content_type=course_run_content_type,
        )

    # Closed for enrollment, but still upgradable, so this exercises the
    # verified branch rather than the audit fallback.
    assert course_run.is_upgradable
    assert not course_run.is_enrollable

    initial_order_count = user.orders.count()

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert not CourseRunEnrollment.objects.filter(user=user, run=course_run).exists()
    assert user.orders.count() == initial_order_count


@pytest.mark.skip_nplusone_check
@responses.activate
def test_add_verified_program_course_enrollment_closed_run_existing_enrollment(
    user_drf_client, user
):
    """
    A learner already holding a seat in a closed run still gets the idempotent
    no-op rather than being rejected by the new window check.
    """

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={"results": [{"mode": EDX_ENROLLMENT_AUDIT_MODE, "is_active": True}]},
        status=status.HTTP_200_OK,
    )

    prog_enrollment = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    program = prog_enrollment.program

    course_run = CourseRunFactory.create(past_enrollment_end=True)
    program.add_requirement(course_run.course)
    CourseRunEnrollmentFactory.create(
        user=user,
        run=course_run,
        active=True,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
    )

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.skip_nplusone_check
@responses.activate
def test_add_verified_program_course_enrollment_export_compliance_blocked(
    mocker, user, user_drf_client
):
    """
    A single-program audit enrollment should fail closed (400) when the export
    compliance check rejects the user, instead of creating an enrollment.
    """
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={
            "results": [
                {"mode": EDX_ENROLLMENT_AUDIT_MODE, "is_active": True},
            ],
        },
        status=status.HTTP_200_OK,
    )

    prog_enrollment = ProgramEnrollmentFactory.create(
        user=user, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    program = prog_enrollment.program

    course_run = CourseRunFactory.create()
    program.add_requirement(course_run.course)

    exc = ExportComplianceError(user, "REJECT", "102")
    mocker.patch("courses.views.v2.create_run_enrollments", side_effect=exc)

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[program.readable_id],
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "detail": "Unable to complete enrollment. Error code: CS_700.",
        "reason_code": "CS_700",
    }
    assert not CourseRunEnrollment.objects.filter(user=user, run=course_run).exists()


@pytest.mark.skip_nplusone_check
@responses.activate
@pytest.mark.parametrize(
    "crogram_unrelated",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "base_program_enrollment_type",
    [
        None,
        EDX_ENROLLMENT_AUDIT_MODE,
        PROGRAM_ENROLLMENT_UPGRADE_MODE,
    ],
)
@pytest.mark.parametrize(
    "crogram_enrollment_type",
    [
        None,
        EDX_ENROLLMENT_AUDIT_MODE,
        PROGRAM_ENROLLMENT_UPGRADE_MODE,
    ],
)
def test_add_nested_verified_program_course_enrollment(
    user,
    user_drf_client,
    base_program_enrollment_type,
    crogram_enrollment_type,
    crogram_unrelated,
):
    """
    Test that the endpoint works as expected when we're enrolling in a nested
    program.

    This specifically is for testing when the course is part of a "crogram" that
    is part of a program, and the user has a verified enrollment in the program
    but no enrollment in the "crogram" (or they don't match). In this case, we
    should figure out what the upstream enrollment is and make sure the
    intermediary has the right enrollments too.

    This test doesn't care too much about the resulting course run enrollment
    since that gets tested in the above test (and elsewhere).
    """

    expected_enrollment = (
        EDX_ENROLLMENT_VERIFIED_MODE
        if PROGRAM_ENROLLMENT_UPGRADE_MODE
        in [base_program_enrollment_type, crogram_enrollment_type]
        else EDX_ENROLLMENT_AUDIT_MODE
    )

    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={
            "results": [
                {"mode": expected_enrollment, "is_active": True},
            ],
        },
        status=status.HTTP_200_OK,
    )

    # Set up base models
    # We need a "crogram" that has a course as a requirement, and a base program
    # that has the crogram as a requirement. Then, we need products for all of
    # these.

    base_program = ProgramFactory.create(display_mode=None)
    crogram = ProgramFactory.create(display_mode="course")
    course_run = CourseRunFactory.create()

    course_run_content_type = ContentType.objects.get_for_model(course_run)
    program_content_type = ContentType.objects.get_for_model(base_program)

    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=course_run.id,
            content_type=course_run_content_type,
        )

    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=base_program.id,
            content_type=program_content_type,
        )

    with reversion.create_revision():
        Product.objects.create(
            price=10,
            is_active=True,
            object_id=crogram.id,
            content_type=program_content_type,
        )

    crogram.add_requirement(course_run.course)
    if not crogram_unrelated:
        base_program.add_requirement(crogram)

        assert base_program not in crogram.program_nodes
        assert crogram in base_program.program_nodes

    # Get enrollments set up.

    if base_program_enrollment_type:
        ProgramEnrollmentFactory.create(
            program=base_program,
            user=user,
            enrollment_mode=base_program_enrollment_type,
        )

    if crogram_enrollment_type:
        ProgramEnrollmentFactory.create(
            program=crogram,
            user=user,
            enrollment_mode=crogram_enrollment_type,
        )

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={
                "courserun_id": course_run.courseware_id,
            },
        ),
        data=[base_program.readable_id, crogram.readable_id],
    )

    if not base_program_enrollment_type and not crogram_enrollment_type:
        # If we don't have any program enrollments, then it should bail.
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert not ProgramEnrollment.objects.filter(
            user=user, program__in=[base_program, crogram]
        ).exists()
        return

    if crogram_unrelated:
        # If the two programs specified are unrelated, it should bail.
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        if not crogram_enrollment_type:
            assert not ProgramEnrollment.objects.filter(
                user=user, program=crogram
            ).exists()

        return

    if (
        crogram_enrollment_type == PROGRAM_ENROLLMENT_UPGRADE_MODE
        and base_program_enrollment_type != PROGRAM_ENROLLMENT_UPGRADE_MODE
    ):
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        return

    assert resp.status_code == status.HTTP_201_CREATED

    if [base_program_enrollment_type, crogram_enrollment_type] == [
        PROGRAM_ENROLLMENT_UPGRADE_MODE,
        PROGRAM_ENROLLMENT_UPGRADE_MODE,
    ]:
        # If we were making verified enrollments, then we should have verified
        # enrollments for both programs too.

        assert (
            ProgramEnrollment.objects.filter(
                user=user,
                program__in=[base_program, crogram],
                enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
            ).count()
            == 2
        )


@responses.activate
def test_add_nested_verified_program_course_enrollment_export_compliance_blocked(
    mocker, user, user_drf_client
):
    """
    Reconciling program enrollments across a multi-program request should fail
    closed (400) when the export compliance check rejects the user.
    """
    responses.add(
        responses.GET,
        f"{settings.OPENEDX_API_BASE_URL}/api/enrollment/v1/enrollments",
        json={"results": [{"mode": EDX_ENROLLMENT_AUDIT_MODE, "is_active": True}]},
        status=status.HTTP_200_OK,
    )

    base_program = ProgramFactory.create(display_mode=None)
    crogram = ProgramFactory.create(display_mode="course")
    course_run = CourseRunFactory.create()

    crogram.add_requirement(course_run.course)
    base_program.add_requirement(crogram)

    # Neither program has a verified enrollment, so reconciliation will try to
    # create audit program enrollments via create_program_enrollments - which
    # is where the export compliance check happens.
    ProgramEnrollmentFactory.create(
        program=base_program, user=user, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )

    exc = ExportComplianceError(user, "REJECT", "102")
    mocker.patch("courses.api.create_program_enrollments", side_effect=exc)

    resp = user_drf_client.post(
        reverse(
            "v2:add_verified_program_course_enrollment",
            kwargs={"courserun_id": course_run.courseware_id},
        ),
        data=[base_program.readable_id, crogram.readable_id],
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "detail": "Unable to complete enrollment. Error code: CS_700.",
        "reason_code": "CS_700",
    }
    assert not ProgramEnrollment.objects.filter(user=user, program=crogram).exists()


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize(
    "sync_on_load,flag_enabled,sync_raises",  # noqa: PT006
    [
        (False, False, False),  # Sync disabled -> no sync, no error
        (True, False, False),  # Sync enabled, flag disabled, no error -> no error
        (True, True, False),  # Sync enabled, flag enabled, no error -> no error
        (True, True, True),  # Sync enabled, flag enabled, error -> no error (logged)
    ],
)
def test_user_enrollments_list_sync_with_flag(  # noqa: PLR0913
    mocker,
    user_drf_client,
    user,
    sync_on_load,
    flag_enabled,
    sync_raises,
):
    """
    Test that UserEnrollmentsApiViewSet.list() respects IGNORE_EDX_FAILURES flag
    when syncing enrollments with edX.
    """

    # Create a test enrollment
    CourseRunEnrollmentFactory.create(user=user)

    # Mock the SYNC_ON_DASHBOARD_LOAD flag
    mocker.patch(
        "courses.views.v2.is_enabled",
        side_effect=lambda flag: (
            sync_on_load if flag == features.SYNC_ON_DASHBOARD_LOAD else False
        ),
    )

    # Mock the FEATURES dict for IGNORE_EDX_FAILURES
    mocker.patch.dict(
        settings.FEATURES,
        {"IGNORE_EDX_FAILURES": flag_enabled},
    )

    # Mock sync_enrollments_with_edx
    sync_mock = mocker.patch("courses.views.v2.sync_enrollments_with_edx")
    if sync_raises:
        sync_mock.side_effect = Exception("Sync failure")

    mocker.patch("courses.views.v2.log.exception")

    # When flag is enabled or sync succeeds, expect 200
    resp = user_drf_client.get(reverse("v2:user-enrollments-api-list"))
    assert resp.status_code == status.HTTP_200_OK
    # Verify sync was called or not called based on sync_on_load
    if sync_on_load:
        sync_mock.assert_called_once_with(user)
    else:
        sync_mock.assert_not_called()


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize(
    "with_b2b",
    [
        True,
        False,
    ],
)
@pytest.mark.parametrize(
    "single",
    [
        True,
        False,
    ],
)
def test_get_courses_b2b_runs(with_b2b, single, user_drf_client):
    """
    Test that the courses API returns courses with or without b2b runs.

    By default courses should only have runs that aren't B2B runs. There are
    other tests that test the result if you've specified an org/etc. so this
    doesn't test that.
    """

    contract = ContractPageFactory.create() if with_b2b else None

    test_course_run = CourseRunFactory.create(
        b2b_only=with_b2b, b2b_contracts=[contract] if contract else []
    )

    url = reverse("v2:courses_api-list")
    response_raw = user_drf_client.get(
        url,
        query_params=(
            {"readable_id": test_course_run.course.readable_id} if single else {}
        ),
    )
    assert response_raw.status_code < 300
    response = response_raw.json()["results"]

    assert len(response) == 1
    returned_course = response[0]

    assert returned_course["readable_id"] == test_course_run.course.readable_id

    if with_b2b:
        assert len(returned_course["courseruns"]) == 0
    else:
        assert len(returned_course["courseruns"]) == 1
        assert (
            returned_course["courseruns"][0]["courseware_id"]
            == test_course_run.courseware_id
        )


@pytest.mark.parametrize(
    "with_b2b",
    [
        True,
        False,
    ],
)
def test_get_courses_b2b_programs(with_b2b, user_drf_client):
    """
    Test that the courses API returns courses with or without b2b programs.

    By default courses should only list programs that aren't marked as b2b_only.
    Again, other tests handle filtering of that list so not testing that here.
    """

    program = ProgramFactory.create(b2b_only=with_b2b)

    test_course_run = CourseRunFactory.create()
    program.add_requirement(test_course_run.course)

    url = reverse("v2:courses_api-list")
    response_raw = user_drf_client.get(
        url,
        query_params={"readable_id": test_course_run.course.readable_id},
    )
    assert response_raw.status_code < 300
    response = response_raw.json()["results"]

    assert len(response) == 1
    returned_course = response[0]

    assert returned_course["readable_id"] == test_course_run.course.readable_id

    if with_b2b:
        assert len(returned_course["programs"]) == 0
    else:
        assert len(returned_course["programs"]) == 1
        assert returned_course["programs"][0]["readable_id"] == program.readable_id


def test_get_courses_with_specified_contract_programs(user, user_drf_client):
    """
    Test that specifying a contract when retrieving a course returns only
    applicable B2B programs.

    This is different than testing for the b2b flag alone - if we have a
    contract ID specified, then the programs in the list should only be ones
    attached to that contract.
    """

    contract = ContractPageFactory.create()
    user.b2b_contracts.add(contract)
    other_contract = ContractPageFactory.create()

    programs = ProgramFactory.create_batch(2)
    course_run = CourseRunFactory.create(b2b_contracts=[contract])
    CourseRunFactory.create(b2b_contracts=[other_contract], course=course_run.course)

    for program in programs:
        program.add_requirement(course_run.course)
        program.save()

    ContractProgramItem.objects.create(contract=contract, program=programs[0])

    url = reverse("v2:courses_api-list")
    response_raw = user_drf_client.get(
        url,
        query_params={
            "readable_id": course_run.course.readable_id,
            "contract_id": contract.id,
        },
    )
    assert response_raw.status_code < 300
    response = response_raw.json()["results"]

    assert len(response[0]["programs"]) > 0

    program_ids = [program["id"] for program in response[0]["programs"]]
    assert programs[0].id in program_ids
    assert programs[1].id not in program_ids


@pytest.mark.django_db
def test_get_program_by_readable_id_or_pk(user_drf_client):
    """Test retrieving a program by readable_id in URL path"""
    program = ProgramFactory.create()

    # Test retrieving by readable_id
    resp = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": program.readable_id})
    )

    assert resp.status_code == status.HTTP_200_OK
    program_data = resp.json()
    assert program_data["id"] == program.id
    assert program_data["readable_id"] == program.readable_id
    assert program_data["title"] == program.title

    resp1 = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": program.id})
    )
    assert resp1.json() == resp.json()


@pytest.mark.django_db
def test_get_nonexistent_course_by_readable_id(user_drf_client):
    """Test that requesting a nonexistent course by readable_id returns 404"""
    resp = user_drf_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": "nonexistent-course-id"})
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_get_nonexistent_program_by_readable_id(user_drf_client):
    """Test that requesting a nonexistent program by readable_id returns 404"""
    resp = user_drf_client.get(
        reverse("v2:programs_api-detail", kwargs={"pk": "nonexistent-program-id"})
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_program_enrollment_destroy_program_not_found(user_drf_client):
    """Test that destroying a program enrollment for a nonexistent program returns 404."""
    resp = user_drf_client.delete(
        reverse("v2:user_program_enrollments_api-detail", kwargs={"pk": 999999})
    )
    assert resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_program_enrollment_destroy_no_enrollment_is_idempotent(user_drf_client):
    """Test that destroying when the user has no enrollment is idempotent (returns 200 with empty list)."""
    program = ProgramFactory.create()

    resp = user_drf_client.delete(
        reverse("v2:user_program_enrollments_api-detail", kwargs={"pk": program.id})
    )
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == []


@pytest.mark.django_db
def test_program_enrollment_destroy(user_drf_client, user):
    """Test that destroying a program enrollment deactivates it."""
    enrollment = ProgramEnrollmentFactory.create(user=user)
    program = enrollment.program

    resp = user_drf_client.delete(
        reverse("v2:user_program_enrollments_api-detail", kwargs={"pk": program.id})
    )
    assert resp.status_code == status.HTTP_200_OK

    enrollment.refresh_from_db()
    assert enrollment.active is False
    assert enrollment.change_status == ENROLL_CHANGE_STATUS_UNENROLLED


def test_destroy_program_enrollment_paid_fails(user_drf_client, user):
    """DELETE a paid program enrollment fails"""
    enrollment = ProgramEnrollmentFactory.create(user=user)
    program = enrollment.program

    order = OrderFactory.create(state=OrderStatus.FULFILLED)
    PaidProgram.objects.create(user=user, program=program, order=order)

    resp = user_drf_client.delete(
        reverse("v2:user_program_enrollments_api-detail", kwargs={"pk": program.id})
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json() == {
        "message": "Cannot unenroll from a purchased program, contact support."
    }

    enrollment.refresh_from_db()
    assert enrollment.active is True


@pytest.mark.django_db
def test_course_run_and_product_prefetch_optimized(
    user_drf_client, django_assert_max_num_queries
):
    """
    Verify that querying courses with multiple courseruns and products is optimized and does not result in N+1 queries.
    """

    course = CourseFactory()
    num_courseruns = 8
    courseruns = [CourseRunFactory(course=course) for _ in range(num_courseruns)]
    for run in courseruns:
        ProductFactory(
            purchasable_object=run,
        )
    max_expected_queries = 21
    num_queries_before = len(connection.queries)
    with django_assert_max_num_queries(max_expected_queries):
        resp = user_drf_client.get(reverse("v2:courses_api-list"))
        assert resp.status_code == 200
        data = resp.json()["results"]
        assert len(data) == 1
        assert len(data[0]["courseruns"]) == num_courseruns
    # Products are fetched exactly once, by the courseruns prefetch. This used
    # to be twice: Course.active_products re-queried them because
    # first_unexpired_run came from its own query and so carried no
    # prefetched_products. It now reads the prefetch cache, so the second
    # query is gone.
    queries_after = connection.queries[num_queries_before:]

    product_queries = [
        q for q in queries_after if 'FROM "ecommerce_product"' in q.get("sql", "")
    ]
    assert len(product_queries) == 1, (
        f"Expected 1 product query, got {len(product_queries)}: {[q['sql'] for q in product_queries]}"
    )


def test_program_products_prefetch_query_count(
    user_drf_client, django_assert_max_num_queries
):
    """Test that products are prefetched and only one query is made for products in the program API."""
    programs = ProgramFactory.create_batch(5, live=True)
    for program in programs:
        ProductFactory(purchasable_object=program)

    num_queries_before = len(connection.queries)
    expected_num_queries = num_queries_from_programs(programs, "v2")
    with django_assert_max_num_queries(expected_num_queries) as context:
        user_drf_client.get(reverse("v2:programs_api-list"))
    duplicate_queries_check(context)
    queries_after = connection.queries[num_queries_before:]

    product_queries = [
        q for q in queries_after if 'FROM "ecommerce_product"' in q.get("sql", "")
    ]
    assert len(product_queries) == 1, (
        f"Expected 1 product query, got {len(product_queries)}"
    )


@pytest.mark.parametrize(
    "primary",
    [
        "none",
        "reg",
        "transreg",
        "source",
    ],
)
def test_correct_courserun_languages(user_drf_client, primary):
    """
    Test that we get the correct course run back when there's multiple languages.

    As described in mitodl/hq#11100, we can have multiple course runs using the
    same run tag, and we need to make sure the proper ones come back from the API.
    Specifically: it should not choose a B2B course run or a source course run,
    even if those are marked such that they'd be the primary run.
    """

    test_course = CourseFactory.create()
    start_date = now_in_utc() - timedelta(days=30)

    # Run 1 - a regular course, no language
    regular_run = CourseRunFactory.create(
        course=test_course,
        run_tag="1T2026",
        courseware_id=f"{test_course.readable_id}+1T2026",
        start_date=start_date,
        enrollment_start=start_date,
        live=True,
        language="en",
        is_primary_language=(primary == "reg"),
    )

    # Run 2 - a regular course, in a language
    translated_regular_run = CourseRunFactory.create(
        course=test_course,
        run_tag="1T2026",
        courseware_id=f"{test_course.readable_id}+1T2026_ES",
        start_date=start_date,
        enrollment_start=start_date,
        live=True,
        language="es",
        is_primary_language=(primary == "transreg"),
    )

    # Run 3 - a source course
    source_run = CourseRunFactory.create(
        course=test_course,
        run_tag="1T2026",
        courseware_id=f"{test_course.readable_id}+1T2026_SOURCE",
        start_date=start_date,
        enrollment_start=start_date,
        live=True,
        language="en",
        is_primary_language=(primary == "source"),
        is_source_run=True,
    )

    resp = user_drf_client.get(
        reverse("v2:courses_api-detail", kwargs={"pk": test_course.id}),
    )

    assert resp.status_code == 200

    resp_json = resp.json()

    seen_run_ids = [run["id"] for run in resp_json["courseruns"]]

    assert resp_json["next_run_id"] == (
        translated_regular_run.id if primary == "transreg" else regular_run.id
    )
    assert source_run.id not in seen_run_ids

    assert (
        regular_run.id if primary == "transreg" else translated_regular_run.id
    ) not in seen_run_ids


@pytest.mark.django_db
@pytest.mark.skip_nplusone_check
def test_filter_returns_contracted_public_course(
    mocker, contract_ready_course, mock_course_run_clone
):
    org = OrganizationPageFactory(name="Test Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    contract_runs = create_contract_run(contract, course)
    (course_run, _) = contract_runs[0]

    course_run.b2b_only = False
    course_run.save()

    contract_2 = ContractPageFactory(organization=org, active=True)
    contract_runs = create_contract_run(contract_2, course)
    (course_run_2, _) = contract_runs[0]

    client = APIClient()
    client.force_authenticate(user=user)

    url = reverse("v2:courses_api-list")
    response = client.get(url, {"org_id": org.id})

    returned_course = [
        result for result in response.data["results"] if result["id"] == course.id
    ]
    assert len(returned_course) == 1

    returned_course = returned_course.pop()
    run_ids = [returned_run["id"] for returned_run in returned_course["courseruns"]]
    assert course_run.id in run_ids
    assert course_run_2.id in run_ids

    # run above again - we should still get the run even without the filtering
    url = reverse("v2:courses_api-list")
    response = client.get(url)

    returned_course = [
        result for result in response.data["results"] if result["id"] == course.id
    ]
    assert len(returned_course) == 1

    returned_course = returned_course.pop()
    run_ids = [returned_run["id"] for returned_run in returned_course["courseruns"]]
    assert course_run.id in run_ids
    assert course_run_2.id not in run_ids


@pytest.mark.usefixtures("course_catalog_data")
@pytest.mark.parametrize("course_catalog_program_count", [3], indirect=True)
@pytest.mark.parametrize("course_catalog_course_count", [1, 5, 12], indirect=True)
def test_get_courses_query_count_is_flat_in_course_count(
    user_drf_client,
    django_assert_max_num_queries,
    course_catalog_course_count,
):
    """
    The list endpoint's query count must not grow with the number of courses.

    A constant bound that holds at 1, 5 and 12 courses is the assertion that
    actually pins the N+1s down - a budget computed from the row count (see
    courses.views.test_utils.num_queries_from_course) can never fail for one.
    """
    with django_assert_max_num_queries(COURSES_LIST_QUERY_BUDGET) as context:
        resp = user_drf_client.get(reverse("v2:courses_api-list"), {"page_size": 12})

    assert resp.status_code == status.HTTP_200_OK
    assert len(resp.json()["results"]) == course_catalog_course_count
    logger.info(
        "test_get_courses_query_count_is_flat_in_course_count: %s courses, %s queries",
        course_catalog_course_count,
        len(context.captured_queries),
    )


@pytest.mark.usefixtures("course_catalog_data")
@pytest.mark.parametrize("course_catalog_program_count", [3], indirect=True)
@pytest.mark.parametrize("course_catalog_course_count", [10], indirect=True)
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"page_size": 5},
        {"page_size": 5, "page": 2},
        {"courserun_is_enrollable": True},
        {"courserun_is_enrollable": False},
        {"include_approved_financial_aid": True},
    ],
)
def test_get_courses_ordering_is_unchanged_by_prefetching(user_drf_client, params):
    """
    Every array in the response must keep its exact order.

    The previous attempt at this optimization (#3169) was reverted by #3213
    because it silently reordered and deduplicated the ``topics`` array. This
    asserts order explicitly - note the absence of ``ignore_order`` - by
    comparing the prefetched response against the same courses serialized
    without any of the prefetches the viewset adds.
    """
    resp = user_drf_client.get(reverse("v2:courses_api-list"), params)
    assert resp.status_code == status.HTTP_200_OK
    results = resp.json()["results"]

    for course_data in results:
        # Re-serialize from a bare queryset: no select_related, no
        # prefetch_related, no annotations - so every fallback path runs.
        bare = Course.objects.get(pk=course_data["id"])
        assert course_data["topics"] == get_topics_from_page(bare.course_page)
        assert course_data["availability"] == (
            "dated" if bare.has_dated_courseruns else "anytime"
        )
        expected_run = bare.first_unexpired_run
        assert course_data["next_run_id"] == (expected_run.id if expected_run else None)
        if course_data["page"] is not None:
            # The batched finaid cascade must agree with the per-page
            # cached_property it replaced, branch for branch. The two agree
            # here because every program course_catalog_data builds is live and
            # non-b2b; they are scoped differently in general - see
            # test_courses_list_omits_finaid_form_of_a_non_live_program.
            expected_url = CoursePage.objects.get(
                pk=bare.course_page.pk
            ).financial_assistance_form_url
            assert course_data["page"]["financial_assistance_form_url"] == expected_url


@pytest.mark.django_db
@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("page_size", [2, 5, 20])
def test_courses_list_topics_belong_to_their_own_course(
    page_size, django_assert_max_num_queries
):
    """
    Each course must carry its own topics, at every page size.

    ``CoursePage.topics`` is a ParentalManyToManyField. Prefetching it with an
    explicit ``queryset=`` sends modelcluster's deferring manager down a path
    that identifies the page by a join-table column it names literally, and
    once that join is aliased the rows land on the wrong pages - every course
    on the page gets one course's topics, or none, depending on how many rows
    come back. Production served an identical seven-topic list for 89 of 100
    courses at ``page_size=100`` and an empty list for the same courses at
    ``page_size=5``.

    ``test_get_courses_ordering_is_unchanged_by_prefetching`` already compares
    ``topics`` against a bare queryset, but every course the shared fixture
    builds has no topics, so both sides were ``[]`` and it passed throughout.
    This builds courses whose topics actually differ.
    """
    parent = CoursesTopic.objects.create(name="Bench Parent")
    courses = []
    for index in range(6):
        page = CoursePageFactory.create()
        page.topics.set(
            [
                CoursesTopic.objects.create(name=f"Topic {index}-{slot}", parent=parent)
                for slot in range(index % 3)
            ]
        )
        page.save()
        courses.append(page.course)

    # The shapes get_topics_from_page branches on: a topic with no parent to
    # walk up to, and one whose own parent has a parent, so the walk uses both
    # levels the prefetch names. limit_choices_to keeps parentless topics out
    # of the page chooser, but nothing stops the rows existing.
    orphan = CoursesTopic.objects.create(name="Orphan", parent=None)
    grandchild = CoursesTopic.objects.create(
        name="Grandchild",
        parent=CoursesTopic.objects.create(name="Middle", parent=parent),
    )
    for topic in (orphan, grandchild):
        page = CoursePageFactory.create()
        page.topics.set([topic])
        page.save()
        courses.append(page.course)

    # A course with no topics at all must stay empty rather than picking up a
    # neighbour's - that is the half of the bug that an emptiness check misses.
    bare_page = CoursePageFactory.create()
    courses.append(bare_page.course)

    client = APIClient()
    # skip_nplusone_check: zeal fires on courses.CoursesTopic.parent from
    # inside prefetch_one_level while Django is executing the multi-level
    # prefetch itself - not from the serializer. Verified by removing the
    # marker: it raises at every page size. The queryset cannot carry a
    # select_related through the ParentalManyToMany without reintroducing the
    # bug, so the per-request query budget asserted below is the real guard.
    #
    # Walk every page, not just the first. Each page is its own prefetch
    # batch, which is the unit the bug operates on, and titles are unseeded
    # FuzzyText - sampling only page 1 would check whichever two courses
    # happened to sort first and would fail outright whenever both of them
    # were topic-less.
    rows = {}
    page = 1
    while True:
        with django_assert_max_num_queries(COURSES_LIST_QUERY_BUDGET):
            response = client.get(
                reverse("v2:courses_api-list"),
                {"page_size": page_size, "live": True, "page": page},
            )
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        rows.update({row["id"]: row["topics"] for row in body["results"]})
        if not body.get("next"):
            break
        page += 1

    for course in courses:
        # Same oracle as test_get_courses_ordering_is_unchanged_by_prefetching:
        # re-serialize outside the viewset's prefetches. The parent chain is
        # prefetched here only to keep the oracle's own reads batched; it is
        # not the path under test.
        expected_page = CoursePage.objects.prefetch_related(
            "topics__parent__parent"
        ).get(course_id=course.id)
        assert rows[course.id] == get_topics_from_page(expected_page)

    # Every row agreeing with every other row is the smearing failure, and the
    # per-course assertion above cannot tell that apart from a correct response
    # in which the courses happen to match. Pin the variety across all pages.
    returned = [tuple(t["name"] for t in topics) for topics in rows.values()]
    assert len(set(returned)) > 1


@pytest.mark.django_db
def test_courses_list_omits_finaid_form_of_a_non_live_program():
    """
    A non-live program's financial assistance form must not reach the catalog.

    The list scopes its ``programs`` prefetch to live, non-b2b programs, and the
    financial assistance URL is chosen by walking a course's programs - so both
    have to be asked the same question. When they drifted apart, a course whose
    only program was an unpublished draft served that draft's form.
    """
    program = ProgramFactory.create(live=False)
    course_page = CoursePageFactory.create()
    program.add_requirement(course_page.product)
    FlexiblePricingFormFactory.create(parent=program.page)

    client = APIClient()
    response = client.get(reverse("v2:courses_api-list"))

    result = next(
        row for row in response.json()["results"] if row["id"] == course_page.course_id
    )
    assert result["programs"] == []
    assert result["page"]["financial_assistance_form_url"] == ""


@pytest.mark.usefixtures("course_catalog_data")
@pytest.mark.parametrize("course_catalog_program_count", [2], indirect=True)
@pytest.mark.parametrize("course_catalog_course_count", [8], indirect=True)
def test_courses_list_count_query_is_pk_only(user_drf_client):
    """
    The paginator's COUNT must not carry the body's columns or aggregates.

    A count query that wraps a DISTINCT subquery selecting every column - and
    the aggregates that exist only to build the response - is the shape that
    caused the 2026-03-24 MIT Learn outage. It should select the pk and nothing
    else.
    """
    with CaptureQueriesContext(connection) as ctx:
        resp = user_drf_client.get(reverse("v2:courses_api-list"))
    assert resp.status_code == status.HTTP_200_OK

    count_queries = [q["sql"] for q in ctx.captured_queries if "COUNT(*)" in q["sql"]]
    assert len(count_queries) == 1, count_queries
    count_sql = count_queries[0]

    # values("pk") masks the annotations out, so no aggregate and no GROUP BY.
    assert "GROUP BY" not in count_sql, count_sql
    # order_by() was cleared, so the compiler cannot append the ordering
    # column to the DISTINCT select list.
    assert "title" not in count_sql, count_sql


@pytest.fixture
def b2b_contracted_course(contract_ready_course, mock_course_run_clone):
    """
    A course with a run under an active contract, and a user who can see it.
    """
    org = OrganizationPageFactory(name="Contract Org")
    contract = ContractPageFactory(organization=org, active=True)
    user = UserFactory()
    user.b2b_organizations.add(org)
    user.b2b_contracts.add(contract)
    user.refresh_from_db()

    (course, _) = contract_ready_course
    create_contract_run(contract, course)

    client = APIClient()
    client.force_authenticate(user=user)
    return client, course, org, contract


@pytest.mark.parametrize("filter_by", ["org_id", "contract_id", "both"])
def test_courses_list_does_not_select_contract_page_columns(
    b2b_contracted_course, filter_by
):
    """
    The b2b contract prefetches must not hydrate whole Wagtail pages.

    ``ContractPage`` is a Wagtail Page, so an unnarrowed ``b2b_contracts``
    prefetch selects the full
    multi-table row - ~50 columns including two RichTextFields - once per
    (run, contract) pair. Only the pk and ``organization_id`` are ever read,
    and deserializing the rest was ~900ms of a 1.4s production request.
    """
    client, _, org, contract = b2b_contracted_course
    params = {"org_id": org.id, "contract_id": contract.id}
    if filter_by != "both":
        params = {filter_by: params[filter_by]}

    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(reverse("v2:courses_api-list"), params)
    assert resp.status_code == status.HTTP_200_OK

    for query in ctx.captured_queries:
        sql = query["sql"]
        if "b2b_contractpage" not in sql:
            continue
        # organization_id and the active/date predicate still need the table
        # joined; nothing may select a payload column off it.
        for column in ("description", "welcome_message", "name", "google_sheet_target"):
            assert f'"b2b_contractpage"."{column}"' not in sql, sql


def test_courses_list_b2b_runs_match_unprefetched_queryset(b2b_contracted_course):
    """
    Prefetched and lazy paths must agree.

    The viewset narrows the ``b2b_contracts`` prefetch; a bare ``Course.objects.get()`` has neither, so
    comparing the two exercises every fallback in ``get_filtered_runs``.
    """
    client, course, org, contract = b2b_contracted_course

    for params, org_id, contract_id in (
        ({"org_id": org.id}, org.id, None),
        ({"contract_id": contract.id}, None, contract.id),
        ({"org_id": org.id, "contract_id": contract.id}, org.id, contract.id),
    ):
        resp = client.get(reverse("v2:courses_api-list"), params)
        assert resp.status_code == status.HTTP_200_OK
        result = next(r for r in resp.json()["results"] if r["id"] == course.id)

        bare = Course.objects.get(pk=course.id)
        expected = _get_canonical_runs_per_tag(
            bare.get_filtered_runs(
                courserun_is_enrollable=None, org_id=org_id, contract_id=contract_id
            )
        )
        assert [run["id"] for run in result["courseruns"]] == [
            run.id for run in expected
        ], params
        assert result["courseruns"], params


def test_courses_list_excludes_runs_of_a_deactivated_contract(b2b_contracted_course):
    """
    Deactivating a contract must drop its runs from the payload.

    The ``b2b_contracts`` prefetch is what applies ActiveContractManager, so
    narrowing it with the wrong manager would silently keep serving runs from
    inactive or out-of-window contracts.
    """
    client, course, _org, contract = b2b_contracted_course

    resp = client.get(reverse("v2:courses_api-list"), {"contract_id": contract.id})
    result = next(r for r in resp.json()["results"] if r["id"] == course.id)
    assert result["courseruns"]

    contract.active = False
    contract.save()

    resp = client.get(reverse("v2:courses_api-list"), {"contract_id": contract.id})
    assert resp.json()["results"] == []


def test_course_queryset_courseruns_prefetch_avoids_contract_pages():
    """
    Inspect the queryset directly, without a request.

    A bare ``"b2b_contracts"`` lookup reintroduces the full Wagtail page
    fetch, and that doesn't show up as an extra query - only as a slower
    one - so the query-count budget cannot catch a regression here.
    """
    view = CourseViewSet()
    view.validated_params = CourseViewSet.validated_params
    prefetch = next(
        lookup
        for lookup in view.get_queryset()._prefetch_related_lookups  # noqa: SLF001
        if getattr(lookup, "prefetch_to", None) == "courseruns"
    )
    runs_qs = prefetch.queryset

    assert not runs_qs.query.select_related, runs_qs.query.select_related

    contracts = next(
        lookup
        for lookup in runs_qs._prefetch_related_lookups  # noqa: SLF001
        if getattr(lookup, "prefetch_to", None) == "b2b_contracts"
    )
    assert contracts.queryset.query.deferred_loading[1] is False, (
        "the contracts prefetch must use only(), not defer()"
    )
    assert "organization_id" in contracts.queryset.query.deferred_loading[0]
