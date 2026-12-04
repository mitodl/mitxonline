from django.urls import path
from rest_framework import routers

from courses.views import v1

app_name = "courses"

router = routers.SimpleRouter()
router.register(r"programs", v1.ProgramViewSet, basename="programs_api")
router.register(r"courses", v1.CourseViewSet, basename="courses_api")
router.register(r"course_runs", v1.CourseRunViewSet, basename="course_runs_api")
router.register(r"departments", v1.DepartmentViewSet, basename="departments_api")
router.register(
    r"enrollments", v1.UserEnrollmentsApiViewSet, basename="user-enrollments-api"
)
router.register(
    r"partnerschools", v1.PartnerSchoolViewSet, basename="partner_schools_api"
)
router.register(
    r"program_enrollments",
    v1.UserProgramEnrollmentsViewSet,
    basename="user_program_enrollments_api",
)

urlpatterns = [
    *router.urls,
    path("records/", v1.ListLearnerRecordsView.as_view(), name="learner-records"),
    path(
        "records/program/<int:pk>/",
        v1.GetLearnerRecordView.as_view(),
        name="learner-record",
    ),
    path(
        "records/program/<int:pk>/share/",
        v1.LearnerRecordShareView.as_view(),
        name="learner-record-share",
    ),
    path(
        "records/program/<int:pk>/revoke/",
        v1.RevokeLearnerRecordShareView.as_view(),
        name="learner-record-revoke",
    ),
    path(
        "records/shared/<uuid:uuid>/",
        v1.LearnerRecordFromUUIDView.as_view(),
        name="learner-record-shared",
    ),
]
