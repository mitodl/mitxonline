from datetime import timedelta
from decimal import Decimal
from unittest.mock import ANY

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now
from mitol.common.utils import now_in_utc
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from cms.serializers import ProgramPageSerializer
from courses.constants import PROGRAM_DISPLAY_MODE_COURSE
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    CourseRunGradeFactory,
    EnrollmentModeFactory,
    LearnerProgramRecordShareFactory,
    PartnerSchoolFactory,
    PartnerSchoolProgramFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
    create_program_with_tracks,
    program_with_empty_requirements,  # noqa: F401
    program_with_requirements,  # noqa: F401
)
from courses.models import Department, ProgramRequirement, ProgramRequirementNodeType
from courses.serializers.v1.base import EnrollmentModeSerializer
from courses.serializers.v1.courses import CourseWithCourseRunsSerializer
from courses.serializers.v1.programs import (
    LearnerRecordSerializer,
    ProgramRequirementSerializer,
    ProgramRequirementTreeSerializer,
    ProgramSerializer,
)
from main import features
from main.test_utils import assert_drf_json_equal
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]


@pytest.mark.parametrize(
    "remove_tree",
    [True, False],
)
def test_serialize_program(mock_context, remove_tree, program_with_empty_requirements):  # noqa: F811
    """Test Program serialization"""

    def sort_course_runs(course):
        """
        Sort course runs and enrollment modes in place to ensure consistent ordering for test assertions
        """
        course["courseruns"].sort(key=lambda cr: cr["id"])
        for course_run in course["courseruns"]:
            course_run["enrollment_modes"].sort(key=lambda em: em["mode_slug"])

    run1 = CourseRunFactory.create(
        course__page=None,
        start_date=now() + timedelta(hours=1),
    )
    run1.enrollment_modes.add(
        EnrollmentModeFactory.create(mode=EDX_ENROLLMENT_VERIFIED_MODE)
    )
    course1 = run1.course
    run2 = CourseRunFactory.create(
        course__page=None,
        start_date=now() + timedelta(hours=2),
    )
    run2.enrollment_modes.add(
        EnrollmentModeFactory.create(mode=EDX_ENROLLMENT_VERIFIED_MODE)
    )
    course2 = run2.course
    runs = (  # noqa: F841
        [run1, run2]
        + [
            CourseRunFactory.create(
                course=course1, start_date=now() + timedelta(hours=3)
            )
            for _ in range(2)
        ]
        + [
            CourseRunFactory.create(
                course=course2, start_date=now() + timedelta(hours=3)
            )
            for _ in range(2)
        ]
    )
    departments = [
        Department.objects.create(name=f"department{num}") for num in range(3)
    ]
    course1.departments.set([departments[0], departments[1]])
    course2.departments.set([departments[1], departments[2]])

    formatted_reqs = {"required": [], "electives": []}

    if not remove_tree:
        program_with_empty_requirements.add_requirement(course1)
        program_with_empty_requirements.add_requirement(course2)
        formatted_reqs["required"] = [
            course.id for course in program_with_empty_requirements.required_courses
        ]
        formatted_reqs["electives"] = [
            course.id for course in program_with_empty_requirements.elective_courses
        ]

    data = ProgramSerializer(
        instance=program_with_empty_requirements, context=mock_context
    ).data

    expected_courses = (
        [
            CourseWithCourseRunsSerializer(
                instance=course, context={**mock_context}
            ).data
            for course in [course1, course2]
        ]
        if not remove_tree
        else []
    )

    # Sort course runs and enrollment modes in expected data and actual data to ensure consistent ordering for assertions
    for course in expected_courses:
        sort_course_runs(course)

    for course in data["courses"]:
        sort_course_runs(course)

    assert_drf_json_equal(
        data,
        {
            "title": program_with_empty_requirements.title,
            "readable_id": program_with_empty_requirements.readable_id,
            "id": program_with_empty_requirements.id,
            "courses": expected_courses,
            "requirements": formatted_reqs,
            "req_tree": ProgramRequirementTreeSerializer(
                program_with_empty_requirements.requirements_root
            ).data,
            "page": ProgramPageSerializer(program_with_empty_requirements.page).data,
            "program_type": "Series",
            "departments": [],
            "live": True,
            "enrollment_modes": EnrollmentModeSerializer(
                program_with_empty_requirements.enrollment_modes, many=True
            ).data,
        },
    )


def test_program_requirement_tree_serializer_save():
    """Verify that the ProgramRequirementTreeSerializer validates data"""
    program = ProgramFactory.create()
    course1, course2, _course3 = CourseFactory.create_batch(3)
    root = program.requirements_root

    serializer = ProgramRequirementTreeSerializer(
        instance=root,
        data=[
            {
                "data": {
                    "node_type": "operator",
                    "title": "Required Courses",
                    "operator": "all_of",
                },
                "children": [
                    {"id": None, "data": {"node_type": "course", "course": course1.id}}
                ],
            },
            {
                "data": {
                    "node_type": "operator",
                    "title": "Elective Courses",
                    "operator": "min_number_of",
                    "operator_value": "1",
                },
                "children": [
                    {"id": None, "data": {"node_type": "course", "course": course2.id}}
                ],
            },
        ],
        context={"program": program},
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()

    root.refresh_from_db()
    assert ProgramRequirementTreeSerializer(instance=root).data == [
        {
            "data": {
                "node_type": "program_root",
                "operator": None,
                "operator_value": None,
                "program": program.id,
                "course": None,
                "required_program": None,
                "title": "",
                "elective_flag": False,
                "description": "",
            },
            "id": ANY,
            "children": [
                {
                    "data": {
                        "node_type": "operator",
                        "operator": "all_of",
                        "operator_value": None,
                        "program": program.id,
                        "course": None,
                        "required_program": None,
                        "title": "Required Courses",
                        "elective_flag": False,
                        "description": "",
                    },
                    "id": ANY,
                    "children": [
                        {
                            "data": {
                                "node_type": "course",
                                "operator": None,
                                "operator_value": None,
                                "program": program.id,
                                "course": course1.id,
                                "required_program": None,
                                "title": None,
                                "elective_flag": False,
                                "description": "",
                            },
                            "id": ANY,
                        }
                    ],
                },
                {
                    "data": {
                        "node_type": "operator",
                        "operator": "min_number_of",
                        "operator_value": "1",
                        "program": program.id,
                        "course": None,
                        "required_program": None,
                        "title": "Elective Courses",
                        "elective_flag": False,
                        "description": "",
                    },
                    "id": ANY,
                    "children": [
                        {
                            "data": {
                                "node_type": "course",
                                "operator": None,
                                "operator_value": None,
                                "program": program.id,
                                "course": course2.id,
                                "required_program": None,
                                "title": None,
                                "elective_flag": False,
                                "description": "",
                            },
                            "id": ANY,
                        }
                    ],
                },
            ],
        }
    ]


def test_program_requirement_tree_serializer_rejects_invalid_tree():
    """The tree serializer validates against the program's display mode"""
    program = ProgramFactory.create(display_mode=PROGRAM_DISPLAY_MODE_COURSE)
    required_program = ProgramFactory.create()

    serializer = ProgramRequirementTreeSerializer(
        instance=program.requirements_root,
        data=[
            {
                "data": {
                    "node_type": "operator",
                    "title": "Required Courses",
                    "operator": "all_of",
                },
                "children": [
                    {
                        "id": None,
                        "data": {
                            "node_type": "program",
                            "required_program": required_program.id,
                        },
                    }
                ],
            }
        ],
        context={"program": program},
    )

    assert serializer.is_valid() is False
    assert "cannot require other programs" in str(serializer.errors)


def test_program_requirement_deletion():
    """Verify that saving the requirements for one program doesn't affect other programs"""

    courses = CourseFactory.create_batch(3)

    program1 = ProgramFactory.create()
    program2 = ProgramFactory.create()
    root1 = program1.requirements_root
    root2 = program2.requirements_root

    for root in [root1, root2]:
        program = root.program
        # build the same basic tree structure for both
        required = root.add_child(
            program=program,
            node_type=ProgramRequirementNodeType.OPERATOR,
            title="Required",
            operator=ProgramRequirement.Operator.ALL_OF,
        )
        for course in courses:
            required.add_child(
                program=program,
                node_type=ProgramRequirementNodeType.COURSE,
                course=course,
            )

    expected = list(ProgramRequirement.get_tree(parent=root2))

    # this will delete everything under this tree
    serializer = ProgramRequirementTreeSerializer(instance=root1, data=[])
    serializer.is_valid(raise_exception=True)
    serializer.save()

    assert list(ProgramRequirement.get_tree(parent=root1)) == [
        root1
    ]  # just the one root node
    assert list(ProgramRequirement.get_tree(parent=root2)) == expected


@pytest.mark.parametrize(
    "enrollment_mode", [EDX_ENROLLMENT_VERIFIED_MODE, EDX_ENROLLMENT_AUDIT_MODE]
)
def test_learner_record_serializer(
    mock_context,
    program_with_empty_requirements,  # noqa: F811
    enrollment_mode,
):
    """Verify that saving the requirements for one program doesn't affect other programs"""

    program = program_with_empty_requirements
    courses = CourseFactory.create_batch(3)

    user = mock_context["request"].user

    course_runs = []
    grades = []
    grade_multiplier_to_test_ordering = 1
    for course in courses:
        program.add_requirement(course)
        course_run = CourseRunFactory.create(course=course)
        course_run_enrollment = CourseRunEnrollmentFactory.create(  # noqa: F841
            run=course_run,
            user=user,
            enrollment_mode=enrollment_mode,
        )
        course_runs.append(course_run)

        grades.append(
            CourseRunGradeFactory.create(
                course_run=course_run,
                user=user,
                grade=(0.313133 * grade_multiplier_to_test_ordering),
            )
        )
        grade_multiplier_to_test_ordering += 1

    serialized_data = LearnerRecordSerializer(
        instance=program, context=mock_context
    ).data
    program_requirements_payload = [
        {
            "children": [
                {
                    "children": [
                        {
                            "data": {
                                "course": courses[0].id,
                                "required_program": None,
                                "node_type": "course",
                                "operator": None,
                                "operator_value": None,
                                "program": program.id,
                                "title": "",
                                "elective_flag": False,
                                "description": "",
                            },
                            "id": program.get_requirements_root()
                            .get_children()
                            .first()
                            .get_children()
                            .filter(course=courses[0].id)
                            .first()
                            .id,
                        },
                        {
                            "data": {
                                "course": courses[1].id,
                                "required_program": None,
                                "node_type": "course",
                                "operator": None,
                                "operator_value": None,
                                "program": program.id,
                                "title": "",
                                "elective_flag": False,
                                "description": "",
                            },
                            "id": program.get_requirements_root()
                            .get_children()
                            .first()
                            .get_children()
                            .filter(course=courses[1].id)
                            .first()
                            .id,
                        },
                        {
                            "data": {
                                "course": courses[2].id,
                                "required_program": None,
                                "node_type": "course",
                                "operator": None,
                                "operator_value": None,
                                "program": program.id,
                                "title": "",
                                "elective_flag": False,
                                "description": "",
                            },
                            "id": program.get_requirements_root()
                            .get_children()
                            .first()
                            .get_children()
                            .filter(course=courses[2].id)
                            .first()
                            .id,
                        },
                    ],
                    "data": {
                        "course": None,
                        "required_program": None,
                        "node_type": "operator",
                        "operator": ProgramRequirement.Operator.ALL_OF.value,
                        "operator_value": None,
                        "program": program.id,
                        "title": "Required Courses",
                        "elective_flag": False,
                        "description": "",
                    },
                    "id": program.get_requirements_root().get_children().first().id,
                },
                {
                    "data": {
                        "course": None,
                        "required_program": None,
                        "node_type": "operator",
                        "operator": ProgramRequirement.Operator.MIN_NUMBER_OF.value,
                        "operator_value": "1",
                        "program": program.id,
                        "title": "Elective Courses",
                        "elective_flag": True,
                        "description": "",
                    },
                    "id": program.get_requirements_root().get_children().last().id,
                },
            ],
            "data": {
                "course": None,
                "required_program": None,
                "node_type": "program_root",
                "operator": None,
                "operator_value": None,
                "program": program.id,
                "title": "",
                "elective_flag": False,
                "description": "",
            },
            "id": program.requirements_root.id,
        }
    ]
    user_info_payload = {
        "email": user.email,
        "name": user.name,
    }
    course_0_payload = {
        "certificate": None,
        "grade": {
            "grade": round(grades[0].grade, 2),
            "grade_percent": Decimal(grades[0].grade_percent),
            "letter_grade": grades[0].letter_grade,
            "passed": grades[0].passed,
            "set_by_admin": grades[0].set_by_admin,
        },
        "id": courses[0].id,
        "readable_id": courses[0].readable_id,
        "reqtype": "Required Courses",
        "title": courses[0].title,
        "enrolled": True,
        "date_earned": None,
    }
    if enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE:
        course_0_payload["grade"] = None
    if course_runs[0].certificate_available_date >= now_in_utc() or (
        not course_runs[0].certificate_available_date
        and course_runs[0].end_date >= now_in_utc()
    ):
        course_0_payload["grade"] = None
    assert user_info_payload == serialized_data["user"]
    assert program_requirements_payload == serialized_data["program"]["requirements"]
    assert course_0_payload == serialized_data["program"]["courses"][0]


def test_learner_record_serializer_raises_without_user(program_with_empty_requirements):  # noqa: F811
    """Raises ValidationError when context contains no valid user."""
    with pytest.raises(ValidationError):
        _ = LearnerRecordSerializer(program_with_empty_requirements, context={}).data


def test_learner_record_serializer_raises_with_anonymous_user(
    mocker,
    program_with_empty_requirements,  # noqa: F811
):
    """Raises ValidationError when the request user is anonymous."""
    context = {"request": mocker.Mock(user=AnonymousUser())}
    with pytest.raises(ValidationError):
        _ = LearnerRecordSerializer(
            program_with_empty_requirements, context=context
        ).data


def test_learner_record_serializer_user_from_context_key(
    program_with_empty_requirements,  # noqa: F811
):
    """User passed via context['user'] is used when no request is present."""
    user = UserFactory()
    data = LearnerRecordSerializer(
        program_with_empty_requirements, context={"user": user}
    ).data
    assert data["user"]["email"] == user.email
    assert data["user"]["name"] == user.name
    assert "username" not in data["user"]


def test_learner_record_serializer_anonymous_pull_hides_sharing_and_partners(
    program_with_empty_requirements,  # noqa: F811
):
    """anonymous_pull context causes sharing and partner_schools to be empty."""
    program = program_with_empty_requirements
    user = UserFactory()
    LearnerProgramRecordShareFactory(user=user, program=program, is_active=True)
    PartnerSchoolFactory()
    data = LearnerRecordSerializer(
        program, context={"user": user, "anonymous_pull": True}
    ).data
    assert data["sharing"] == []
    assert data["partner_schools"] == []


def test_learner_record_serializer_with_certificate(program_with_empty_requirements):  # noqa: F811
    """Grade and certificate are populated for a course with a non-revoked certificate."""
    program = program_with_empty_requirements
    user = UserFactory()
    course = CourseFactory()
    program.add_requirement(course)
    course_run = CourseRunFactory(course=course)
    certificate = CourseRunCertificateFactory(user=user, course_run=course_run)
    grade = CourseRunGradeFactory(user=user, course_run=course_run, grade=0.85)

    data = LearnerRecordSerializer(program, context={"user": user}).data
    course_data = data["program"]["courses"][0]

    assert course_data["certificate"] == {
        "uuid": str(certificate.uuid),
        "link": certificate.link,
    }
    assert course_data["grade"]["grade"] == round(grade.grade, 2)
    assert course_data["date_earned"] == serializers.DateTimeField().to_representation(
        certificate.issue_date
    )
    assert course_data["enrolled"] is False


def test_learner_record_serializer_latest_issued_certificate_wins(
    program_with_empty_requirements,  # noqa: F811
):
    """The certificate and date shown come from the latest issued, not latest created."""
    program = program_with_empty_requirements
    user = UserFactory()
    course = CourseFactory()
    program.add_requirement(course)
    newer = CourseRunCertificateFactory(
        user=user,
        course_run=CourseRunFactory(course=course),
        issue_date=now_in_utc() - timedelta(days=1),
    )
    # created after, but issued earlier (e.g. an imported older certificate)
    CourseRunCertificateFactory(
        user=user,
        course_run=CourseRunFactory(course=course),
        issue_date=now_in_utc() - timedelta(days=100),
    )

    course_data = LearnerRecordSerializer(program, context={"user": user}).data[
        "program"
    ]["courses"][0]

    assert course_data["certificate"]["uuid"] == str(newer.uuid)
    assert course_data["date_earned"] == serializers.DateTimeField().to_representation(
        newer.issue_date
    )


def test_learner_record_serializer_enrolled_without_certificate(
    program_with_empty_requirements,  # noqa: F811
):
    """A learner enrolled in a run with no certificate is enrolled, with no date earned."""
    program = program_with_empty_requirements
    user = UserFactory()
    enrolled_course = CourseFactory()
    other_course = CourseFactory()
    program.add_requirement(enrolled_course)
    program.add_requirement(other_course)
    CourseRunEnrollmentFactory(
        user=user, run=CourseRunFactory(course=enrolled_course), active=True
    )
    CourseRunEnrollmentFactory(
        user=user, run=CourseRunFactory(course=other_course), active=False
    )

    courses = {
        c["id"]: c
        for c in LearnerRecordSerializer(program, context={"user": user}).data[
            "program"
        ]["courses"]
    }

    assert courses[enrolled_course.id]["enrolled"] is True
    assert courses[other_course.id]["enrolled"] is False
    assert courses[enrolled_course.id]["date_earned"] is None


def test_learner_record_serializer_revoked_certificate_excluded(
    program_with_empty_requirements,  # noqa: F811
):
    """A revoked certificate does not contribute to grade or certificate output."""
    program = program_with_empty_requirements
    user = UserFactory()
    course = CourseFactory()
    program.add_requirement(course)
    course_run = CourseRunFactory(course=course)
    CourseRunCertificateFactory(user=user, course_run=course_run, is_revoked=True)
    CourseRunGradeFactory(user=user, course_run=course_run)

    data = LearnerRecordSerializer(program, context={"user": user}).data
    course_data = data["program"]["courses"][0]

    assert course_data["certificate"] is None
    assert course_data["grade"] is None


def test_learner_record_serializer_highest_grade_selected(
    program_with_empty_requirements,  # noqa: F811
):
    """When a course has certificates on multiple runs, the highest grade is shown."""
    program = program_with_empty_requirements
    user = UserFactory()
    course = CourseFactory()
    program.add_requirement(course)
    run_low = CourseRunFactory(course=course)
    run_high = CourseRunFactory(course=course)
    CourseRunCertificateFactory(user=user, course_run=run_low)
    CourseRunCertificateFactory(user=user, course_run=run_high)
    CourseRunGradeFactory(user=user, course_run=run_low, grade=0.5)
    high_grade = CourseRunGradeFactory(user=user, course_run=run_high, grade=0.9)

    data = LearnerRecordSerializer(program, context={"user": user}).data
    course_data = data["program"]["courses"][0]

    assert course_data["grade"]["grade"] == round(high_grade.grade, 2)


def test_learner_record_serializer_query_count_independent_of_course_count(
    program_with_empty_requirements,  # noqa: F811
):
    """Certificates, enrollments and grades are fetched in bulk, not per course."""
    program = program_with_empty_requirements
    user = UserFactory()

    def add_courses(count):
        for _ in range(count):
            course = CourseFactory()
            program.add_requirement(course)
            run = CourseRunFactory(course=course)
            CourseRunCertificateFactory(user=user, course_run=run)
            CourseRunGradeFactory(user=user, course_run=run)
            # a second course with no certificate takes the enrollment path
            course = CourseFactory()
            program.add_requirement(course)
            run = CourseRunFactory(
                course=course, certificate_available_date=now() - timedelta(days=1)
            )
            CourseRunEnrollmentFactory(
                user=user, run=run, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
            )
            CourseRunGradeFactory(user=user, course_run=run)

    def count_queries():
        # a fresh instance so cached course/requirement data isn't reused
        fresh = type(program).objects.get(pk=program.pk)
        with CaptureQueriesContext(connection) as ctx:
            LearnerRecordSerializer(fresh, context={"user": user}).data  # noqa: B018
        return len(ctx)

    add_courses(1)
    count_queries()  # warm one-time caches so they don't count against either run
    few = count_queries()
    add_courses(3)
    many = count_queries()

    assert many == few


def test_learner_record_serializer_sharing_and_partner_schools(
    program_with_empty_requirements,  # noqa: F811
):
    """Active shares appear in sharing; inactive shares do not. All partner schools appear."""
    program = program_with_empty_requirements
    user = UserFactory()
    active_share = LearnerProgramRecordShareFactory(
        user=user, program=program, is_active=True
    )
    LearnerProgramRecordShareFactory(user=user, program=program, is_active=False)
    school = PartnerSchoolFactory()

    data = LearnerRecordSerializer(program, context={"user": user}).data

    sharing_uuids = [str(s["share_uuid"]) for s in data["sharing"]]
    assert str(active_share.share_uuid) in sharing_uuids
    assert len(data["sharing"]) == 1
    school_ids = [s["id"] for s in data["partner_schools"]]
    assert school.id in school_ids


def test_program_serializer_returns_null_image_when_no_page():
    """If the program has no page, feature_image_src should be None (null)."""

    program = ProgramFactory.create(page=None)
    page_data = ProgramSerializer(program).data["page"]

    assert "feature_image_src" in page_data
    assert page_data["feature_image_src"] is None


@pytest.mark.parametrize(
    "data",
    [
        {
            "id": None,
            "data": {
                "node_type": ProgramRequirementNodeType.COURSE,
            },
            "children": [],
        },
        {
            "id": 1,
            "data": {
                "node_type": ProgramRequirementNodeType.COURSE,
            },
            "children": [],
        },
        {
            "id": 1,
            "data": {
                "node_type": ProgramRequirementNodeType.COURSE,
            },
        },
        {
            "data": {
                "node_type": ProgramRequirementNodeType.COURSE,
            },
            "children": [],
        },
    ],
)
def test_program_requirement_serializer_valid(data):
    """Verify that the ProgramRequirementSerializer validates data"""
    serializer = ProgramRequirementSerializer(data=data)
    serializer.is_valid(raise_exception=True)


def test_learner_record_only_includes_schools_for_that_program(settings):
    """A learner sharing an SCM record must not see DEDP-only schools."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    scm = ProgramFactory.create()
    dedp = ProgramFactory.create()
    user = UserFactory.create()
    scm_school = PartnerSchoolFactory.create(name="SCM School")
    dedp_school = PartnerSchoolFactory.create(name="DEDP School")
    PartnerSchoolProgramFactory.create(partner_school=scm_school, program=scm)
    PartnerSchoolProgramFactory.create(partner_school=dedp_school, program=dedp)

    data = LearnerRecordSerializer(scm, context={"user": user}).data

    assert [school["name"] for school in data["partner_schools"]] == ["SCM School"]


def test_learner_record_schools_are_alphabetical(settings):
    """The school list is sorted by name regardless of insertion order."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    program = ProgramFactory.create()
    user = UserFactory.create()
    for name in ["Zhejiang University", "Arizona State University", "MIT"]:
        school = PartnerSchoolFactory.create(name=name)
        PartnerSchoolProgramFactory.create(partner_school=school, program=program)

    data = LearnerRecordSerializer(program, context={"user": user}).data

    assert [school["name"] for school in data["partner_schools"]] == [
        "Arizona State University",
        "MIT",
        "Zhejiang University",
    ]


def test_learner_record_school_with_two_recipients_appears_once(settings):
    """Two recipient rows for one school must not duplicate the dropdown entry."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    program = ProgramFactory.create()
    user = UserFactory.create()
    school = PartnerSchoolFactory.create(name="Reykjavik University")
    PartnerSchoolProgramFactory.create(
        partner_school=school, program=program, email="vd@example.com"
    )
    PartnerSchoolProgramFactory.create(
        partner_school=school, program=program, email="cs@example.com"
    )

    data = LearnerRecordSerializer(program, context={"user": user}).data

    assert [school["name"] for school in data["partner_schools"]] == [
        "Reykjavik University"
    ]


def test_learner_record_excludes_unassigned_schools(settings):
    """A school with no program assignment is shown to nobody."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = True
    program = ProgramFactory.create()
    user = UserFactory.create()
    PartnerSchoolFactory.create(name="Unassigned School")

    data = LearnerRecordSerializer(program, context={"user": user}).data

    assert data["partner_schools"] == []


def test_learner_record_shows_all_schools_when_flag_off(settings):
    """With the flag off the pre-12321 behavior is preserved exactly."""
    settings.FEATURES[features.ENABLE_PROGRAM_SPECIFIC_PATHWAY_SCHOOLS] = False
    scm = ProgramFactory.create()
    dedp = ProgramFactory.create()
    user = UserFactory.create()
    scm_school = PartnerSchoolFactory.create(name="SCM School")
    dedp_school = PartnerSchoolFactory.create(name="DEDP School")
    PartnerSchoolProgramFactory.create(partner_school=scm_school, program=scm)
    PartnerSchoolProgramFactory.create(partner_school=dedp_school, program=dedp)

    data = LearnerRecordSerializer(scm, context={"user": user}).data

    assert [school["name"] for school in data["partner_schools"]] == [
        "DEDP School",
        "SCM School",
    ]


def test_program_requirement_tree_serializer_ignores_other_programs_node_ids():
    """A submitted node id from another program's tree creates a new node here instead of moving that one"""
    program, other = ProgramFactory.create_batch(2)
    other_group = other.requirements_root.add_child(
        node_type=ProgramRequirementNodeType.OPERATOR,
        operator=ProgramRequirement.Operator.ALL_OF,
        title="Other Required",
    )

    serializer = ProgramRequirementTreeSerializer(
        instance=program.requirements_root,
        data=[
            {
                "id": other_group.id,
                "data": {
                    "node_type": "operator",
                    "title": "Required",
                    "operator": "all_of",
                },
                "children": [],
            }
        ],
        context={"program": program},
    )

    assert serializer.is_valid(), serializer.errors
    serializer.save()

    other_group.refresh_from_db()
    assert other_group.program == other
    assert program.requirements_root.get_children().get().title == "Required"


def _node(node_type, children=(), **data):
    return {"data": {"node_type": node_type, **data}, "children": list(children)}


def test_program_requirement_tree_serializer_replaces_node_whose_type_changed():
    """A submitted id with another node_type makes a new node; the old one is deleted, clearing enrollments that chose it"""
    tracked = create_program_with_tracks()
    track = tracked.track_nodes[0]
    enrollment = ProgramEnrollmentFactory.create(program=tracked.program, track=track)

    serializer = ProgramRequirementTreeSerializer(
        instance=tracked.program.requirements_root,
        data=[
            {
                "id": track.id,
                **_node(
                    "operator",
                    [_node("course", course=tracked.core_courses[0].id)],
                    title="Required",
                    operator="all_of",
                ),
            }
        ],
        context={"program": tracked.program},
    )

    assert serializer.is_valid(), serializer.errors
    serializer.save()

    assert not ProgramRequirement.objects.filter(id=track.id).exists()
    enrollment.refresh_from_db()
    assert enrollment.track is None


def test_program_requirement_tree_serializer_saves_track():
    """A track node saves and reads back with its description and its groups"""
    program = ProgramFactory.create()
    course = CourseFactory.create()
    group = _node(
        "operator",
        [_node("course", course=course.id)],
        title="Required",
        operator="all_of",
    )
    track = _node(
        "track", [group], title="General Track", description="For generalists."
    )
    container = _node(
        "operator",
        [track],
        title="Tracks",
        operator="min_number_of",
        operator_value="1",
        elective_flag=True,
    )

    serializer = ProgramRequirementTreeSerializer(
        instance=program.requirements_root,
        data=[container],
        context={"program": program},
    )
    assert serializer.is_valid(), serializer.errors
    serializer.save()

    saved = ProgramRequirementTreeSerializer(instance=program.requirements_root).data
    saved_track = saved[0]["children"][0]["children"][0]
    assert saved_track["data"]["node_type"] == "track"
    assert saved_track["data"]["description"] == "For generalists."
    assert saved_track["children"][0]["children"][0]["data"]["course"] == course.id


def test_program_requirement_tree_serializer_validates_the_submitted_tree():
    """The serializer rejects a repeated course, a rule that reads the submitted keys"""
    program = ProgramFactory.create()
    course = CourseFactory.create()

    serializer = ProgramRequirementTreeSerializer(
        instance=program.requirements_root,
        data=[
            _node(
                "operator",
                [_node("course", course=course.id)] * 2,
                title="Required",
                operator="all_of",
            )
        ],
        context={"program": program},
    )

    assert serializer.is_valid() is False
    assert "lists a course more than once" in str(serializer.errors)
