"""
Helpers for reproducing the TLA+ findings in a Django shell.

Load inside `shell_plus` with:
    exec(open("docs/tla/issues/repro_helpers.py").read())

Dev/test data only. Run it against a local database, never production.
edX calls are patched out, so nothing leaves the process.
"""

from decimal import Decimal
from unittest import mock

import reversion

from courses import api as courses_api
from courses.constants import (
    ENROLL_CHANGE_STATUS_DEFERRED,  # noqa: F401
)
from courses.factories import (
    CourseFactory,
    CourseRunCertificateFactory,  # noqa: F401
    CourseRunFactory,
    CourseRunGradeFactory,  # noqa: F401
    EnrollmentModeFactory,
    ProgramFactory,
)
from courses.models import (
    CourseRunEnrollment,
    PaidCourseRun,
    PaidProgram,
    ProgramEnrollment,
)
from ecommerce import api as ecommerce_api
from ecommerce.factories import make_purchase
from ecommerce.models import Order
from users.factories import UserFactory

_edx_patches = [
    mock.patch("courses.api.enroll_in_edx_course_runs"),
    mock.patch("courses.api.unenroll_edx_course_run"),
]


def mock_edx():
    """Stop calls to Open edX for this shell session."""
    for patch in _edx_patches:
        patch.start()


def mk_run(*, audit=True, course=None, **kwargs):
    """A live run that is open for enrollment, with or without an audit track."""
    run = CourseRunFactory.create(course=course or CourseFactory.create(), **kwargs)
    run.enrollment_modes.clear()
    if audit:
        run.enrollment_modes.add(EnrollmentModeFactory.create(mode_slug="audit"))
    run.enrollment_modes.add(EnrollmentModeFactory.create(mode_slug="verified"))
    return run


def mk_program(*courses):
    """A program whose requirement tree contains the given courses."""
    program = ProgramFactory.create()
    for course in courses:
        program.add_requirement(course)
    return program


def enroll(user, run, mode="audit"):
    """Enroll through the app code path used by checkout."""
    enrollments, _ = courses_api.create_run_enrollments(
        user,
        [run],
        mode=mode,
        keep_failed_enrollments=True,
        skip_compliance_check=True,
        skip_country_block_check=True,
    )
    return enrollments[0]


def buy_run(user, run, price="100.00"):
    """A fulfilled order for the run, a PaidCourseRun row and a verified enrollment."""
    line = make_purchase(user, run, Decimal(price))
    PaidCourseRun.objects.create(user=user, course_run=run, order=line.order)
    enroll(user, run, mode="verified")
    return Order.objects.get(pk=line.order_id)


def buy_program(user, program, price="500.00"):
    """A fulfilled order for the program, a PaidProgram row, verified program enrollment."""
    line = make_purchase(user, program, Decimal(price))
    PaidProgram.objects.create(user=user, program=program, order=line.order)
    courses_api.create_program_enrollments(user, [program], enrollment_mode="verified")
    return Order.objects.get(pk=line.order_id)


def refund(order, *, run_tasks=True):
    """
    Record the refund the way the payment processor path does, then run the
    body of the Celery downgrade task (perform_downgrade_from_order) inline.
    """
    ecommerce_api.record_order_refund(
        Order.objects.get(pk=order.pk),
        api_response_data={"id": f"re_{order.pk}"},
        amount=order.total_price_paid,
        reason="repro",
        unenroll=False,
    )
    if run_tasks:
        ecommerce_api.downgrade_enrollments_from_order(order.pk)


def show(user, *objs):
    """Print the mode and active flag of the learner's enrollments."""
    for obj in objs:
        model = ProgramEnrollment if hasattr(obj, "readable_id") and not hasattr(obj, "courseware_id") else CourseRunEnrollment
        key = {"program": obj} if model is ProgramEnrollment else {"run": obj}
        row = model.all_objects.filter(user=user, **key).first()
        label = getattr(obj, "courseware_id", None) or getattr(obj, "readable_id", obj)
        print(label, "->", (row.enrollment_mode, row.active) if row else "no enrollment")
