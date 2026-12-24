from django.contrib.auth import get_user_model

from courses.models import CourseRun, CourseRunCertificate, Program, ProgramCertificate
from main.test_utils import drf_datetime

User = get_user_model()


def maybe_serialize_program_cert(
    program: Program, user: "User", *, with_issue_date=False
):
    cert = ProgramCertificate.objects.filter(program=program, user=user).first()
    return (
        {
            "uuid": str(cert.uuid),
            "link": cert.link,
            **(
                {"issue_date": drf_datetime(cert.issue_date)} if with_issue_date else {}
            ),
        }
        if cert
        else None
    )


def maybe_serialize_course_cert(run: CourseRun, user: "User", *, with_issue_date=False):
    cert = CourseRunCertificate.objects.filter(course_run=run, user=user).first()
    return (
        {
            "uuid": str(cert.uuid),
            "link": cert.link,
            **(
                {"issue_date": drf_datetime(cert.issue_date)} if with_issue_date else {}
            ),
        }
        if cert
        else None
    )
