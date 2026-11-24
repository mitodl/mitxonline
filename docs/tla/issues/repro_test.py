"""
Executable versions of the TLA+ issue repros. Each test asserts the CORRECT
behavior, so a failing test means the issue reproduces.
"""

from unittest import mock

import pytest

exec_ns = {}
exec(open("docs/tla/issues/repro_helpers.py").read(), exec_ns)  # noqa: S102
g = exec_ns

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _edx():
    g["mock_edx"]()
    yield
    for p in g["_edx_patches"]:
        try:
            p.stop()
        except RuntimeError:
            pass


def mode(user, obj):
    CRE, PE = g["CourseRunEnrollment"], g["ProgramEnrollment"]
    if hasattr(obj, "courseware_id"):
        row = CRE.all_objects.filter(user=user, run=obj).first()
    else:
        row = PE.all_objects.filter(user=user, program=obj).first()
    return (row.enrollment_mode, row.active) if row else None


def test_01_nested_refund():
    u = g["UserFactory"].create()
    c1, c2 = g["CourseFactory"].create(), g["CourseFactory"].create()
    r1 = g["mk_run"](course=c1, audit=False)
    g["mk_run"](course=c2)
    Q = g["mk_program"](c1)
    P = g["mk_program"](c2)
    P.add_requirement(Q)
    g["buy_program"](u, P)
    oq = g["buy_program"](u, Q)
    g["enroll"](u, r1, mode="verified")   # verified by the program purchase, no run order
    assert mode(u, r1) == ("verified", True)
    g["refund"](oq)
    assert mode(u, r1) == ("verified", True), mode(u, r1)


def test_02_run_refund_no_audit():
    u = g["UserFactory"].create()
    run = g["mk_run"](audit=False)
    o = g["buy_run"](u, run)
    g["refund"](o)
    assert mode(u, run)[0] != "audit", mode(u, run)


def test_03_run_refund_program_entitled():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    run = g["mk_run"](course=course)
    prog = g["mk_program"](course)
    g["buy_program"](u, prog)
    o = g["buy_run"](u, run)
    g["refund"](o)
    assert mode(u, run)[0] == "verified", mode(u, run)


def test_04_unenroll_leaves_verified():
    u = g["UserFactory"].create()
    run = g["mk_run"]()
    g["buy_run"](u, run)
    e = g["CourseRunEnrollment"].objects.get(user=u, run=run)
    g["courses_api"].deactivate_run_enrollment(e, "unenrolled", keep_failed_enrollments=True)
    g["courses_api"].create_local_enrollment(u, run)
    m = mode(u, run)
    paid = g["PaidCourseRun"].objects.filter(user=u, course_run=run).exists()
    assert not (m == ("verified", True) and not paid), (m, paid)


def test_04b_refund_then_reactivate():
    """Learner unenrolls, order is then refunded, webhook reactivates the row."""
    u = g["UserFactory"].create()
    run = g["mk_run"]()
    o = g["buy_run"](u, run)
    e = g["CourseRunEnrollment"].objects.get(user=u, run=run)
    g["courses_api"].deactivate_run_enrollment(e, "unenrolled", keep_failed_enrollments=True)
    g["refund"](o)
    g["courses_api"].create_local_enrollment(u, run)
    assert mode(u, run)[0] != "verified", mode(u, run)


def test_06_upgrade_inactive_program():
    u = g["UserFactory"].create()
    c = g["CourseFactory"].create()
    run = g["mk_run"](course=c)
    prog = g["mk_program"](c)
    g["buy_run"](u, run)
    pe = g["courses_api"].create_program_enrollments(u, [prog])[0]
    pe.active = False
    pe.save()
    g["courses_api"].upgrade_program_enrollment_if_eligible(pe)
    pe.refresh_from_db()
    assert pe.enrollment_mode != "verified", (pe.enrollment_mode, pe.active)


def test_07_refund_after_deferral():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    a, b = g["mk_run"](course=course), g["mk_run"](course=course)
    o = g["buy_run"](u, a)
    g["courses_api"].defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
    g["refund"](o)
    assert mode(u, b)[0] != "verified", (mode(u, a), mode(u, b))


def test_08_defer_between_refund_and_downgrade():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    a, b = g["mk_run"](course=course), g["mk_run"](course=course)
    o = g["buy_run"](u, a)
    g["refund"](o, run_tasks=False)
    g["courses_api"].defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
    g["ecommerce_api"].downgrade_enrollments_from_order(o.pk)
    assert mode(u, b)[0] != "verified", (mode(u, a), mode(u, b))


def test_09_double_deferral():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    a, b, c = (g["mk_run"](course=course) for _ in range(3))
    g["buy_run"](u, a)
    d = g["courses_api"].defer_enrollment
    d(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
    d(u, a.courseware_id, c.courseware_id, keep_failed_enrollments=True, force=True)
    verified = [r for r in (a, b, c) if mode(u, r) == ("verified", True)]
    assert len(verified) <= 1, [r.courseware_id for r in verified]


def test_10_defer_from_audit():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    a, b = g["mk_run"](course=course), g["mk_run"](course=course)
    g["enroll"](u, a, mode="audit")
    g["courses_api"].defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
    assert mode(u, b)[0] != "verified", mode(u, b)


def _contract(**kw):
    from b2b.factories import ContractPageFactory
    return ContractPageFactory.create(membership_type="managed", **kw)


def test_11_program_refund_contract_member():
    u = g["UserFactory"].create()
    contract = _contract()
    c = g["CourseFactory"].create()
    run = g["mk_run"](course=c)
    run.b2b_contracts.add(contract)
    prog = g["mk_program"](c)
    u.b2b_contracts.add(contract)
    o = g["buy_program"](u, prog)
    g["CourseRunEnrollment"].objects.filter(user=u, run=run).update(b2b_contract=contract)
    g["refund"](o)
    assert mode(u, prog)[0] == "verified", mode(u, prog)


def test_12_join_contract_untagged():
    u = g["UserFactory"].create()
    contract = _contract()
    run = g["mk_run"]()
    run.b2b_contracts.add(contract)
    o = g["buy_run"](u, run)
    u.b2b_contracts.add(contract)
    g["refund"](o)
    assert mode(u, run)[0] == "verified", mode(u, run)


def test_14_defer_from_contract():
    u = g["UserFactory"].create()
    contract = _contract()
    course = g["CourseFactory"].create()
    a, pub = g["mk_run"](course=course), g["mk_run"](course=course)
    a.b2b_contracts.add(contract)
    u.b2b_contracts.add(contract)
    g["enroll"](u, a, mode="verified")
    g["CourseRunEnrollment"].objects.filter(user=u, run=a).update(b2b_contract=contract)
    g["courses_api"].defer_enrollment(u, a.courseware_id, pub.courseware_id, keep_failed_enrollments=True)
    paid = g["PaidCourseRun"].objects.filter(user=u, course_run=pub).exists()
    assert not (mode(u, pub)[0] == "verified" and not paid), mode(u, pub)


def test_15_managed_max_learners():
    from b2b.models import UserOrganization
    contract = _contract(max_learners=1)
    org = contract.organization
    for u in [g["UserFactory"].create() for _ in range(3)]:
        UserOrganization.objects.create(user=u, organization=org)
        org.add_user_contracts(u)
    assert contract.get_learners().count() <= 1, contract.get_learners().count()


def test_20_refund_keeps_certificate():
    from courses.models import CourseRunCertificate
    u = g["UserFactory"].create()
    run = g["mk_run"]()
    o = g["buy_run"](u, run)
    g["CourseRunCertificateFactory"].create(user=u, course_run=run)
    g["refund"](o)
    assert not CourseRunCertificate.objects.filter(user=u, course_run=run).exists()


def test_21_program_refund_keeps_program_cert():
    from courses.factories import ProgramCertificateFactory
    from courses.models import ProgramCertificate
    u = g["UserFactory"].create()
    c = g["CourseFactory"].create()
    prog = g["mk_program"](c)
    o = g["buy_program"](u, prog)
    ProgramCertificateFactory.create(user=u, program=prog)
    g["refund"](o)
    assert not ProgramCertificate.objects.filter(user=u, program=prog).exists()


def test_22_course_cert_revoke_program_cert():
    from courses.factories import ProgramCertificateFactory
    from courses.models import ProgramCertificate
    u = g["UserFactory"].create()
    c = g["CourseFactory"].create()
    run = g["mk_run"](course=c)
    prog = g["mk_program"](c)
    g["CourseRunCertificateFactory"].create(user=u, course_run=run)
    ProgramCertificateFactory.create(user=u, program=prog)
    g["courses_api"].manage_course_run_certificate_access(u, run.courseware_id, True)
    assert not ProgramCertificate.objects.filter(user=u, program=prog).exists()


def test_23_cert_without_passing_grade():
    from courses.models import CourseRunCertificate
    u = g["UserFactory"].create()
    run = g["mk_run"]()
    g["buy_run"](u, run)
    grade = g["CourseRunGradeFactory"].create(user=u, course_run=run, grade=0.9, passed=True, set_by_admin=False)
    g["courses_api"].process_course_run_grade_certificate(grade, should_force_create=True)
    assert CourseRunCertificate.objects.filter(user=u, course_run=run).exists()
    g["courses_api"].override_user_grade(u, 0.4, "F", run.courseware_id, should_force_pass=False)
    grade.refresh_from_db()
    g["courses_api"].process_course_run_grade_certificate(grade)
    assert not CourseRunCertificate.objects.filter(user=u, course_run=run).exists()


def test_28_refund_syncs_hubspot():
    from hubspot_sync.task_helpers import sync_hubspot_deal
    u = g["UserFactory"].create()
    run = g["mk_run"]()
    o = g["buy_run"](u, run)
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as ctl, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        sync_hubspot_deal(o)
        assert ctl.apply_async.call_count == 1, "control: the helper itself should queue a sync"
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        g["refund"](o)
        assert sync.apply_async.call_count >= 1


def test_29_defer_syncs_hubspot():
    u = g["UserFactory"].create()
    course = g["CourseFactory"].create()
    a, b = g["mk_run"](course=course), g["mk_run"](course=course)
    o = g["buy_run"](u, a)
    from hubspot_sync.task_helpers import sync_hubspot_deal
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as ctl, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        sync_hubspot_deal(o)
        assert ctl.apply_async.call_count == 1, "control"
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        g["courses_api"].defer_enrollment(u, a.courseware_id, b.courseware_id, keep_failed_enrollments=True)
        assert sync.apply_async.call_count >= 1


def test_32_audit_program_suppresses_deal():
    from hubspot_sync.task_helpers import sync_hubspot_deal
    u = g["UserFactory"].create()
    c = g["CourseFactory"].create()
    run = g["mk_run"](course=c)
    prog = g["mk_program"](c)
    o = g["buy_run"](u, run)
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as ctl, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        sync_hubspot_deal(o)
        assert ctl.apply_async.call_count == 1, "control: no program enrollment yet"
    g["courses_api"].create_program_enrollments(u, [prog])
    with mock.patch("hubspot_sync.task_helpers.tasks.sync_deal_with_hubspot_targeted") as sync, \
         mock.patch("hubspot_sync.task_helpers._resolve_hubspot_token", return_value="tok"):
        sync_hubspot_deal(o)
        assert sync.apply_async.call_count >= 1


def test_13_contract_access_after_membership_removed():
    u = g["UserFactory"].create()
    contract = _contract()
    run = g["mk_run"]()
    run.b2b_contracts.add(contract)
    u.b2b_contracts.add(contract)
    g["enroll"](u, run, mode="verified")
    g["CourseRunEnrollment"].objects.filter(user=u, run=run).update(b2b_contract=contract)
    contract.organization.remove_user_contracts(u)
    assert mode(u, run)[0] != "verified", mode(u, run)


def _flex(settings):
    from django.test import override_settings  # noqa: F401
    settings.UNIFIED_ECOMMERCE_API_KEY = "k"


def test_25_duplicate_external_discounts(settings):
    from flexiblepricing.constants import FlexiblePriceStatus
    from flexiblepricing.factories import FlexiblePriceFactory
    _flex(settings)
    course = g["CourseFactory"].create()
    g["mk_run"](course=course)
    with mock.patch("flexiblepricing.tasks._create_discount_api_call") as call, \
         mock.patch("flexiblepricing.tasks._get_valid_product_id", return_value=1), \
         mock.patch("flexiblepricing.tasks._calculate_discount_amount", return_value=10):
        fp = FlexiblePriceFactory.create(status=FlexiblePriceStatus.APPROVED, courseware_object=course)
        fp.justification = "edited by admin"
        fp.save()
        assert call.call_count == 1, call.call_count


def test_27_retired_tier_drops_discount():
    from flexiblepricing.api import determine_courseware_flexible_price_discount
    from flexiblepricing.constants import FlexiblePriceStatus
    from flexiblepricing.factories import FlexiblePriceFactory
    from ecommerce.factories import ProductFactory
    import reversion
    course = g["CourseFactory"].create()
    run = g["mk_run"](course=course)
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=run)
    fp = FlexiblePriceFactory.create(status=FlexiblePriceStatus.APPROVED, courseware_object=course)
    fp.tier.discount.activation_date = None
    fp.tier.discount.expiration_date = None
    fp.tier.discount.save()
    assert determine_courseware_flexible_price_discount(product, fp.user) is not None, "control"
    fp.tier.current = False
    fp.tier.save()
    assert determine_courseware_flexible_price_discount(product, fp.user) is not None
