"""Tests for Ecommerce api"""

import itertools
import logging
import random
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import call
from urllib.parse import parse_qs, urljoin
from zoneinfo import ZoneInfo

import freezegun
import pytest
import reversion
from CyberSource.rest import ApiException
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from factory import Faker, fuzzy
from mitol.common.utils.datetime import now_in_utc
from mitol.payment_gateway.api import CartItem, PaymentGateway, ProcessorResponse
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    MITOL_PAYMENT_GATEWAY_STRIPE,
)
from reversion.models import Version
from stripe import (
    APIConnectionError,
    InvalidRequestError,
    convert_to_stripe_object,
)
from zeal import zeal_context

from b2b.constants import CONTRACT_MEMBERSHIP_CODE
from b2b.factories import ContractPageFactory
from compliance.exceptions import ExportComplianceDataError
from compliance.factories import ExportComplianceLogFactory
from compliance.models import ExportComplianceDecision, ExportComplianceLog
from courses.constants import (
    ENROLL_CHANGE_STATUS_REFUNDED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.factories import (
    CourseRunEnrollmentFactory,
    CourseRunFactory,
    ProgramEnrollmentFactory,
    ProgramFactory,
)
from courses.models import PaidCourseRun, PaidProgram
from ecommerce import api as api_module
from ecommerce.api import (
    ANONYMOUS_BASKET_SESSION_KEY,
    _cancel_if_no_stripe_session,
    _has_gateway_refundable_payment,
    _retrieve_pending_cybersource_orders,
    add_product_to_basket,
    apply_discount_to_basket,
    apply_user_discounts,
    assess_basket_tax,
    assess_basket_tax_for_display,
    auto_refund_request,
    check_and_process_pending_orders_for_resolution,
    check_basket_discounts_for_validity,
    check_for_double_spent_sources,
    check_for_duplicate_discount_redemptions,
    claim_anonymous_basket,
    create_verified_program_course_run_enrollment,
    create_verified_program_course_run_order,
    create_verified_program_discount,
    cull_anonymous_baskets,
    cull_stale_pending_orders,
    downgrade_enrollments_from_order,
    downgrade_learner_from_order,
    establish_basket,
    establish_basket_for_request,
    expire_stripe_checkout_session,
    find_order_for_stripe_payment_intent,
    find_order_for_stripe_payment_record,
    find_paid_program_order_for_zero_value_order,
    fulfill_completed_order,
    fulfill_order_from_cybersource_transaction,
    generate_checkout_payload,
    get_anonymous_basket_id,
    get_auto_apply_discounts_for_basket,
    get_checkout_cancel_url,
    get_checkout_success_url,
    is_checkout_cancel_signed,
    locate_basket,
    log_stripe_event,
    process_cybersource_payment_response,
    process_stripe_checkout_async_payment_failed,
    process_stripe_checkout_completed,
    process_stripe_checkout_expired,
    process_stripe_refund_updated,
    quote_user_price,
    refund_order,
    restore_paid_course_run_enrollment,
    sign_checkout_cancel,
    supersede_open_stripe_checkouts,
    unenroll_learner_from_order,
)
from ecommerce.constants import (
    ADMIN_FULFILLED_PAYMENT_DATA,
    BASKET_UPDATE_ADD_ITEM,
    BASKET_UPDATE_CLAIM,
    DISCOUNT_TYPE_DOLLARS_OFF,
    DISCOUNT_TYPE_FIXED_PRICE,
    DISCOUNT_TYPE_PERCENT_OFF,
    PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
    REDEMPTION_TYPE_INTERNAL,
    REFUND_WINDOW_DAYS,
    STRIPE_CANCEL_REASON_EXPIRED_UNPAID,
    STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
    STRIPE_CHECKOUT_SESSION_STATUS_EXPIRED,
    STRIPE_CHECKOUT_SESSION_STATUS_OPEN,
    STRIPE_ERROR_CODE_RESOURCE_MISSING,
    STRIPE_EVENT_CHARGE_REFUND_UPDATED,
    STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
    STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
    STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED,
    STRIPE_EVENT_REFUND_UPDATED,
    STRIPE_OBJECT_CHECKOUT_SESSION,
    STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
    STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
    STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
    STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
    STRIPE_PAYMENT_INTENT_STATUS_PROCESSING,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_ACTION,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CAPTURE,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CONFIRMATION,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD,
    STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
    STRIPE_PAYMENT_STATUS_NPR,
    STRIPE_PAYMENT_STATUS_PAID,
    STRIPE_PAYMENT_STATUS_UNPAID,
    STRIPE_REFUND_PENDING_MESSAGE,
    STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
    TRANSACTION_TYPE_PAYMENT,
    TRANSACTION_TYPE_REFUND,
    ZERO_PAYMENT_DATA,
    DiscountApplication,
)
from ecommerce.exceptions import (
    VerifiedProgramCourseNotInProgramError,
    VerifiedProgramNoEnrollmentError,
    VerifiedProgramNoProductError,
)
from ecommerce.factories import (
    BasketFactory,
    BasketItemFactory,
    DiscountRedemptionFactory,
    InternalDiscountFactory,
    LineFactory,
    OneTimeDiscountFactory,
    OneTimePerUserDiscountFactory,
    OrderFactory,
    PaidAmountOffDiscountFactory,
    ProductFactory,
    TaxRateFactory,
    TransactionFactory,
    UnlimitedUseDiscountFactory,
    locate_test_basket,
    make_purchase,
)
from ecommerce.fixtures import (
    stripe_checkout_session,
    stripe_event,
    stripe_payment_intent,
    stripe_refund,
)
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    BasketItemTax,
    DiscountProduct,
    DiscountRedemption,
    FulfilledOrder,
    Line,
    Order,
    OrderStatus,
    PendingOrder,
    Product,
    RefundRequest,
    RefundRequestStatus,
    StripeEventLog,
    TaxRate,
    Transaction,
    UserDiscount,
)
from ecommerce.tasks import process_refund_request
from ecommerce.tax import TaxRateVersionError, get_tax_determination_for_locations
from flexiblepricing.constants import FlexiblePriceStatus
from flexiblepricing.factories import (
    FlexiblePriceFactory,
    FlexiblePriceTierFactory,
    approve_flexible_price,
)
from location import api as location_api
from location.constants import (
    GEOLOCATION_TYPE_GEOIP,
    GEOLOCATION_TYPE_NONE,
    LOCATION_FLAG_RULE_MATCH_ANY,
    LOCATION_FLAG_TYPE_TAX,
)
from location.dataclasses import UserCalculatedLocation
from location.factories import LocationFlagFactory
from main import features
from main.constants import (
    USER_MSG_TYPE_LOCATION_CHANGED,
    USER_MSG_TYPE_PAYMENT_ERROR,
    USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
    USER_MSG_TYPE_PROFILE_INCOMPLETE,
)
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from openedx.factories import OpenEdxUserFactory
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def fulfilled_order():
    """Fixture for creating a fulfilled order"""
    return OrderFactory.create(state=OrderStatus.FULFILLED)


@pytest.fixture
def fulfilled_transaction(fulfilled_order):
    """Fixture to creating a fulfilled transaction"""
    payment_amount = 10.00
    fulfilled_sample = {
        "transaction_id": "1234",
        "req_amount": payment_amount,
        "req_currency": "USD",
    }

    return TransactionFactory.create(
        transaction_id="1234",
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data=fulfilled_sample,
        order=fulfilled_order,
    )


@pytest.fixture
def fulfilled_paypal_transaction(fulfilled_order):
    """Fixture to creating a fulfilled transaction"""
    payment_amount = 10.00
    fulfilled_sample = {
        "transaction_id": "1234",
        "req_amount": payment_amount,
        "req_currency": "USD",
        "paypal_token": "EC-" + str(fuzzy.FuzzyText(length=17)),
        "paypal_payer_id": str(fuzzy.FuzzyText(length=13)),
        "paypal_fee_amount": payment_amount,
        "paypal_payer_status": "unverified",
        "paypal_address_status": "Confirmed",
        "paypal_customer_email": str(Faker("ascii_email")),
        "paypal_payment_status": "Completed",
        "paypal_pending_reason": "order",
    }

    return TransactionFactory.create(
        transaction_id="1234",
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data=fulfilled_sample,
        order=fulfilled_order,
    )


@pytest.fixture
def products():
    with reversion.create_revision():
        return ProductFactory.create_batch(5)


@pytest.fixture
def user(db):
    """Creates a user"""
    return UserFactory.create()


@pytest.fixture(autouse=True)
def mock_create_run_enrollments(mocker):
    return mocker.patch(
        "courses.api.create_run_enrollments", autospec=True, return_value=([], True)
    )


@pytest.fixture
def mock_hubspot_order(mocker):
    """Mock sync_deal_with_hubspot."""

    return mocker.patch("hubspot_sync.api.sync_deal_with_hubspot")


@pytest.fixture
def bootstrapped_verified_program():
    """
    Returns a bootstrapped program.

    Bootstrapped means you get back:
    - a program
    - a product for the program
    - a course associated with the program (as a requirement)
    - a course run
    - a product for the course run

    Returns:
    - tuple of the above things in that order
    """
    program = ProgramFactory.create()
    prog_ctype = ContentType.objects.get_for_model(program)
    with reversion.create_revision():
        prog_product = Product.objects.create(
            content_type=prog_ctype,
            object_id=program.id,
            price=10,
        )

    courserun = CourseRunFactory.create()
    program.add_requirement(courserun.course)

    cr_ctype = ContentType.objects.get_for_model(courserun)
    with reversion.create_revision():
        cr_product = Product.objects.create(
            content_type=cr_ctype, object_id=courserun.id, price=10
        )

    return (
        program,
        prog_product,
        courserun.course,
        courserun,
        cr_product,
    )


def test_cybersource_refund_no_order():
    """Tests that refund_order throws FulfilledOrder.DoesNotExist exception when the order doesn't exist"""

    with pytest.raises(FulfilledOrder.DoesNotExist):
        refund_order(order_id=1)  # Caling refund with random Id


def create_basket(user, products):
    """
    Bootstraps a basket with a product in it for testing the discount
    redemption APIs
    TODO: this should probably just be a factory
    """
    basket = Basket(user=user)
    basket.save()
    locate_test_basket(basket)

    basket_item = BasketItem(
        product=products[random.randrange(0, len(products))],  # noqa: S311
        basket=basket,
        quantity=1,
    )
    basket_item.save()

    return basket


def authed_request(user):
    """Return a RequestFactory with the user attached."""

    rf = RequestFactory()
    request = rf.get("/")
    request.user = user
    request.session = {}

    return request


def create_pending_order(user):
    """
    Call generate_checkout_payload to create a PendingOrder with a realistic
    CyberSource payload.
    """

    return generate_checkout_payload(authed_request(user))


@pytest.mark.parametrize(
    "order_state",
    [
        OrderStatus.REFUNDED,
        OrderStatus.ERRORED,
        OrderStatus.PENDING,
        OrderStatus.DECLINED,
        OrderStatus.CANCELED,
        OrderStatus.REVIEW,
    ],
)
def test_cybersource_refund_no_fulfilled_order(order_state):
    """Test that refund_order returns logs properly and False when there is no Fulfilled order against
    the given order_id
    """

    unfulfilled_order = OrderFactory.create(state=order_state)
    refund_response, message = refund_order(order_id=unfulfilled_order.id)
    assert f"Order with order_id {unfulfilled_order.id} is not in fulfilled state."  # noqa: PLW0129
    assert refund_response is False
    assert "is not in fulfilled state." in message


def test_cybersource_refund_no_order_id():
    """Test that refund_order returns logs properly and False when there is no Fulfilled order against
    the given order_id
    """

    refund_response, message = refund_order()
    assert "Either order_id or reference_number is required to fetch the Order."  # noqa: PLW0129
    assert refund_response is False
    assert "Either order_id or reference_number" in message


def test_cybersource_order_no_transaction(fulfilled_order):
    """
    Test that refund_order returns False when there is no transaction against a fulfilled order
    Ideally, there should be a payment type transaction for a fulfilled order
    """

    fulfilled_order = OrderFactory.create(state=OrderStatus.FULFILLED)
    refund_response, message = refund_order(order_id=fulfilled_order.id)
    assert f"There is no associated transaction against order_id {fulfilled_order.id}."  # noqa: PLW0129
    assert refund_response is False
    assert "There is no associated transaction" in message


@pytest.mark.parametrize(
    "order_state, unenroll",  # noqa: PT006
    [
        (ProcessorResponse.STATE_PENDING, True),
        (ProcessorResponse.STATE_DUPLICATE, True),
        (ProcessorResponse.STATE_PENDING, False),
        (ProcessorResponse.STATE_DUPLICATE, False),
    ],
)
def test_order_refund_success(
    mocker,
    order_state,
    unenroll,
    fulfilled_transaction,
    django_capture_on_commit_callbacks,
):
    """Test that appropriate data is created for a successful refund and it's state changes to REFUNDED"""
    sample_response_data = {
        "id": "12345",  # it only has id in refund response, no transaction_id
        "refundAmountDetails": {"refundAmount": float(fulfilled_transaction.amount)},
    }
    sample_response = ProcessorResponse(
        state=order_state,
        response_data=sample_response_data,
        transaction_id="1234",
        message="",
        response_code="",
    )
    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )

    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        return_value=sample_response,
    )

    if order_state == ProcessorResponse.STATE_DUPLICATE:
        with pytest.raises(Exception) as e:  # noqa: PT011, F841
            refund_success, _ = refund_order(
                order_id=fulfilled_transaction.order.id, unenroll=unenroll
            )

        return
    else:
        with django_capture_on_commit_callbacks(execute=True):
            refund_success, _ = refund_order(
                order_id=fulfilled_transaction.order.id, unenroll=unenroll
            )

    # There should be two transaction objects (One for payment and other for refund)
    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_PAYMENT,
        ).count()
        == 1
    )
    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_REFUND,
        ).count()
        == 1
    )
    assert refund_success is True

    # Unenrollment task should only run if unenrollment was requested
    if unenroll:
        downgrade_task_mock.assert_called_once_with(fulfilled_transaction.order.id)
    else:
        assert not downgrade_task_mock.called

    # Refund transaction object should have appropriate data
    refund_transaction = Transaction.objects.filter(
        order=fulfilled_transaction.order.id, transaction_type=TRANSACTION_TYPE_REFUND
    ).first()

    assert refund_transaction.data == sample_response_data
    assert refund_transaction.amount == fulfilled_transaction.amount

    # The state of the order should be REFUNDED after a successful refund
    fulfilled_transaction.order.refresh_from_db()
    assert fulfilled_transaction.order.state == OrderStatus.REFUNDED


@pytest.mark.parametrize("unenroll", [True, False])
def test_order_refund_success_with_ref_num(
    mocker, unenroll, fulfilled_transaction, django_capture_on_commit_callbacks
):
    """Test a successful refund based only on reference number"""
    sample_response_data = {
        "id": "12345",
        "refundAmountDetails": {"refundAmount": float(fulfilled_transaction.amount)},
    }
    sample_response = ProcessorResponse(
        state=ProcessorResponse.STATE_PENDING,
        response_data=sample_response_data,
        transaction_id="1234",
        message="",
        response_code="",
    )
    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )

    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        return_value=sample_response,
    )
    with django_capture_on_commit_callbacks(execute=True):
        refund_success, message = refund_order(
            reference_number=fulfilled_transaction.order.reference_number,
            unenroll=unenroll,
        )
    # There should be two transaction objects (One for payment and other for refund)
    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_PAYMENT,
        ).count()
        == 1
    )
    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_REFUND,
        ).count()
        == 1
    )
    assert refund_success is True
    assert message == ""

    # Unenrollment task should only run if unenrollment was requested
    if unenroll:
        downgrade_task_mock.assert_called_once_with(fulfilled_transaction.order.id)
    else:
        assert not downgrade_task_mock.called

    # Refund transaction object should have appropriate data
    refund_transaction = Transaction.objects.filter(
        order=fulfilled_transaction.order.id, transaction_type=TRANSACTION_TYPE_REFUND
    ).first()

    assert refund_transaction.data == sample_response_data
    assert refund_transaction.amount == fulfilled_transaction.amount

    # The state of the order should be REFUNDED after a successful refund
    fulfilled_transaction.order.refresh_from_db()
    assert fulfilled_transaction.order.state == OrderStatus.REFUNDED


def test_order_refund_failure(mocker, fulfilled_transaction):
    """Test that refund operation returns False when there was a failure in refund"""
    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        side_effect=ApiException(),
    )
    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )

    with pytest.raises(ApiException):  # noqa: PT012
        refund_response, _ = refund_order(order_id=fulfilled_transaction.order.id)
        assert refund_response is False
    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_REFUND,
        ).count()
        == 0
    )
    # Unenrollment task should not run when API fails
    assert not downgrade_task_mock.called


def test_order_refund_failure_no_exception(mocker, fulfilled_transaction):
    """Test that refund operation throws an exception if the gateway returns an error state"""
    error_return = {
        "state": ProcessorResponse.STATE_ERROR,
        "message": "This is an error message. Testing 123456",
    }

    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        returns=error_return,
    )
    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )

    with pytest.raises(Exception) as exc:  # noqa: PT011, PT012
        refund_response = refund_order(order_id=fulfilled_transaction.order.id)  # noqa: F841
        assert "Testing 123456" in str(exc)

    assert (
        Transaction.objects.filter(
            order=fulfilled_transaction.order.id,
            transaction_type=TRANSACTION_TYPE_REFUND,
        ).count()
        == 0
    )
    # Unenrollment task should not run when API fails
    assert not downgrade_task_mock.called


def test_order_refund_missing_transaction_id_in_data(mocker, fulfilled_order):
    """Refund should succeed when transaction_id is absent from Transaction.data but present on the model field."""
    payment_amount = 10.00
    # Simulate a legacy record where .data lacks transaction_id
    transaction = TransactionFactory.create(
        transaction_id="legacy-txn-id",
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data={"req_amount": payment_amount, "req_currency": "USD"},
        order=fulfilled_order,
    )
    sample_response = ProcessorResponse(
        state=ProcessorResponse.STATE_PENDING,
        response_data={"id": "12345"},
        transaction_id="legacy-txn-id",
        message="",
        response_code="",
    )
    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        return_value=sample_response,
    )
    refund_success, _ = refund_order(order_id=transaction.order.id)
    assert refund_success is True


@pytest.mark.parametrize(
    ("redeems_program_discount", "later_program_purchase"),
    [(True, False), (True, True), (False, False)],
)
def test_order_refund_zero_payment(
    mocker, user, redeems_program_discount, later_program_purchase
):
    """
    A $0 order isn't refunded, and the message points at the paid program
    order whose internal discount granted it, if there is one - not a later
    purchase of another program with the same course, and not for a $0 order
    that didn't come from a program.
    """
    run = CourseRunFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(run.course)
    program_order = make_purchase(user, program, Decimal("1524.60")).order
    zero_order = make_purchase(user, run, Decimal("1000.00"), paid=Decimal(0)).order
    if redeems_program_discount:
        DiscountRedemption.objects.create(
            redemption_date=now_in_utc(),
            redeemed_by=user,
            redeemed_discount=create_verified_program_discount(program),
            redeemed_order=zero_order,
        )
    if later_program_purchase:
        other_program = ProgramFactory.create()
        other_program.add_requirement(run.course)
        other_order = make_purchase(user, other_program, Decimal("900.00")).order
    TransactionFactory.create(
        order=zero_order,
        amount=0,
        transaction_id=str(uuid.uuid4()),
        data=ZERO_PAYMENT_DATA,
    )
    start_refund_mock = mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund"
    )
    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )

    refund_success, message = refund_order(
        reference_number=zero_order.reference_number, unenroll=True
    )

    assert refund_success is False
    assert f"Order {zero_order.reference_number} is a $0 order" in message
    if redeems_program_discount:
        assert program_order.reference_number in message
    else:
        assert "program order" not in message
    if later_program_purchase:
        assert other_order.reference_number not in message
    start_refund_mock.assert_not_called()
    downgrade_task_mock.assert_not_called()
    zero_order.refresh_from_db()
    assert zero_order.state == OrderStatus.FULFILLED
    assert not zero_order.transactions.filter(
        transaction_type=TRANSACTION_TYPE_REFUND
    ).exists()


@pytest.mark.parametrize(
    ("program_payment_data", "expected_ending"),
    [
        (
            {"transaction_id": "1234", "req_amount": "1524.60", "req_currency": "USD"},
            " - refund that order instead.",
        ),
        (
            ADMIN_FULFILLED_PAYMENT_DATA,
            ", which has no payment gateway transaction to refund - Finance needs to refund it manually.",
        ),
        (
            {
                "transaction_id": "1234",
                "req_amount": "1524.60",
                "req_currency": "USD",
                "paypal_token": "EC-1234",
            },
            ", which has no payment gateway transaction to refund - Finance needs to refund it manually.",
        ),
    ],
)
def test_order_refund_zero_payment_program_order_payment(
    user, program_payment_data, expected_ending
):
    """
    The $0 refund message only says to refund the program order when its
    payment can be refunded through the gateway; an administratively fulfilled
    or PayPal program order is named, but left to Finance.
    """
    run = CourseRunFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(run.course)
    program_order = make_purchase(user, program, Decimal("1524.60")).order
    TransactionFactory.create(
        order=program_order,
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        transaction_id=str(uuid.uuid4()),
        data=program_payment_data,
    )
    zero_order = make_purchase(user, run, Decimal("1000.00"), paid=Decimal(0)).order
    DiscountRedemptionFactory.create(
        redeemed_by=user,
        redeemed_discount=create_verified_program_discount(program),
        redeemed_order=zero_order,
    )
    TransactionFactory.create(
        order=zero_order,
        amount=0,
        transaction_id=str(uuid.uuid4()),
        data=ZERO_PAYMENT_DATA,
    )

    refund_success, message = refund_order(reference_number=zero_order.reference_number)

    assert refund_success is False
    assert message.endswith(
        f"granted by program order {program_order.reference_number}{expected_ending}"
    )


@pytest.mark.parametrize(
    ("purchases", "expected_index"),
    [
        (["paid", "zero", "paid"], 0),
        (["zero", "paid"], None),
        (["paid", "paid", "zero"], None),
        (["free_with_paid_course", "zero"], None),
    ],
)
def test_find_paid_program_order_for_zero_value_order(user, purchases, expected_index):
    """
    Only a single order placed before the $0 order, with a paid line for the
    program, is the granting order. Later, ambiguous, and fully discounted
    program purchases aren't.
    """
    run = CourseRunFactory.create()
    program = ProgramFactory.create()
    program.add_requirement(run.course)
    with reversion.create_revision():
        run_product = ProductFactory.create(purchasable_object=run, price=1000)
        program_product = ProductFactory.create(purchasable_object=program, price=1524)
        other_product = ProductFactory.create(
            purchasable_object=CourseRunFactory.create(), price=500
        )

    def place_order(*lines):
        order = OrderFactory.create(
            purchaser=user,
            state=OrderStatus.FULFILLED,
            total_price_paid=sum(paid for _, paid in lines),
        )
        for product, paid in lines:
            Line.objects.create(
                order=order,
                purchased_object_id=product.object_id,
                purchased_content_type_id=product.content_type_id,
                product_version=Version.objects.get_for_object(product).first(),
                quantity=1,
                discounted_unit_price=paid,
            )
        return order

    program_orders = []
    zero_order = None
    for purchase in purchases:
        if purchase == "zero":
            zero_order = place_order((run_product, Decimal(0)))
        elif purchase == "paid":
            program_orders.append(place_order((program_product, Decimal(1524))))
        else:
            # A free program bought alongside a paid course: the order total
            # is positive, but nothing was paid for the program.
            program_orders.append(
                place_order(
                    (program_product, Decimal(0)), (other_product, Decimal(500))
                )
            )

    DiscountRedemptionFactory.create(
        redeemed_by=user,
        redeemed_discount=create_verified_program_discount(program),
        redeemed_order=zero_order,
    )

    expected = None if expected_index is None else program_orders[expected_index]
    assert find_paid_program_order_for_zero_value_order(zero_order) == expected


def test_paypal_refunds(fulfilled_paypal_transaction):
    """PayPal transactions should fail before they get to the payment gateway."""

    with pytest.raises(Exception) as exc:  # noqa: PT011, PT012
        refund_order(order_id=fulfilled_paypal_transaction.order.id)
        assert "PayPal" in exc


@pytest.fixture
def auto_refund_gateway(mocker):
    """Stub the gateway to accept refunds, and the downgrade task."""
    mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    return mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        return_value=ProcessorResponse(
            state=ProcessorResponse.STATE_PENDING,
            response_data={"id": "12345"},
            transaction_id="1234",
            message="",
            response_code="",
        ),
    )


def _refund_request(order):
    return RefundRequest.objects.create(
        order=order, user=order.purchaser, consent_given=True
    )


def test_auto_refund_request_refunds_and_approves(
    mocker, fulfilled_transaction, auto_refund_gateway
):
    """An in-window order is refunded with unenrollment and the request approved."""
    order = fulfilled_transaction.order
    request = _refund_request(order)
    refund_mock = mocker.patch("ecommerce.api.refund_order", wraps=refund_order)

    assert auto_refund_request(request.id) == (True, "")

    refund_mock.assert_called_once()
    assert refund_mock.call_args.kwargs["unenroll"] is True
    request.refresh_from_db()
    order.refresh_from_db()
    assert request.status == RefundRequestStatus.APPROVED
    assert order.state == OrderStatus.REFUNDED
    assert order.refund_status == "completed"


def test_auto_refund_request_repeat_refunds_once(
    fulfilled_transaction, auto_refund_gateway
):
    """A second request for an order already refunded never reaches the gateway."""
    order = fulfilled_transaction.order
    first, second = _refund_request(order), _refund_request(order)

    assert auto_refund_request(first.id)[0] is True
    assert auto_refund_request(second.id) == (False, "")
    assert auto_refund_request(first.id) == (False, "")

    auto_refund_gateway.assert_called_once()
    second.refresh_from_db()
    assert second.status == RefundRequestStatus.PENDING


def test_auto_refund_request_claims_request_before_gateway_call(
    mocker, fulfilled_transaction, auto_refund_gateway
):
    """The request is already approved, and committed, when the gateway is called."""
    request = _refund_request(fulfilled_transaction.order)
    statuses = []
    gateway_response = auto_refund_gateway.return_value

    def record_status(*_args, **_kwargs):
        statuses.append(RefundRequest.objects.get(pk=request.pk).status)
        return gateway_response

    auto_refund_gateway.side_effect = record_status

    assert auto_refund_request(request.id) == (True, "")

    assert statuses == [RefundRequestStatus.APPROVED]


def test_auto_refund_request_second_request_for_order_waits_for_first(
    fulfilled_transaction, auto_refund_gateway
):
    """A second pending request is skipped while the first one's refund is running."""
    order = fulfilled_transaction.order
    first, second = _refund_request(order), _refund_request(order)
    gateway_response = auto_refund_gateway.return_value
    nested_results = []

    def refund_second_during_first(*_args, **_kwargs):
        nested_results.append(auto_refund_request(second.id))
        return gateway_response

    auto_refund_gateway.side_effect = refund_second_during_first

    assert auto_refund_request(first.id) == (True, "")

    assert nested_results == [(False, "")]
    auto_refund_gateway.assert_called_once()
    second.refresh_from_db()
    assert second.status == RefundRequestStatus.PENDING


def test_auto_refund_request_gateway_failure_stays_pending(
    mocker, fulfilled_transaction, caplog
):
    """A gateway error leaves the request pending, returns the error and logs it."""
    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        side_effect=ApiException(status=500, reason="gateway down"),
    )
    downgrade_mock = mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    order = fulfilled_transaction.order
    request = _refund_request(order)

    refunded, error = auto_refund_request(request.id)

    assert refunded is False
    assert "gateway down" in error
    request.refresh_from_db()
    order.refresh_from_db()
    assert request.status == RefundRequestStatus.PENDING
    assert order.state == OrderStatus.FULFILLED
    assert not downgrade_mock.called
    assert "Automatic refund failed" in caplog.text


@pytest.mark.parametrize(
    "case",
    [
        "window_closed",
        "paypal",
        "stripe",
        "admin_fulfilled",
        "paid_amount_off",
        "funds_credit",
        "program",
    ],
)
def test_auto_refund_request_ineligible_orders_stay_manual(
    user, auto_refund_gateway, case
):
    """Orders failing any auto-approval condition are untouched."""
    if case == "program":
        line = make_purchase(user, ProgramFactory.create(), Decimal("100.00"))
    else:
        line = make_purchase(
            user,
            CourseRunFactory.create(start_date=now_in_utc() - timedelta(days=400)),
            Decimal("100.00"),
        )
    order = line.order
    TransactionFactory.create(
        order=order,
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data={
            "paypal": {"req_amount": 100, "paypal_token": "EC-1"},
            # Stripe payments have no CyberSource request fields
            "stripe": {"id": "pi_123"},
            "admin_fulfilled": {**ADMIN_FULFILLED_PAYMENT_DATA},
        }.get(case, {"req_amount": 100, "req_currency": "USD"}),
    )
    if case == "window_closed":
        Order.objects.filter(pk=order.pk).update(
            created_on=now_in_utc() - timedelta(days=REFUND_WINDOW_DAYS + 30)
        )
    elif case == "paid_amount_off":
        DiscountRedemptionFactory.create(
            redeemed_discount=PaidAmountOffDiscountFactory.create(),
            redeemed_order=order,
        )
    elif case == "funds_credit":
        DiscountRedemptionFactory.create(
            redeemed_discount=PaidAmountOffDiscountFactory.create(),
            source_line=line,
            redeemed_order=OrderFactory.create(state=OrderStatus.FULFILLED),
        )
    request = _refund_request(order)

    assert auto_refund_request(request.id) == (False, "")

    assert not auto_refund_gateway.called
    request.refresh_from_db()
    assert request.status == RefundRequestStatus.PENDING
    assert Order.objects.get(pk=order.pk).state == OrderStatus.FULFILLED


@pytest.mark.parametrize("auto_refunded", [True, False])
def test_process_refund_request_task_notifies_support(mocker, auto_refunded):
    """Support's email says whether the request was auto-refunded."""
    request = _refund_request(OrderFactory.create(state=OrderStatus.FULFILLED))
    mocker.patch(
        "ecommerce.api.auto_refund_request", return_value=(auto_refunded, "boom")
    )
    send_mock = mocker.patch("ecommerce.mail_api.send_refund_request_notification")

    process_refund_request(request.id)

    send_mock.assert_called_once_with(
        request, auto_refunded=auto_refunded, auto_refund_error="boom"
    )


def test_unenrollment_unenrolls_learner(mocker, user):
    """
    Test that unenroll_learner_from_order unenrolls the learner from an order
    """
    order = OrderFactory.create(purchaser=user)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user)
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    unenroll_mock = mocker.patch(
        "ecommerce.api.deactivate_run_enrollment",
        return_value=enrollment,
    )
    unenroll_learner_from_order(order_id=order.id)
    unenroll_mock.assert_called()


def test_downgrade_learner_from_order_downgrades_active_enrollment(mocker, user):
    """
    downgrade_learner_from_order should force an audit enrollment for runs the
    learner is still actively enrolled in.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    create_run_enrollments_mock = mocker.patch(
        "ecommerce.api.create_run_enrollments",
    )
    downgrade_learner_from_order(order_id=order.id)

    create_run_enrollments_mock.assert_called_once()
    _, kwargs = create_run_enrollments_mock.call_args
    assert kwargs["runs"] == [enrollment.run]
    assert kwargs["mode"] == EDX_ENROLLMENT_AUDIT_MODE
    assert kwargs["change_status"] == ENROLL_CHANGE_STATUS_REFUNDED


@pytest.mark.parametrize(
    "compliance_decision",
    [ExportComplianceDecision.DECLINED, ExportComplianceDecision.INVALID_REQUEST],
)
def test_downgrade_learner_from_order_skips_export_compliance(
    settings, mocker, user, compliance_decision
):
    """
    A refund (e.g. from the refunds Google Sheet) downgrades the learner to
    audit whatever is on file for export compliance, without running a check
    or recording a result, so their next self-service enrollment is screened.
    """
    settings.FEATURES[features.EXPORT_COMPLIANCE_CHECK_ENABLED] = True
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, active=True, enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
    )
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )
    ExportComplianceLogFactory.create(user=user, decision=compliance_decision)
    patched_verify = mocker.patch("courses.api.verify_user_with_exports")
    mocker.patch("courses.api.enroll_in_edx_course_runs")

    downgrade_learner_from_order(order_id=order.id)

    patched_verify.assert_not_called()
    enrollment.refresh_from_db()
    assert enrollment.active is True
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_AUDIT_MODE
    assert enrollment.change_status == ENROLL_CHANGE_STATUS_REFUNDED
    assert ExportComplianceLog.objects.filter(user=user).count() == 1


def test_downgrade_learner_from_order_unenrolls_when_no_audit_track(mocker, user):
    """
    If the run has no audit mode, the refunded learner should be unenrolled
    rather than downgraded to an audit enrollment.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    enrollment.run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE).delete()
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    create_run_enrollments_mock = mocker.patch("ecommerce.api.create_run_enrollments")
    deactivate_mock = mocker.patch(
        "ecommerce.api.deactivate_run_enrollment", return_value=enrollment
    )
    downgrade_learner_from_order(order_id=order.id)

    create_run_enrollments_mock.assert_not_called()
    deactivate_mock.assert_called_once_with(enrollment, ENROLL_CHANGE_STATUS_REFUNDED)


def test_downgrade_learner_from_order_unenroll_falls_back_when_edx_fails(mocker, user):
    """If edX rejects the unenrollment, the local enrollment is still deactivated."""
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    enrollment.run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE).delete()
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    deactivate_mock = mocker.patch(
        "ecommerce.api.deactivate_run_enrollment", side_effect=[None, enrollment]
    )
    downgrade_learner_from_order(order_id=order.id)

    assert deactivate_mock.call_args_list == [
        call(enrollment, ENROLL_CHANGE_STATUS_REFUNDED),
        call(enrollment, ENROLL_CHANGE_STATUS_REFUNDED, keep_failed_enrollments=True),
    ]


def test_downgrade_learner_from_order_mixed_audit_and_non_audit_runs(mocker, user):
    """Audit runs are downgraded while runs with no audit track are unenrolled."""
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    audit_enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    no_audit_enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    # Modes are shared between runs, so unlink rather than delete the audit mode.
    no_audit_enrollment.run.enrollment_modes.remove(
        *no_audit_enrollment.run.enrollment_modes.filter(
            mode_slug=EDX_ENROLLMENT_AUDIT_MODE
        )
    )
    for enrollment in (audit_enrollment, no_audit_enrollment):
        LineFactory.create(
            order=order, purchased_object=enrollment.run, product_version=version
        )

    create_run_enrollments_mock = mocker.patch("ecommerce.api.create_run_enrollments")
    deactivate_mock = mocker.patch(
        "ecommerce.api.deactivate_run_enrollment", return_value=no_audit_enrollment
    )
    downgrade_learner_from_order(order_id=order.id)

    deactivate_mock.assert_called_once_with(
        no_audit_enrollment, ENROLL_CHANGE_STATUS_REFUNDED
    )
    _, kwargs = create_run_enrollments_mock.call_args
    assert kwargs["runs"] == [audit_enrollment.run]


def test_downgrade_learner_from_order_keeps_run_covered_by_other_order(mocker, user):
    """A refund doesn't unenroll a run another fulfilled order still covers."""
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user, active=True)
    enrollment.run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE).delete()
    orders = [
        OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
        for _ in range(2)
    ]
    for order in orders:
        LineFactory.create(
            order=order, purchased_object=enrollment.run, product_version=version
        )

    deactivate_mock = mocker.patch("ecommerce.api.deactivate_run_enrollment")
    downgrade_learner_from_order(order_id=orders[0].id)

    deactivate_mock.assert_not_called()


@pytest.mark.parametrize("has_audit", [True, False])
def test_downgrade_learner_from_order_keeps_run_covered_by_program_purchase(
    mocker, user, has_audit
):
    """A refunded course order leaves a run alone while a program purchase covers it."""
    run = CourseRunFactory.create()
    if not has_audit:
        run.enrollment_modes.remove(
            *run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE)
        )
    CourseRunEnrollmentFactory.create(user=user, run=run, active=True)
    program = ProgramFactory.create()
    program.add_requirement(run.course)
    course_order = make_purchase(user, run, Decimal("500.00")).order
    make_purchase(user, program, Decimal("1000.00"))

    create_run_enrollments_mock = mocker.patch("ecommerce.api.create_run_enrollments")
    deactivate_mock = mocker.patch("ecommerce.api.deactivate_run_enrollment")
    downgrade_learner_from_order(order_id=course_order.id)

    create_run_enrollments_mock.assert_not_called()
    deactivate_mock.assert_not_called()


def test_downgrade_learner_from_order_skips_b2b_enrollment(mocker, user):
    """B2B-provisioned enrollments are left to their contract."""
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, active=True, b2b_contract=ContractPageFactory.create()
    )
    enrollment.run.enrollment_modes.filter(mode_slug=EDX_ENROLLMENT_AUDIT_MODE).delete()
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    deactivate_mock = mocker.patch("ecommerce.api.deactivate_run_enrollment")
    downgrade_learner_from_order(order_id=order.id)

    deactivate_mock.assert_not_called()


def test_downgrade_learner_from_order_skips_unenrolled_learner(mocker, user):
    """
    If the learner has unenrolled entirely (inactive enrollment) before the
    refund is processed, downgrade_learner_from_order should leave their
    enrollment alone rather than re-enrolling them as audit.

    Regression test for ticket #3696.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    enrollment = CourseRunEnrollmentFactory.create(user=user, active=False)
    LineFactory.create(
        order=order, purchased_object=enrollment.run, product_version=version
    )

    create_run_enrollments_mock = mocker.patch(
        "ecommerce.api.create_run_enrollments",
    )
    downgrade_learner_from_order(order_id=order.id)

    create_run_enrollments_mock.assert_not_called()


def test_downgrade_learner_from_order_downgrades_deferred_to_run(mocker, user):
    """
    After a deferral the PaidCourseRun points at the new run while the order
    line still points at the original, so the refund must downgrade both.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    original = CourseRunEnrollmentFactory.create(user=user, active=True)
    deferred = CourseRunEnrollmentFactory.create(
        user=user, active=True, run__course=original.run.course
    )
    LineFactory.create(
        order=order, purchased_object=original.run, product_version=version
    )
    PaidCourseRun.objects.create(user=user, course_run=deferred.run, order=order)

    create_run_enrollments_mock = mocker.patch("ecommerce.api.create_run_enrollments")
    downgrade_learner_from_order(order_id=order.id)

    _, kwargs = create_run_enrollments_mock.call_args
    assert set(kwargs["runs"]) == {original.run, deferred.run}


def test_downgrade_learner_from_order_skips_run_paid_by_other_order(mocker, user):
    """
    A deferred-to run that another fulfilled order also paid for must not be
    downgraded when this order is refunded.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    other_order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    original = CourseRunEnrollmentFactory.create(user=user, active=True)
    deferred = CourseRunEnrollmentFactory.create(
        user=user, active=True, run__course=original.run.course
    )
    LineFactory.create(
        order=order, purchased_object=original.run, product_version=version
    )
    PaidCourseRun.objects.create(user=user, course_run=deferred.run, order=order)
    PaidCourseRun.objects.create(user=user, course_run=deferred.run, order=other_order)

    create_run_enrollments_mock = mocker.patch("ecommerce.api.create_run_enrollments")
    downgrade_learner_from_order(order_id=order.id)

    _, kwargs = create_run_enrollments_mock.call_args
    assert set(kwargs["runs"]) == {original.run}


def test_unenrollment_unenrolls_deferred_to_run(mocker, user):
    """
    unenroll_learner_from_order should deactivate enrollments in both the run on
    the order line and the run the PaidCourseRun was deferred to.
    """
    order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
    with reversion.create_revision():
        product = ProductFactory.create()
    version = Version.objects.get_for_object(product).first()
    original = CourseRunEnrollmentFactory.create(user=user, active=True)
    deferred = CourseRunEnrollmentFactory.create(
        user=user, active=True, run__course=original.run.course
    )
    LineFactory.create(
        order=order, purchased_object=original.run, product_version=version
    )
    PaidCourseRun.objects.create(user=user, course_run=deferred.run, order=order)

    unenroll_mock = mocker.patch("ecommerce.api.deactivate_run_enrollment")
    unenroll_learner_from_order(order_id=order.id)

    assert {call.args[0] for call in unenroll_mock.call_args_list} == {
        original,
        deferred,
    }


def test_order_purchased_programs(user):
    """Order.purchased_programs should return only the Program lines on the order."""
    program = ProgramFactory.create()
    line = make_purchase(user, program, Decimal("500.00"))

    assert line.order.purchased_programs == [program]
    assert line.order.purchased_runs == []


def test_order_purchased_programs_empty_for_course_run_order(user):
    """Order.purchased_programs should be empty for a course-run-only order."""
    run = CourseRunFactory.create()
    line = make_purchase(user, run, Decimal("500.00"))

    assert line.order.purchased_programs == []


def test_downgrade_enrollments_from_order_dispatches_program_downgrade(mocker, user):
    """
    downgrade_enrollments_from_order should call
    downgrade_program_enrollment_and_verified_runs for each purchased
    program on the order.
    """
    program = ProgramFactory.create()
    line = make_purchase(user, program, Decimal("500.00"))

    downgrade_learner_mock = mocker.patch("ecommerce.api.downgrade_learner_from_order")
    downgrade_program_mock = mocker.patch(
        "ecommerce.api.downgrade_program_enrollment_and_verified_runs"
    )

    downgrade_enrollments_from_order(order_id=line.order.id)

    downgrade_learner_mock.assert_called_once_with(line.order.id)
    downgrade_program_mock.assert_called_once_with(user, program)


def test_downgrade_enrollments_from_order_skips_program_downgrade_for_course_run_order(
    mocker, user
):
    """
    A course-run-only order should not trigger any program downgrade -
    regression coverage that the dispatch change doesn't alter the existing
    course-run-only refund path.
    """
    run = CourseRunFactory.create()
    line = make_purchase(user, run, Decimal("500.00"))

    downgrade_learner_mock = mocker.patch("ecommerce.api.downgrade_learner_from_order")
    downgrade_program_mock = mocker.patch(
        "ecommerce.api.downgrade_program_enrollment_and_verified_runs"
    )

    downgrade_enrollments_from_order(order_id=line.order.id)

    downgrade_learner_mock.assert_called_once_with(line.order.id)
    downgrade_program_mock.assert_not_called()


@pytest.mark.skip_nplusone_check
def test_process_cybersource_payment_response(settings, rf, mocker, user, products):
    """Test that ensures the response from Cybersource for an ACCEPTed payment updates the orders state"""

    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.validate_processor_response",
        return_value=True,
    )
    create_basket(user, products)

    checkout_payload = create_pending_order(user)

    payload = checkout_payload["payload"]
    payload = {
        **{f"req_{key}": value for key, value in payload.items()},
        "decision": "ACCEPT",
        "message": "payment processor message",
        "transaction_id": "12345",
    }

    order = Order.objects.get(state=OrderStatus.PENDING, purchaser=user)

    assert order.reference_number == payload["req_reference_number"]

    request = rf.post(reverse("checkout_result_api"), payload)

    # This is checked on the BackofficeCallbackView and CheckoutCallbackView POST endpoints
    # since we expect to receive a response to both from Cybersource.  If the current state is
    # PENDING, then we should process the response.
    assert order.state == OrderStatus.PENDING
    result = process_cybersource_payment_response(request, order)
    assert result == OrderStatus.FULFILLED


@pytest.mark.skip_nplusone_check
@pytest.mark.parametrize("include_discount", [True, False])
def test_process_cybersource_payment_decline_response(
    rf, mocker, user, products, include_discount
):
    """Test that ensures the response from Cybersource for an DECLINEd payment updates the orders state"""

    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.validate_processor_response",
        return_value=True,
    )
    create_basket(user, products)

    checkout_payload = create_pending_order(user)

    payload = checkout_payload["payload"]
    payload = {
        **{f"req_{key}": value for key, value in payload.items()},
        "decision": "DECLINE",
        "message": "payment processor message",
        "transaction_id": "12345",
    }

    order = Order.objects.get(state=OrderStatus.PENDING, purchaser=user)

    assert order.reference_number == payload["req_reference_number"]

    if include_discount:
        discount = UnlimitedUseDiscountFactory.create()
        redemption = DiscountRedemption(  # noqa: F841
            redeemed_by=user,
            redeemed_discount=discount,
            redeemed_order=order,
            redemption_date=datetime.now(ZoneInfo(settings.TIME_ZONE)),
        ).save()
        order.refresh_from_db()

    request = rf.post(reverse("checkout_result_api"), payload)

    # This is checked on the BackofficeCallbackView and CheckoutCallbackView POST endpoints
    # since we expect to receive a response to both from Cybersource.  If the current state is
    # PENDING, then we should process the response.
    assert order.state == OrderStatus.PENDING

    if include_discount:
        assert order.discounts.count() > 0

    result = process_cybersource_payment_response(request, order)
    assert result == OrderStatus.DECLINED
    order.refresh_from_db()
    assert order.discounts.count() == 0


@pytest.mark.parametrize("test_type", [None, "fail", "empty"])
def test_check_and_process_pending_orders_for_resolution(mocker, test_type):
    """
    Tests the pending order check. test_type can be:
    - None - there's an order and it was found
    - fail - there's an order but the payment failed (failed status in CyberSource)
    - empty - order isn't pending
    """
    order = OrderFactory.create(state=OrderStatus.PENDING)

    # mocking out the create_enrollment and create_paid_courserun calls
    # we don't really care that it hits edX for this
    mocker.patch("ecommerce.models.OrderFlow.create_enrollments", return_value=True)

    test_payload = {
        "utf8": "",
        "message": "Request was processed successfully.",
        "decision": "100",
        "auth_code": "888888",
        "auth_time": "2023-02-09T20:06:51Z",
        "signature": "",
        "req_amount": "999",
        "req_locale": "en-us",
        "auth_amount": "999",
        "reason_code": "100",
        "req_currency": "USD",
        "auth_avs_code": "X",
        "auth_response": "100",
        "req_card_type": "",
        "request_token": "",
        "card_type_name": "",
        "req_access_key": "",
        "req_item_0_sku": "60-2",
        "req_profile_id": "2BA30484-75E7-4C99-A7D4-8BD7ADE4552D",
        "transaction_id": "6759732112426719104003",
        "req_card_number": "",
        "req_consumer_id": "8c6976e5b5410415bde908bd4dee15dfb167a9c873fc4bb8a81f6f2ab448a918",
        "req_item_0_code": "60",
        "req_item_0_name": "course-v1:edX+E2E-101+course",
        "signed_date_time": "2023-02-09T20:06:51Z",
        "auth_avs_code_raw": "I1",
        "auth_trans_ref_no": "123456789619999",
        "bill_trans_ref_no": "123456789619999",
        "req_bill_to_email": "testlearner@odl.local",
        "req_payment_method": "card",
        "signed_field_names": "",
        "req_bill_to_surname": "LEARNER",
        "req_item_0_quantity": 1,
        "req_line_item_count": 1,
        "req_bill_to_forename": "TEST",
        "req_card_expiry_date": "02-2025",
        "req_reference_number": f"{order.reference_number}",
        "req_transaction_type": "sale",
        "req_transaction_uuid": "",
        "req_item_0_tax_amount": "0",
        "req_item_0_unit_price": "999",
        "req_customer_ip_address": "172.19.0.8",
        "req_bill_to_address_city": "Tallahasseeeeeeee",
        "req_bill_to_address_line1": "555 123 Place",
        "req_bill_to_address_state": "FL",
        "req_merchant_defined_data1": "1",
        "req_bill_to_address_country": "US",
        "req_bill_to_address_postal_code": "81992",
        "req_override_custom_cancel_page": "https://rc.mitxonline.mit.edu/checkout/result/",
        "req_override_custom_receipt_page": "https://rc.mitxonline.mit.edu/checkout/result/",
        "req_card_type_selection_indicator": "001",
    }

    retval = {}

    if test_type == "fail":
        test_payload["reason_code"] = "999"

    if test_type == "empty":
        order.state = OrderStatus.CANCELED
        order.save()
        order.refresh_from_db()

    if test_type is None or test_type == "fail":
        retval = {f"{order.reference_number}": test_payload}

    mocked_gateway_func = mocker.patch(
        "mitol.payment_gateway.api.CyberSourcePaymentGateway.find_and_get_transactions",
        return_value=retval,
    )

    (fulfilled, cancelled, errored) = check_and_process_pending_orders_for_resolution(
        []
    )

    if test_type == "empty":
        assert not mocked_gateway_func.called
        assert (fulfilled, cancelled, errored) == (0, 0, 0)
    elif test_type == "fail":
        order.refresh_from_db()
        assert order.state == OrderStatus.CANCELED
        assert (fulfilled, cancelled, errored) == (0, 1, 0)
    else:
        order.refresh_from_db()
        assert order.state == OrderStatus.FULFILLED
        assert (fulfilled, cancelled, errored) == (1, 0, 0)


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("success", None),
        ("other_order", "is for order"),
        ("unsuccessful", "wasn't successful"),
    ],
)
def test_fulfill_order_from_cybersource_transaction(mocker, scenario, error):
    """
    The order is fulfilled from the transaction fetched by ID, but only if the
    transaction is for this order and succeeded.
    """
    order = OrderFactory.create(state=OrderStatus.PENDING)
    mocker.patch("ecommerce.models.OrderFlow.create_enrollments", return_value=True)
    payload = {
        "reason_code": "481" if scenario == "unsuccessful" else "100",
        "req_reference_number": "mitxonline-other-1"
        if scenario == "other_order"
        else order.reference_number,
        "transaction_id": "7895121780166965604127",
        "req_amount": "10",
    }
    mocked_details = mocker.patch(
        "mitol.payment_gateway.api.CyberSourcePaymentGateway.get_transaction_details",
        return_value=(None, payload),
    )

    if error:
        with pytest.raises(ValueError, match=error):
            fulfill_order_from_cybersource_transaction(
                order.reference_number, "7895121780166965604127"
            )
    else:
        fulfill_order_from_cybersource_transaction(
            order.reference_number, "7895121780166965604127"
        )

    mocked_details.assert_called_once_with("7895121780166965604127")
    order.refresh_from_db()
    if error:
        assert order.state == OrderStatus.PENDING
        assert not order.transactions.exists()
    else:
        assert order.state == OrderStatus.FULFILLED
        assert order.transactions.get().transaction_id == "7895121780166965604127"


@pytest.mark.parametrize(
    ("state", "gateway_type"),
    [
        (OrderStatus.FULFILLED, MITOL_PAYMENT_GATEWAY_CYBERSOURCE),
        (OrderStatus.CANCELED, MITOL_PAYMENT_GATEWAY_CYBERSOURCE),
        (OrderStatus.PENDING, MITOL_PAYMENT_GATEWAY_STRIPE),
    ],
)
def test_fulfill_order_from_cybersource_transaction_wrong_order(
    mocker, state, gateway_type
):
    """Only Pending CyberSource orders can be fulfilled this way."""
    order = OrderFactory.create(state=state, gateway_type=gateway_type)
    mocked_details = mocker.patch(
        "mitol.payment_gateway.api.CyberSourcePaymentGateway.get_transaction_details"
    )

    with pytest.raises(Order.DoesNotExist):
        fulfill_order_from_cybersource_transaction(order.reference_number, "123")

    mocked_details.assert_not_called()


def test_check_and_process_pending_orders_options(mocker):
    """
    Test that the flags for no-check and no-fulfill do what we expect.

    If we set check=False, we shouldn't check the status of the request with
    the payment processor. If skip_fulfillment=True, we shouldn't try to fulfill
    the order. These don't depend on each other so they're being tested together.
    """

    order = OrderFactory.create(state=OrderStatus.PENDING)
    mocked_gateway_func = mocker.patch(
        "mitol.payment_gateway.api.CyberSourcePaymentGateway.find_and_get_transactions"
    )
    mocked_create_enrollments = mocker.patch(
        "ecommerce.models.OrderFlow.create_enrollments", return_value=True
    )

    (fulfilled, cancelled, errored) = check_and_process_pending_orders_for_resolution(
        [],
        check_status=False,
        skip_fulfillment=True,
    )

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    assert (fulfilled, cancelled, errored) == (1, 0, 0)
    mocked_gateway_func.assert_not_called()
    mocked_create_enrollments.assert_not_called()


def _pending_credit_order(user, source_line):
    """
    A pending program order carrying a paid-amount-off redemption funded by
    source_line: the shape checkout leaves behind before payment. The line's
    price is irrelevant to these tests; only the redemption's FK matters.
    """
    line = make_purchase(
        user, ProgramFactory.create(), Decimal("500.00"), state=OrderStatus.PENDING
    )
    DiscountRedemption.objects.create(
        redemption_date=now_in_utc(),
        redeemed_by=user,
        redeemed_discount=PaidAmountOffDiscountFactory.create(),
        redeemed_order=line.order,
        source_line=source_line,
    )
    return line.order


def test_fulfillment_logs_a_double_spent_source_and_proceeds(
    paid_amount_off_source, mocker, caplog
):
    """Two pending orders share one source; the second still fulfills, loudly."""
    mocker.patch("ecommerce.api.sync_hubspot_deal")
    # Enrollment side effects are another test's concern.
    mocker.patch("ecommerce.models.OrderFlow.create_enrollments")
    source_line = paid_amount_off_source.source_line
    first = _pending_credit_order(paid_amount_off_source.user, source_line)
    second = _pending_credit_order(paid_amount_off_source.user, source_line)

    with caplog.at_level(logging.ERROR, logger="ecommerce.discount_sources"):
        # Factory setup logs at INFO before at_level narrows the capture
        # handler, so the records already collected are not fulfillment's.
        caplog.clear()
        fulfill_completed_order(first, ZERO_PAYMENT_DATA)
        assert [
            r for r in caplog.records if r.name == "ecommerce.discount_sources"
        ] == []

        fulfill_completed_order(second, ZERO_PAYMENT_DATA)

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.state == OrderStatus.FULFILLED
    assert second.state == OrderStatus.FULFILLED
    assert first.reference_number in caplog.text
    assert second.reference_number in caplog.text
    assert str(source_line.id) in caplog.text


def test_fulfillment_logs_a_source_refunded_after_pricing(
    paid_amount_off_source, mocker, caplog
):
    """The credit is already baked into the price, so log the released source
    and let the payment settle.
    """
    mocker.patch("ecommerce.api.sync_hubspot_deal")
    mocker.patch("ecommerce.models.OrderFlow.create_enrollments")
    source_line = paid_amount_off_source.source_line
    order = _pending_credit_order(paid_amount_off_source.user, source_line)
    Order.objects.filter(pk=source_line.order_id).update(state=OrderStatus.REFUNDED)

    with caplog.at_level(logging.ERROR, logger="ecommerce.discount_sources"):
        caplog.clear()
        fulfill_completed_order(order, ZERO_PAYMENT_DATA)

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    assert order.reference_number in caplog.text
    assert source_line.order.reference_number in caplog.text
    assert str(source_line.id) in caplog.text


@pytest.mark.parametrize("peruser", [True, False])
def test_duplicate_redemption_check(peruser):
    """
    Tests the check for multiple discount redemptions. Set peruser to test a
    one-time-per-user discount.
    """

    def make_stuff(user, discount):
        """Helper function to DRY out the rest of the test"""
        order = OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED)
        redemption = DiscountRedemptionFactory.create(
            redeemed_by=user, redeemed_discount=discount, redeemed_order=order
        )

        return (order, redemption)

    discount = (
        OneTimePerUserDiscountFactory.create()
        if peruser
        else OneTimeDiscountFactory.create()
    )

    user = UserFactory.create()
    first_redemption = make_stuff(user, discount)  # noqa: F841

    if not peruser:
        user = UserFactory.create()

    second_redemption = make_stuff(user, discount)  # noqa: F841

    seen_ids = check_for_duplicate_discount_redemptions()

    assert discount.id in seen_ids


def test_duplicate_redemption_check_logs_ids_not_codes(caplog):
    """The log names the discount, user and orders by ID, not the code or username"""
    discount = OneTimePerUserDiscountFactory.create()
    user = UserFactory.create()
    orders = OrderFactory.create_batch(2, purchaser=user, state=OrderStatus.FULFILLED)
    for order in orders:
        DiscountRedemptionFactory.create(
            redeemed_by=user, redeemed_discount=discount, redeemed_order=order
        )

    with caplog.at_level(logging.ERROR, logger="ecommerce.api"):
        caplog.clear()
        assert check_for_duplicate_discount_redemptions() == [discount.id]

    assert f"Discount {discount.id} " in caplog.text
    assert f"user {user.id} " in caplog.text
    for order in orders:
        assert order.reference_number in caplog.text
    assert discount.discount_code not in caplog.text
    assert user.username not in caplog.text


def test_duplicate_redemption_check_ignores_unfulfilled_per_user_redemptions(caplog):
    """
    A one-time-per-user code redeemed on one fulfilled and one unfulfilled order
    by the same learner isn't a double redemption, even when another learner's
    fulfilled redemption brings the code's total above one.
    """
    discount = OneTimePerUserDiscountFactory.create()
    user = UserFactory.create()
    for state in (OrderStatus.FULFILLED, OrderStatus.PENDING):
        DiscountRedemptionFactory.create(
            redeemed_by=user,
            redeemed_discount=discount,
            redeemed_order=OrderFactory.create(purchaser=user, state=state),
        )
    other_user = UserFactory.create()
    DiscountRedemptionFactory.create(
        redeemed_by=other_user,
        redeemed_discount=discount,
        redeemed_order=OrderFactory.create(
            purchaser=other_user, state=OrderStatus.FULFILLED
        ),
    )

    with caplog.at_level(logging.ERROR, logger="ecommerce.api"):
        caplog.clear()
        assert check_for_duplicate_discount_redemptions() == []

    assert caplog.text == ""


def test_duplicate_redemption_check_query_count(django_assert_num_queries):
    """The check runs a fixed number of queries however many redemptions exist"""
    for discount in [
        *OneTimeDiscountFactory.create_batch(3),
        *OneTimePerUserDiscountFactory.create_batch(3),
    ]:
        for _ in range(2):
            user = UserFactory.create()
            DiscountRedemptionFactory.create(
                redeemed_by=user,
                redeemed_discount=discount,
                redeemed_order=OrderFactory.create(
                    purchaser=user, state=OrderStatus.FULFILLED
                ),
            )

    with django_assert_num_queries(2):
        check_for_duplicate_discount_redemptions()


def test_duplicate_redemption_monitor_flags_shared_source_lines(
    paid_amount_off_source, caplog
):
    """The safety net reports a source funding two fulfilled redemptions and
    names the orders to review.
    """
    source_line = paid_amount_off_source.source_line
    orders = OrderFactory.create_batch(2, state=OrderStatus.FULFILLED)
    for order in orders:
        DiscountRedemptionFactory.create(
            redeemed_by=paid_amount_off_source.user,
            redeemed_discount=PaidAmountOffDiscountFactory.create(),
            redeemed_order=order,
            source_line=source_line,
        )

    with caplog.at_level(logging.ERROR, logger="ecommerce.api"):
        caplog.clear()
        double_spent_ids = check_for_double_spent_sources()

    assert double_spent_ids == [source_line.id]
    assert str(source_line.id) in caplog.text
    for order in orders:
        assert order.reference_number in caplog.text


def test_create_verified_program_discount():
    """Test that creating a special discount for programs works"""

    program = ProgramFactory.create()
    content_type = ContentType.objects.get_for_model(program)

    with reversion.create_revision():
        Product.objects.create(
            price=100, content_type=content_type, object_id=program.id
        )

    discount = create_verified_program_discount(program)

    assert discount
    assert discount.redemption_type == REDEMPTION_TYPE_INTERNAL
    assert discount.products.filter(
        product__content_type=content_type, product__object_id=program.id
    ).exists()
    assert create_verified_program_discount(program) == discount


def test_create_verified_program_course_run_enrollment(
    mocker,
    mock_create_run_enrollments,
    mock_hubspot_order,
    bootstrapped_verified_program,
    user,
):
    """Test that creating a verified course run enrollment for a program works
    and does not send a receipt email.
    """

    mock_cre_side_effect = mock_create_run_enrollments.side_effect
    mock_send_receipt = mocker.patch(
        "ecommerce.tasks.send_ecommerce_order_receipt.delay"
    )

    (program, _, _, courserun, _) = bootstrapped_verified_program

    ProgramEnrollmentFactory.create(
        program=program, user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )

    request = RequestFactory().get("/")
    request.user = user

    mock_create_run_enrollments.side_effect = (
        lambda user, runs, *, mode=EDX_ENROLLMENT_VERIFIED_MODE, **kwargs: (  # noqa: ARG005
            [
                CourseRunEnrollmentFactory.create(
                    run=runs[0], user=user, enrollment_mode=mode
                )
            ],
            False,
        )
    )

    cr_enrollment = create_verified_program_course_run_enrollment(
        request, courserun, program
    )

    assert cr_enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    mock_send_receipt.assert_not_called()

    mock_create_run_enrollments.side_effect = mock_cre_side_effect


def test_create_verified_program_course_run_order(
    mocker,
    mock_create_run_enrollments,
    mock_hubspot_order,
    bootstrapped_verified_program,
    user,
):
    """
    A program-verified learner gets a run enrollment backed by a fulfilled,
    zero-value order redeeming the program's discount. The user's basket is
    left alone and no receipt is sent.
    """

    mock_send_receipt = mocker.patch(
        "ecommerce.tasks.send_ecommerce_order_receipt.delay"
    )
    (program, prog_product, _, courserun, cr_product) = bootstrapped_verified_program
    ProgramEnrollmentFactory.create(
        program=program, user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    basket = Basket.objects.create(user=user)
    BasketItem.objects.create(basket=basket, product=prog_product, quantity=1)
    mock_create_run_enrollments.side_effect = (
        lambda user, runs, *, mode=EDX_ENROLLMENT_VERIFIED_MODE, **kwargs: (  # noqa: ARG005
            [
                CourseRunEnrollmentFactory.create(
                    run=runs[0], user=user, enrollment_mode=mode
                )
            ],
            True,
        )
    )

    enrollment = create_verified_program_course_run_order(user, courserun, program)

    assert enrollment.run == courserun
    assert enrollment.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    order = Order.objects.get(purchaser=user, lines__purchased_object_id=courserun.id)
    assert order.state == OrderStatus.FULFILLED
    assert order.total_price_paid == 0
    assert order.lines.get().product_version.object_id == str(cr_product.id)
    assert order.discounts.get().redeemed_discount == create_verified_program_discount(
        program
    )
    assert PaidCourseRun.objects.filter(
        user=user, course_run=courserun, order=order
    ).exists()
    assert list(basket.basket_items.values_list("product", flat=True)) == [
        prog_product.id
    ]
    mock_send_receipt.assert_not_called()


def test_create_verified_program_course_run_order_order_only(
    mocker,
    mock_create_run_enrollments,
    mock_hubspot_order,
    bootstrapped_verified_program,
    user,
):
    """
    With order_only, the learner's existing enrollment is not touched: the order
    is fulfilled and the PaidCourseRun recorded without enrolling in edX or
    sending any email.
    """

    mock_send_receipt = mocker.patch(
        "ecommerce.tasks.send_ecommerce_order_receipt.delay"
    )
    (program, _, _, courserun, _) = bootstrapped_verified_program
    ProgramEnrollmentFactory.create(
        program=program, user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    existing = CourseRunEnrollmentFactory.create(
        run=courserun,
        user=user,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
        edx_enrolled=True,
    )

    enrollment = create_verified_program_course_run_order(
        user, courserun, program, order_only=True
    )

    assert enrollment == existing
    existing.refresh_from_db()
    assert existing.edx_enrolled is True
    mock_create_run_enrollments.assert_not_called()
    order = Order.objects.get(purchaser=user, lines__purchased_object_id=courserun.id)
    assert order.state == OrderStatus.FULFILLED
    assert order.total_price_paid == 0
    assert order.discounts.get().redeemed_discount == create_verified_program_discount(
        program
    )
    assert PaidCourseRun.objects.filter(
        user=user, course_run=courserun, order=order
    ).exists()
    mock_send_receipt.assert_not_called()


def test_create_vpcro_no_product(bootstrapped_verified_program, user):
    """
    A run with no active product is refused before an order or the program's
    discount is created.
    """

    (program, _, _, courserun, cr_product) = bootstrapped_verified_program
    ProgramEnrollmentFactory.create(
        program=program, user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    cr_product.is_active = False
    cr_product.save()

    with pytest.raises(VerifiedProgramNoProductError):
        create_verified_program_course_run_order(user, courserun, program)

    assert not Order.objects.filter(purchaser=user).exists()
    assert not DiscountProduct.objects.filter(
        discount__redemption_type=REDEMPTION_TYPE_INTERNAL
    ).exists()


def test_create_vpcro_no_program(bootstrapped_verified_program, user):
    """
    Test that creating a verified course run enrollment for a program fails if
    there's no program enrollment.
    """

    (program, _, _, courserun, _) = bootstrapped_verified_program

    request = RequestFactory().get("/")
    request.user = user

    with pytest.raises(VerifiedProgramNoEnrollmentError) as exc:
        create_verified_program_course_run_enrollment(request, courserun, program)

    assert "No upgraded enrollment" in str(exc.value)


def test_create_vpcro_run_not_in_program(bootstrapped_verified_program, user):
    """
    The program's discount prices anything it is attached to, so a run whose
    course is outside the program's requirements is refused before a basket
    exists.
    """
    (program, _, _, _, _) = bootstrapped_verified_program
    ProgramEnrollmentFactory.create(
        program=program, user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )
    other_run = CourseRunFactory.create()

    request = RequestFactory().get("/")
    request.user = user

    with pytest.raises(VerifiedProgramCourseNotInProgramError):
        create_verified_program_course_run_enrollment(request, other_run, program)

    assert not BasketDiscount.objects.filter(redeemed_by=user).exists()


def test_create_vpcro_bad_basket(
    mocker,
    mock_hubspot_order,
    mock_create_run_enrollments,
    bootstrapped_verified_program,
):
    """
    Test that creating a verified course run enrollment for a program works if
    the basket has other stuff in. (It should clear the basket.)
    """

    with reversion.create_revision():
        some_other_product = ProductFactory.create()

    (program, _, _, courserun, _) = bootstrapped_verified_program

    prog_enrollment = ProgramEnrollmentFactory.create(
        program=program, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE
    )

    request = RequestFactory().get("/")
    request.user = prog_enrollment.user

    user_basket = Basket.objects.create(user=prog_enrollment.user)
    BasketItem.objects.create(
        basket=user_basket, product=some_other_product, quantity=1
    )

    def mock_cre_side_effect(
        *_, use_user=prog_enrollment.user, use_run=courserun, **kwargs
    ):
        """Side effect for mock_create_run_enrollments"""

        return [
            [
                CourseRunEnrollmentFactory.create(
                    user=use_user,
                    run=use_run,
                    enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
                )
            ],
            True,
        ]

    mock_create_run_enrollments.side_effect = mock_cre_side_effect

    create_verified_program_course_run_enrollment(request, courserun, program)

    mock_create_run_enrollments.side_effect = None

    assert Order.objects.filter(
        purchaser=prog_enrollment.user,
        lines__purchased_object_id=courserun.id,
        state=OrderStatus.FULFILLED,
    ).exists()


@pytest.mark.parametrize(
    ("new_amount", "is_valid", "expected"),
    [
        (60, True, DiscountApplication.APPLIED),
        # A tie replaces the applied discount.
        (50, True, DiscountApplication.APPLIED),
        (10, True, DiscountApplication.NOT_BETTER),
        (60, False, DiscountApplication.NOT_VALID),
    ],
)
def test_apply_discount_to_basket(user, new_amount, is_valid, expected):
    """
    Test that applying a discount to a basket works as expected.

    A new discount should only apply if it's valid (not expired, not finaid unless
    the flag is set, applies to the user/product in the basket) and it prices the
    item at or below what the discount that's applied already charges. The return
    value says which of those happened.
    """

    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    basket, _ = Basket.objects.get_or_create(user=user)

    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    existing_discount = UnlimitedUseDiscountFactory.create(
        amount=50, discount_type="percent-off"
    )
    BasketDiscount.objects.create(
        redeemed_by=user,
        redemption_date=now_in_utc(),
        redeemed_discount=existing_discount,
        redeemed_basket=basket,
    )

    new_discount = UnlimitedUseDiscountFactory.create(
        amount=new_amount, discount_type="percent-off"
    )

    if not is_valid:
        new_discount.activation_date = now_in_utc() + timedelta(days=30)
        new_discount.save()

    assert apply_discount_to_basket(basket, new_discount) == expected

    applied = (
        new_discount if expected == DiscountApplication.APPLIED else existing_discount
    )
    assert basket.discounts.get().redeemed_discount == applied


def test_apply_discount_to_basket_compares_line_totals(user):
    """A weaker discount doesn't win on a multi-unit line."""
    basket, _ = Basket.objects.get_or_create(user=user)
    BasketItem.objects.create(
        basket=basket, product=ProductFactory.create(), quantity=2
    )
    existing_discount = UnlimitedUseDiscountFactory.create(
        amount=50, discount_type="percent-off"
    )
    BasketDiscount.objects.create(
        redeemed_by=user,
        redemption_date=now_in_utc(),
        redeemed_discount=existing_discount,
        redeemed_basket=basket,
    )
    weaker = UnlimitedUseDiscountFactory.create(amount=10, discount_type="percent-off")

    assert apply_discount_to_basket(basket, weaker) == DiscountApplication.NOT_BETTER
    assert basket.discounts.get().redeemed_discount == existing_discount


def _assert_basket_locked_before_discount_writes(queries):
    """
    Assert the basket row was locked before any BasketDiscount query.

    Fulfillment locks the basket and then deletes its discounts, so a discount
    writer that locks a discount row first and the basket second (via the tax
    signal) could deadlock with it.
    """
    sqls = [query["sql"] for query in queries]
    lock_index = next(
        (
            index
            for index, sql in enumerate(sqls)
            if 'FROM "ecommerce_basket"' in sql and "FOR UPDATE" in sql
        ),
        None,
    )
    discount_index = next(
        index for index, sql in enumerate(sqls) if '"ecommerce_basketdiscount"' in sql
    )

    assert lock_index is not None
    assert lock_index < discount_index


@pytest.mark.parametrize("has_existing_discount", [True, False])
def test_apply_discount_to_basket_locks_the_basket_first(user, has_existing_discount):
    """The basket is locked before its discount row is read or written."""
    basket, _ = Basket.objects.get_or_create(user=user)
    BasketItem.objects.create(
        basket=basket,
        product=ProductFactory.create(purchasable_object=CourseRunFactory.create()),
        quantity=1,
    )
    if has_existing_discount:
        BasketDiscount.objects.create(
            redeemed_by=user,
            redemption_date=now_in_utc(),
            redeemed_discount=UnlimitedUseDiscountFactory.create(
                amount=10, discount_type="percent-off"
            ),
            redeemed_basket=basket,
        )
    discount = UnlimitedUseDiscountFactory.create(
        amount=50, discount_type="percent-off"
    )

    with CaptureQueriesContext(connection) as context:
        apply_discount_to_basket(basket, discount)

    assert basket.discounts.get().redeemed_discount == discount
    _assert_basket_locked_before_discount_writes(context.captured_queries)


def test_apply_user_discounts_locks_the_basket_first(user):
    """The basket is locked before its discounts are cleared and replaced."""
    basket, _ = Basket.objects.get_or_create(user=user)
    BasketItem.objects.create(
        basket=basket,
        product=ProductFactory.create(purchasable_object=CourseRunFactory.create()),
        quantity=1,
    )

    with CaptureQueriesContext(connection) as context:
        apply_user_discounts(basket)

    _assert_basket_locked_before_discount_writes(context.captured_queries)


def test_apply_discount_to_basket_prefers_a_full_credit_discount(user):
    """A discount that prices the item at $0.00 must win the best-price comparison."""
    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    basket, _ = Basket.objects.get_or_create(user=user)
    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    existing_discount = UnlimitedUseDiscountFactory.create(
        amount=50, discount_type="percent-off"
    )
    BasketDiscount.objects.create(
        redeemed_by=user,
        redemption_date=now_in_utc(),
        redeemed_discount=existing_discount,
        redeemed_basket=basket,
    )
    full_credit = UnlimitedUseDiscountFactory.create(
        amount=100, discount_type="percent-off"
    )

    apply_discount_to_basket(basket, full_credit)

    assert basket.discounts.get().redeemed_discount == full_credit


@pytest.mark.parametrize(
    ("candidate_amount", "candidate_wins"),
    [
        (50, True),
        (300, False),
        (200, True),
    ],
)
def test_apply_discount_to_basket_replaces_a_user_discount_only_when_cheaper(
    user, candidate_amount, candidate_wins
):
    """A user-tied discount competes on price like any other: the cheaper of the
    applied user-tied discount and the candidate ends up applied, and a candidate
    pricing the item at exactly the applied price replaces it.
    """

    run = CourseRunFactory.create()
    # A fixed-price discount never raises the price, so the product has to cost
    # more than either amount for the two to price the item differently.
    product = ProductFactory.create(purchasable_object=run, price=500)
    basket, _ = Basket.objects.get_or_create(user=user)

    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    user_discount = UnlimitedUseDiscountFactory.create(
        amount=200, discount_type=DISCOUNT_TYPE_FIXED_PRICE
    )
    apply_discount = UnlimitedUseDiscountFactory.create(
        amount=candidate_amount, discount_type=DISCOUNT_TYPE_FIXED_PRICE
    )

    UserDiscount.objects.create(user=user, discount=user_discount)

    # Shortcut all the verifications for the user discount and just apply it
    # since we expect it to be there.
    BasketDiscount.objects.create(
        redeemed_by=user,
        redemption_date=now_in_utc(),
        redeemed_discount=user_discount,
        redeemed_basket=basket,
    )

    apply_discount_to_basket(basket, apply_discount)

    assert basket.discounts.count() == 1
    assert basket.discounts.get().redeemed_discount == (
        apply_discount if candidate_wins else user_discount
    )


def test_apply_discount_to_basket_is_order_independent(user):
    """The basket lands on the cheapest of a financial assistance, a user-tied
    and an automatic discount whatever order they are applied in.
    """

    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run, price=100)
    basket, _ = Basket.objects.get_or_create(user=user)
    finaid_tier = FlexiblePriceTierFactory(courseware_object=run.course)
    FlexiblePriceFactory(
        user=user,
        courseware_object=run.course,
        tier=finaid_tier,
        status=FlexiblePriceStatus.APPROVED,
    )
    finaid_tier.discount.discount_type = DISCOUNT_TYPE_FIXED_PRICE
    finaid_tier.discount.amount = 80
    finaid_tier.discount.payment_type = PAYMENT_TYPE_FINANCIAL_ASSISTANCE
    finaid_tier.discount.save()

    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    user_discount = UnlimitedUseDiscountFactory.create(
        amount=90, discount_type=DISCOUNT_TYPE_FIXED_PRICE
    )
    UserDiscount.objects.create(user=user, discount=user_discount)

    automatic_discount = UnlimitedUseDiscountFactory.create(
        amount=40, discount_type=DISCOUNT_TYPE_FIXED_PRICE, automatic=True
    )

    for order in itertools.permutations(
        [finaid_tier.discount, user_discount, automatic_discount]
    ):
        BasketDiscount.objects.filter(redeemed_basket=basket).delete()

        for discount in order:
            apply_discount_to_basket(basket, discount, allow_finaid=True)

        assert basket.discounts.get().redeemed_discount == automatic_discount
        # discounted_price is a cached_property reading the basket's discounts,
        # so it has to be read off an item fetched after this permutation ran.
        assert BasketItem.objects.get(basket=basket).discounted_price == Decimal(
            "40.00"
        )


def test_apply_discount_to_basket_refuses_finaid_without_the_flag(user):
    """A financial assistance discount stays unapplied unless allow_finaid is set."""

    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    basket, _ = Basket.objects.get_or_create(user=user)
    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    finaid_discount = UnlimitedUseDiscountFactory.create(
        payment_type=PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
    )

    apply_discount_to_basket(basket, finaid_discount)

    assert basket.discounts.count() == 0


def test_get_auto_apply_discounts(user):
    """
    Test that the auto-apply discount function works as expected.

    Depending on what the user's basket has in it, we should get back any of:
    - Financial assistance tier discount (if the user has finaid)
    - Discounts marked as "automatic"
    - Nothing, if none of these apply
    """

    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    basket, _ = Basket.objects.get_or_create(user=user)

    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 0

    # test with regular discounts
    # we'll assign one to the product, but that doesn't make it automatically
    # applicable (unless automatic=True). we'll add a user to the user one later.

    plain_discount = UnlimitedUseDiscountFactory.create(automatic=False)
    plain_attached_product_discount = UnlimitedUseDiscountFactory.create(
        automatic=False
    )
    plain_attached_user_discount = UnlimitedUseDiscountFactory.create(automatic=False)
    DiscountProduct.objects.create(
        discount=plain_attached_product_discount, product=product
    )

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 0

    # set the product discount to auto-apply, we should just see that now
    plain_attached_product_discount.automatic = True
    plain_attached_product_discount.save()

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 1
    assert plain_discount.id not in discounts.all().values_list("id", flat=True)
    assert plain_attached_product_discount.id in discounts.all().values_list(
        "id", flat=True
    )

    # a UserDiscount is an allow list, not an assignment: it doesn't make the
    # discount apply by itself
    UserDiscount.objects.create(discount=plain_attached_user_discount, user=user)

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 1
    assert plain_attached_user_discount.id not in discounts.all().values_list(
        "id", flat=True
    )

    # make the regular one auto too - now we should have 2
    plain_discount.automatic = True
    plain_discount.save()

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 2
    assert plain_discount.id in discounts.all().values_list("id", flat=True)

    # add some financial assistance discounts
    finaid_tier = FlexiblePriceTierFactory(courseware_object=run.course)
    FlexiblePriceFactory(
        user=user,
        courseware_object=run.course,
        tier=finaid_tier,
        status=FlexiblePriceStatus.APPROVED,
    )

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 3
    assert finaid_tier.discount.id in discounts.all().values_list("id", flat=True)

    # test with a new basket and a new product, but for the same user
    # we should get the plain discount. we should _also_ get the product
    # discount, because the discount itself is automatic (but it won't apply,
    # because it won't be valid)

    new_product = ProductFactory.create()
    basket.delete()
    basket = Basket.objects.create(user=user)
    BasketItem.objects.create(basket=basket, product=new_product)

    discounts = get_auto_apply_discounts_for_basket(basket.id)

    assert discounts.count() == 2
    assert plain_discount.id in discounts.all().values_list("id", flat=True)
    assert plain_attached_product_discount.id in discounts.all().values_list(
        "id", flat=True
    )

    plain_attached_product_discount.automatic = False
    plain_attached_product_discount.save()

    # test with a new user, a new basket, and a new product
    # we should only see the plain_discount (because it got set to automatic
    # earlier and it's not attached to anything in particular)

    new_user = UserFactory.create()
    new_basket = Basket.objects.create(user=new_user)
    BasketItem.objects.create(basket=new_basket, product=new_product)

    discounts = get_auto_apply_discounts_for_basket(new_basket.id)

    assert discounts.count() == 1
    assert plain_discount.id in discounts.all().values_list("id", flat=True)


def test_get_auto_apply_discounts_respects_dates(user):
    """Test that the auto-apply discount function respects dates set on the Discount."""

    run = CourseRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    basket, _ = Basket.objects.get_or_create(user=user)

    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    # no dates
    plain_discount_1 = UnlimitedUseDiscountFactory.create(automatic=True)
    plain_discount_2 = UnlimitedUseDiscountFactory.create(automatic=True)

    discounts = get_auto_apply_discounts_for_basket(basket.id)
    assert discounts.count() == 2
    assert plain_discount_1.id in discounts.all().values_list("id", flat=True)
    assert plain_discount_2.id in discounts.all().values_list("id", flat=True)

    # expiration only
    plain_discount_1.expiration_date = now_in_utc() + timedelta(days=30)
    plain_discount_1.save()

    past_expiry = now_in_utc() - timedelta(days=30)
    with freezegun.freeze_time(past_expiry):
        plain_discount_2.expiration_date = past_expiry + timedelta(days=1)
        plain_discount_2.save()

    discounts = get_auto_apply_discounts_for_basket(basket.id)
    assert discounts.count() == 1
    assert plain_discount_1.id in discounts.all().values_list("id", flat=True)
    assert plain_discount_2.id not in discounts.all().values_list("id", flat=True)

    # activation - since discount 2 expires in the past, we shouldn't get any back now
    plain_discount_1.activation_date = now_in_utc() + timedelta(days=1)
    plain_discount_1.save()

    discounts = get_auto_apply_discounts_for_basket(basket.id)
    assert discounts.count() == 0


def test_quote_user_price_picks_the_cheapest_across_discount_classes(user):
    """
    Financial assistance, a user-tied discount and an automatic one compete on
    price alone, so the cheapest of the three wins whatever class it belongs
    to -- and checkout charges the quoted price.
    """
    product = ProductFactory.create(price=Decimal("100.00"))
    automatic = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=90, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    user_tied = UnlimitedUseDiscountFactory.create(
        amount=10, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    UserDiscount.objects.create(discount=user_tied, user=user)
    finaid = approve_flexible_price(user, product.purchasable_object.course, 20)

    quote = quote_user_price(product, user)

    assert quote.discount == automatic
    assert quote.price == Decimal("10.00")

    basket = Basket.objects.create(user=user)
    BasketItem.objects.create(basket=basket, product=product, quantity=1)
    for discount in (finaid, user_tied, automatic):
        apply_discount_to_basket(basket, discount, allow_finaid=True)

    assert basket.basket_items.first().discounted_price == quote.price


def test_quote_user_price_reports_no_discount_for_a_full_price_finaid_tier(user):
    """
    A candidate that quotes the list price is not worth reporting, so the
    0%-off top tier leaves the learner at list price with no discount -- and
    is still reported as the aid they hold.
    """
    product = ProductFactory.create(price=Decimal("100.00"))
    finaid = approve_flexible_price(user, product.purchasable_object.course, 0)

    quote = quote_user_price(product, user)

    assert quote.discount is None
    assert quote.price == product.price
    assert quote.flexible_price_discount == finaid


def test_quote_user_price_quotes_list_price_without_a_user(django_assert_num_queries):
    """An anonymous or absent user is quoted list price, sale or no sale,
    without reading the database at all.
    """
    product = ProductFactory.create()
    UnlimitedUseDiscountFactory.create(
        automatic=True, amount=50, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )

    for caller in (AnonymousUser(), None):
        with django_assert_num_queries(0):
            quote = quote_user_price(product, caller)
        assert quote.discount is None
        assert quote.price == product.price
        assert quote.flexible_price_discount is None
        assert quote.source_line is None


def test_quote_user_price_breaks_a_price_tie_on_the_lowest_discount_id(user):
    """
    Two automatic discounts quoting the same price are separated by id, so the
    quote names one discount rather than depending on iteration order.
    """
    product = ProductFactory.create(price=Decimal("100.00"))
    first = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=30, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    UnlimitedUseDiscountFactory.create(
        automatic=True, amount=30, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )

    quote = quote_user_price(product, user)

    assert quote.discount == first
    assert quote.price == Decimal("70.00")


def test_quote_user_price_ignores_a_user_discount_that_is_not_automatic(user):
    """
    A UserDiscount only allows the learner to redeem the discount; it doesn't
    offer it, so a non-automatic discount isn't quoted.
    """
    product = ProductFactory.create(price=Decimal("100.00"))
    discount = UnlimitedUseDiscountFactory.create(
        amount=40, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    UserDiscount.objects.create(discount=discount, user=user)

    quote = quote_user_price(product, user)

    assert quote.discount is None
    assert quote.price == Decimal("100.00")


def test_quote_user_price_quotes_an_automatic_the_learner_is_allowed(user):
    """An automatic discount whose allow list names the learner is quoted."""
    product = ProductFactory.create(price=Decimal("100.00"))
    discount = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=40, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    UserDiscount.objects.create(discount=discount, user=user)
    UserDiscount.objects.create(discount=discount, user=UserFactory.create())

    quote = quote_user_price(product, user)

    assert quote.discount == discount
    assert quote.price == Decimal("60.00")


def test_quote_user_price_skips_an_automatic_tied_to_another_learner(user):
    """
    An automatic discount carrying a UserDiscount for someone else is refused
    at checkout, so it is not quoted to this learner either.
    """
    product = ProductFactory.create()
    automatic = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=50, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    UserDiscount.objects.create(discount=automatic, user=UserFactory.create())

    quote = quote_user_price(product, user)

    assert quote.discount is None
    assert quote.price == product.price


def test_quote_user_price_skips_an_internal_discount(user):
    """
    Checkout refuses an internal discount, so a UserDiscount row tying one to
    this learner must not quote a price the cart will not honor.
    """
    product = ProductFactory.create()
    internal = InternalDiscountFactory.create()
    DiscountProduct.objects.create(discount=internal, product=product)
    UserDiscount.objects.create(discount=internal, user=user)

    quote = quote_user_price(product, user)

    assert quote.discount is None
    assert quote.price == product.price


def test_quote_user_price_skips_a_discount_linked_to_another_product(user):
    """
    A discount carrying DiscountProduct links is in scope only for the products
    those links name, so it does not price a product it is not linked to.
    """
    product = ProductFactory.create()
    linked = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=50, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    DiscountProduct.objects.create(discount=linked, product=ProductFactory.create())

    quote = quote_user_price(product, user)

    assert quote.discount is None
    assert quote.price == product.price


def test_quote_user_price_matches_checkout_for_linked_purchase(paid_amount_off_source):
    """
    The quoted price is the price PendingOrder charges for that discount, and
    the quote names the prior purchase the credit is spent from.
    """
    program_product = paid_amount_off_source.program_product
    user = paid_amount_off_source.user

    quote = quote_user_price(program_product, user)
    order = PendingOrder.create_from_product(program_product, user, quote.discount)

    assert quote.discount == paid_amount_off_source.discount
    assert quote.price == Decimal("899.00")
    assert quote.source_line == paid_amount_off_source.source_line
    assert order.total_price_paid == quote.price


def test_quote_user_price_confines_financial_assistance_to_its_courseware(user):
    """
    A tier discount carries no product links, so nothing but the aid lookup
    confines it: a product the learner was not approved for is quoted list
    price and reports no aid.
    """
    other = ProductFactory.create()
    approve_flexible_price(user, CourseRunFactory.create().course, 25)

    quote = quote_user_price(other, user)

    assert quote.discount is None
    assert quote.price == other.price
    assert quote.flexible_price_discount is None


def test_quote_user_price_keeps_an_automatic_that_is_also_a_tier_discount(user):
    """
    A discount that qualifies on its own -- here an automatic sale a tier also
    points at -- prices a product the learner holds no aid for, so being
    someone's tier discount does not narrow it to that courseware.
    """
    plain = ProductFactory.create(price=Decimal("100.00"))
    shared = UnlimitedUseDiscountFactory.create(
        automatic=True, amount=25, discount_type=DISCOUNT_TYPE_PERCENT_OFF
    )
    aided_course = CourseRunFactory.create().course
    tier = FlexiblePriceTierFactory.create(
        courseware_object=aided_course, discount=shared
    )
    FlexiblePriceFactory.create(
        user=user,
        courseware_object=aided_course,
        tier=tier,
        status=FlexiblePriceStatus.APPROVED,
    )

    quote = quote_user_price(plain, user)

    assert quote.discount == shared
    assert quote.price == Decimal("75.00")


def test_quote_user_price_query_count_does_not_grow_with_unrelated_discounts(
    paid_amount_off_source,
):
    """
    One quote costs what the learner's own applicable discounts cost and
    nothing more. Product scope is a filter on the candidate query rather than
    a check per candidate, so five automatic discounts on sale elsewhere leave
    the count untouched -- without that, each one costs queries whether or not
    it can price this product.
    """
    user = paid_amount_off_source.user
    program_product = paid_amount_off_source.program_product
    approve_flexible_price(user, CourseRunFactory.create().course, 25)
    UserDiscount.objects.create(
        discount=UnlimitedUseDiscountFactory.create(
            amount=10, discount_type=DISCOUNT_TYPE_PERCENT_OFF
        ),
        user=user,
    )

    def reload_product():
        return Product.objects.get(id=program_product.id)

    # ContentType.objects.get_for_model caches per process, so the first quote
    # pays for the lookups behind the source resolve and the second does not.
    quote_user_price(reload_product(), user)

    alone = reload_product()
    with zeal_context(), CaptureQueriesContext(connection) as before:
        quote_user_price(alone, user)

    for _ in range(5):
        elsewhere = OneTimePerUserDiscountFactory.create(
            automatic=True, amount=5, discount_type=DISCOUNT_TYPE_PERCENT_OFF
        )
        DiscountProduct.objects.create(
            discount=elsewhere, product=ProductFactory.create()
        )

    crowded = reload_product()
    with zeal_context(), CaptureQueriesContext(connection) as after:
        quote = quote_user_price(crowded, user)

    assert quote.discount == paid_amount_off_source.discount
    assert quote.price == Decimal("899.00")
    assert len(after) == len(before)


@pytest.mark.parametrize(
    "no_delay",
    [
        True,
        False,
    ],
)
def test_establish_basket_calls_create_user(mocker, no_delay):
    """Test that establish_basket calls create_user if there's no edX username."""

    if no_delay:
        expected_run_mock = mocker.patch("ecommerce.api.create_user")
        expected_skip_mock = mocker.patch("openedx.tasks.create_user_from_id.delay")
    else:
        expected_run_mock = mocker.patch("openedx.tasks.create_user_from_id.delay")
        expected_skip_mock = mocker.patch("ecommerce.api.create_user")

    user = UserFactory.create(no_openedx_api_auth=True, no_openedx_user=True)
    request = RequestFactory().get("/")
    request.user = user

    basket = establish_basket(request, no_delay=no_delay)

    expected_run_mock.assert_called_once()
    expected_run_mock.reset_mock()
    expected_skip_mock.assert_not_called()

    OpenEdxUserFactory.create(user=user)
    if not no_delay:
        user.clear_openedx_user_cache()

    basket.delete()

    user.refresh_from_db()
    request.user = user

    assert user.edx_username

    establish_basket(request)

    assert not expected_run_mock.called


def test_get_anonymous_basket_id_no_create_does_not_write_session():
    """Test that create=False never mints or writes an id into the session"""
    request = RequestFactory().get("/")
    request.session = {}

    result = get_anonymous_basket_id(request, create=False)

    assert result is None
    assert ANONYMOUS_BASKET_SESSION_KEY not in request.session


def test_get_anonymous_basket_id_create_mints_and_is_idempotent():
    """Test that create=True mints an id once and reuses it on subsequent calls"""
    request = RequestFactory().get("/")
    request.session = {}

    first_id = get_anonymous_basket_id(request, create=True)

    assert first_id is not None
    assert request.session[ANONYMOUS_BASKET_SESSION_KEY] == first_id

    second_id = get_anonymous_basket_id(request, create=True)

    assert second_id == first_id


def test_establish_basket_for_request_authenticated(user):
    """Test that an authenticated request dispatches to establish_basket"""
    request = RequestFactory().get("/")
    request.session = {}
    request.user = user

    basket = establish_basket_for_request(request)

    assert basket.user_id == user.id
    assert basket.is_anonymous is False


def test_establish_basket_for_request_anonymous_creates_basket():
    """Test that an anonymous request creates a basket keyed by the session's anonymous id"""
    request = RequestFactory().get("/")
    request.session = {}
    request.user = AnonymousUser()

    basket = establish_basket_for_request(request)

    assert basket.is_anonymous is True
    assert str(basket.anonymous_id) == request.session[ANONYMOUS_BASKET_SESSION_KEY]

    # A second call with the same session should return the same basket
    same_basket = establish_basket_for_request(request)
    assert same_basket.id == basket.id


def test_establish_basket_for_request_for_update_locks_basket(mocker):
    """Test that for_update=True re-fetches the basket with select_for_update"""
    request = RequestFactory().get("/")
    request.session = {}
    request.user = AnonymousUser()

    select_for_update_spy = mocker.spy(Basket.objects, "select_for_update")

    basket = establish_basket_for_request(request, for_update=True)

    select_for_update_spy.assert_called_once()
    assert basket.is_anonymous is True


def test_claim_anonymous_basket_no_session_returns_none(user):
    """Test that there's nothing to claim if the session has no anonymous basket id"""
    request = RequestFactory().get("/")
    request.session = {}
    request.user = user

    assert claim_anonymous_basket(request) is None


def test_claim_anonymous_basket_missing_basket_row_returns_none(user):
    """Test a stale session id (e.g. the basket was culled) returns None rather than raising"""
    request = RequestFactory().get("/")
    request.session = {ANONYMOUS_BASKET_SESSION_KEY: str(uuid.uuid4())}
    request.user = user

    assert claim_anonymous_basket(request) is None


def test_claim_anonymous_basket_claims_and_pops_session(user):
    """Test the normal claim path: basket is reassigned, anonymous_id cleared, session popped"""
    anon_request = RequestFactory().get("/")
    anon_request.session = {}
    anon_request.user = AnonymousUser()
    anon_basket = establish_basket_for_request(anon_request)

    claim_request = RequestFactory().get("/")
    claim_request.session = anon_request.session
    claim_request.user = user

    claimed = claim_anonymous_basket(claim_request)

    assert claimed.id == anon_basket.id
    assert claimed.user_id == user.id
    assert claimed.anonymous_id is None
    assert ANONYMOUS_BASKET_SESSION_KEY not in claim_request.session


def test_claim_anonymous_basket_discards_existing_user_basket(user):
    """Test that an existing basket for the user is discarded in favor of the anonymous one"""
    existing_basket = Basket.objects.create(user=user)

    anon_request = RequestFactory().get("/")
    anon_request.session = {}
    anon_request.user = AnonymousUser()
    anon_basket = establish_basket_for_request(anon_request)

    claim_request = RequestFactory().get("/")
    claim_request.session = anon_request.session
    claim_request.user = user

    claimed = claim_anonymous_basket(claim_request)

    assert claimed.id == anon_basket.id
    assert not Basket.objects.filter(pk=existing_basket.pk).exists()


def test_claim_anonymous_basket_does_not_apply_user_discount_after_conversion(user):
    """A UserDiscount is an allow list, so claiming a basket doesn't apply it"""
    product = ProductFactory.create()
    discount = UnlimitedUseDiscountFactory.create()
    UserDiscount.objects.create(discount=discount, user=user)

    anon_request = RequestFactory().get("/")
    anon_request.session = {}
    anon_request.user = AnonymousUser()
    anon_basket = establish_basket_for_request(anon_request)
    BasketItem.objects.create(basket=anon_basket, product=product)

    assert BasketDiscount.objects.filter(redeemed_basket=anon_basket).count() == 0

    claim_request = RequestFactory().get("/")
    claim_request.session = anon_request.session
    claim_request.user = user

    claimed = claim_anonymous_basket(claim_request)

    assert not BasketDiscount.objects.filter(
        redeemed_basket=claimed, redeemed_discount=discount
    ).exists()


def test_cull_anonymous_baskets(settings, user):
    """Test that only anonymous baskets older than the cutoff are removed"""
    settings.ANONYMOUS_BASKET_CULL_AGE = 100

    old_anon_basket = Basket.objects.create(anonymous_id=uuid.uuid4())
    Basket.objects.filter(pk=old_anon_basket.pk).update(
        updated_on=now_in_utc() - timedelta(seconds=200)
    )

    recent_anon_basket = Basket.objects.create(anonymous_id=uuid.uuid4())

    old_user_basket = Basket.objects.create(user=user)
    Basket.objects.filter(pk=old_user_basket.pk).update(
        updated_on=now_in_utc() - timedelta(seconds=200)
    )

    cull_anonymous_baskets()

    assert not Basket.objects.filter(pk=old_anon_basket.pk).exists()
    assert Basket.objects.filter(pk=recent_anon_basket.pk).exists()
    assert Basket.objects.filter(pk=old_user_basket.pk).exists()


def test_cull_stale_pending_orders(settings, user):
    """
    Only pending orders older than the cutoff with no payment activity or
    funded redemptions should be removed.
    """
    settings.PENDING_ORDER_CULL_AGE_DAYS = 60
    old = now_in_utc() - timedelta(days=61)

    def age_order(order, created_on=old):
        Order.objects.filter(pk=order.pk).update(created_on=created_on)
        return order

    def make_order(state=OrderStatus.PENDING, *, created_on=old):
        return age_order(OrderFactory.create(purchaser=user, state=state), created_on)

    def make_pending_line():
        line = make_purchase(
            user, CourseRunFactory.create(), Decimal(100), state=OrderStatus.PENDING
        )
        age_order(line.order)
        return line

    stale_line = make_pending_line()
    stale = stale_line.order
    stale_redemption = DiscountRedemptionFactory.create(redeemed_order=stale)
    recent = make_order(created_on=now_in_utc() - timedelta(days=59))
    old_fulfilled = make_order(OrderStatus.FULFILLED)
    old_canceled = make_order(OrderStatus.CANCELED)
    with_transaction = make_order()
    TransactionFactory.create(order=with_transaction, transaction_id="paid")
    with_stripe_event = make_order()
    StripeEventLog.objects.create(
        event_id="evt_test", event_data={}, related_order=with_stripe_event
    )
    funding_line = make_pending_line()
    DiscountRedemptionFactory.create(source_line=funding_line)

    cull_stale_pending_orders()

    assert not Order.objects.filter(pk=stale.pk).exists()
    assert not Line.objects.filter(pk=stale_line.pk).exists()
    assert not DiscountRedemption.objects.filter(pk=stale_redemption.pk).exists()
    for kept in [
        recent,
        old_fulfilled,
        old_canceled,
        with_transaction,
        with_stripe_event,
        funding_line.order,
    ]:
        assert Order.objects.filter(pk=kept.pk).exists()


@pytest.mark.parametrize(
    "stripe_status",
    [
        STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
        STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
        STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        None,
    ],
)
def test_cull_stale_pending_orders_checks_stripe(mocker, settings, user, stripe_status):
    """
    Stale Stripe orders should be checked with Stripe first: only cancelled
    sessions are culled, paid ones are resolved, and the rest are kept. A
    status of None means the Stripe lookup failed.
    """
    settings.PENDING_ORDER_CULL_AGE_DAYS = 60
    mock_status = mocker.patch(
        "ecommerce.api.process_stripe_checkout_session_status",
        return_value={"status": stripe_status, "transaction": {"id": "cs_test"}},
        side_effect=None if stripe_status else APIConnectionError("Stripe is down"),
    )
    mock_fulfill = mocker.patch("ecommerce.models.OrderFlow.fulfill")
    mocker.patch("ecommerce.api.sync_hubspot_deal")

    order = OrderFactory.create(
        purchaser=user, gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )
    TransactionFactory.create(
        order=order,
        transaction_id="cs_test_stale",
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
        data={"object": STRIPE_OBJECT_CHECKOUT_SESSION, "id": "cs_test_stale"},
    )
    Order.objects.filter(pk=order.pk).update(
        created_on=now_in_utc() - timedelta(days=61)
    )

    if stripe_status:
        cull_stale_pending_orders()
    else:
        with pytest.raises(APIConnectionError):
            cull_stale_pending_orders()

    mock_status.assert_called_once_with("cs_test_stale")
    assert Order.objects.filter(pk=order.pk).exists() is not (
        stripe_status == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED
    )
    if stripe_status == STRIPE_OVERALL_CHECKOUT_STATUS_PAID:
        mock_fulfill.assert_called_once_with(
            {"id": "cs_test"}, already_enrolled=False, skip_receipt=False
        )
    else:
        mock_fulfill.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_cull_stale_pending_orders_fulfills_paid_order_outside_transaction(
    mocker, settings
):
    """
    The cull runs from a Celery task, which isn't in a transaction. Fulfilling a
    paid stale order there should work, so its row lock needs a transaction of
    its own. The other tests can't catch this: each runs in a transaction.
    """
    settings.PENDING_ORDER_CULL_AGE_DAYS = 60
    mocker.patch(
        "ecommerce.api.process_stripe_checkout_session_status",
        return_value={
            "status": STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
            "transaction": {
                "id": "cs_test_stale_paid",
                "object": STRIPE_OBJECT_CHECKOUT_SESSION,
                "payment_status": STRIPE_PAYMENT_STATUS_PAID,
                "payment_record": STRIPE_TEST_PAYMENT_RECORD_ID,
                "amount_total": 1000,
            },
        },
    )
    mocker.patch("ecommerce.api.sync_hubspot_deal")
    mock_receipt = mocker.patch("ecommerce.models.send_ecommerce_order_receipt")

    order = OrderFactory.create(
        state=OrderStatus.PENDING,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    TransactionFactory.create(
        order=order,
        transaction_id="cs_test_stale_paid",
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
        data={"object": STRIPE_OBJECT_CHECKOUT_SESSION, "id": "cs_test_stale_paid"},
    )
    Order.objects.filter(pk=order.pk).update(
        created_on=now_in_utc() - timedelta(days=61)
    )

    cull_stale_pending_orders()

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    assert order.transactions.get().amount == Decimal("10.00")
    assert find_order_for_stripe_payment_record(STRIPE_TEST_PAYMENT_RECORD_ID) == order
    mock_receipt.delay.assert_called_once_with(order.id)


def test_log_stripe_event():
    """Test that the event logging functionality works as expected."""

    event = stripe_event()
    log_stripe_event(event)

    assert StripeEventLog.objects.filter(event_id=event.id).exists()


def _configure_checkout_session_object(
    order_line, *, was_successful=True, is_expired=False
):
    """
    Generate and configure a Stripe CheckoutSession for testing.

    This all sets up a Stripe Event with a checkout session that looks
    right-ish for the order. A lot of this data will be set to whatever
    is in the sample object, which is fine; we really only care about the
    reference number and status fields when processing.

    The data is not signed - Stripe passes this in the HTTP headers and that
    is handled before it gets to what's under test.

    Note that was_successful and is_expired are different states and would
    be different events. was_successful is ignored if is_expired is True.

    Args:
    - order_line (Line): the line item to start with
    - was_successful (bool): if the result should be a successful one or not
    - is_expired (bool): if the session expired
    """

    cart_item = CartItem(
        sku=order_line.courseware,
        code=order_line.courseware,
        unitprice=Decimal(order_line.unit_price),
        name=order_line.courseware,
    )

    # use the payment gateway to generate the line items to get everything
    # shaped right, then convert those to StripeObject so they match what
    # Stripe sends. (also, their to_dict has a "for_json" that fixes
    # Decimal and other things, but not if it's not a StripeObject.)
    gateway = PaymentGateway.get_gateway_class(MITOL_PAYMENT_GATEWAY_STRIPE)
    formatted_line = gateway._generate_line_item(cart_item)  # noqa: SLF001
    formatted_lines = convert_to_stripe_object([formatted_line])

    event = stripe_event()

    event.type = (
        "checkout.session.expired" if is_expired else "checkout.session.completed"
    )
    event.data.object = stripe_checkout_session()
    event.data.object.mode = "payment"
    event.data.object.line_items = formatted_lines
    event.data.object.client_reference_id = order_line.order.reference_number
    event.data.object.customer_email = order_line.order.purchaser.email
    # Stripe expects this in cents.
    event.data.object.amount_total = int(order_line.order.total_price_paid * 100)
    event.data.object.amount_subtotal = int(order_line.order.total_price_paid * 100)

    if is_expired:
        event.data.object.payment_status = STRIPE_PAYMENT_STATUS_UNPAID
        event.data.object.status = STRIPE_CHECKOUT_SESSION_STATUS_EXPIRED
    elif was_successful:
        event.data.object.payment_status = STRIPE_PAYMENT_STATUS_PAID
        event.data.object.status = STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE
    else:
        event.data.object.payment_status = STRIPE_PAYMENT_STATUS_UNPAID
        event.data.object.status = STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE

    return event


class MockedCheckoutSessionClient:
    """Mocked Stripe CheckoutSession client"""

    session_status = ""
    payment_status = ""
    payment_intent_status = ""
    cancel_reason = ""
    reference_number = ""

    def __init__(  # noqa: PLR0913
        self,
        session_status,
        payment_status,
        payment_intent_status,
        cancel_reason,
        ref_no,
        payment_record_id="",
    ):
        """Set up the session with the noted statuses."""

        self.session_status = session_status
        self.payment_status = payment_status
        self.reference_number = ref_no
        # These get ignored later on if expand doesn't get set.
        self.payment_intent_status = payment_intent_status
        self.cancel_reason = cancel_reason
        # Only returned when retrieved with a preview API version, like Stripe.
        self.payment_record_id = payment_record_id
        self.retrieve_options = None

    def retrieve(self, session_id, params=None, options=None):
        """Retrieve the (fake) checkout session."""

        self.retrieve_options = options

        session = stripe_checkout_session()
        session.id = session_id
        session.status = self.session_status
        session.payment_status = self.payment_status
        session.client_reference_id = self.reference_number

        if self.payment_record_id and str(
            (options or {}).get("stripe_version", "")
        ).endswith(".preview"):
            session.payment_record = self.payment_record_id

        if (
            isinstance(params, dict)
            and "expand" in params
            and "payment_intent" in params["expand"]
            and len(self.payment_intent_status) > 0
        ):
            session.payment_intent = stripe_payment_intent()
            session.payment_intent.status = self.payment_intent_status
            if self.cancel_reason:
                session.payment_intent.cancellation_reason = self.cancel_reason

        return session


@pytest.mark.parametrize(
    (
        "cs_status",
        "cs_payment_status",
        "pi_status",
        "pi_cancel_reason",
        "expected_status",
    ),
    [
        (
            STRIPE_CHECKOUT_SESSION_STATUS_OPEN,
            STRIPE_PAYMENT_STATUS_UNPAID,
            "",
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_PAID,
            "",
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_NPR,
            "",
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_EXPIRED,
            STRIPE_PAYMENT_STATUS_UNPAID,
            "",
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_OPEN,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_PROCESSING,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_PROCESSING,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_PAID,
            STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            # Stripe's own spelling, so the constant can't drift from it
            "canceled",
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_ACTION,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CAPTURE,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CONFIRMATION,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
        ),
        (
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_UNPAID,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD,
            "",
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
        ),
    ],
)
def test_process_stripe_checkout_completed(  # noqa: PLR0913
    mocker,
    bootstrapped_verified_program,
    cs_status,
    cs_payment_status,
    pi_status,
    pi_cancel_reason,
    expected_status,
):
    """
    Test that the checkout processing works.

    As a side effect, this also tests process_stripe_checkout_session_status.
    """

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
    )

    mocked_cs_client = mocker.patch(
        "ecommerce.api._get_stripe_checkout_session_v1",
        side_effect=lambda: MockedCheckoutSessionClient(
            cs_status,
            cs_payment_status,
            pi_status,
            pi_cancel_reason,
            order_line.order.reference_number,
        ),
    )

    event = _configure_checkout_session_object(order_line)

    updated_order = process_stripe_checkout_completed(event)

    mocked_cs_client.assert_called()
    assert updated_order
    assert updated_order.id == order_line.order.id
    if expected_status in [
        STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
    ]:
        assert updated_order.state == OrderStatus.PENDING
    elif expected_status == STRIPE_OVERALL_CHECKOUT_STATUS_PAID:
        assert updated_order.state == OrderStatus.FULFILLED
    elif expected_status == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED:
        assert updated_order.state == OrderStatus.CANCELED
    else:
        assert updated_order.state == OrderStatus.ERRORED


@pytest.mark.parametrize(
    "event_type",
    [
        STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
        STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
    ],
)
@pytest.mark.parametrize("payment_method_types_enabled", [True, False])
def test_process_stripe_checkout_completed_custom_payment_method(
    mocker,
    settings,
    bootstrapped_verified_program,
    payment_method_types_enabled,
    event_type,
):
    """
    A custom payment method (e.g. PayPal) checkout has no PaymentIntent, just a
    PaymentRecord. The order should be fulfilled, and the PaymentRecord saved
    with the payment so the refund can be matched to it later. The PaymentRecord
    is only on preview API versions, so it's only requested if custom payment
    method types are turned on. Delayed payments are fulfilled from the async
    payment succeeded event the same way.
    """

    settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES = (
        payment_method_types_enabled
    )
    *_, cr_product = bootstrapped_verified_program
    order_line = LineFactory.create(
        product_version=Version.objects.get_for_object(cr_product).get(),
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
    )
    cs_client = MockedCheckoutSessionClient(
        STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
        STRIPE_PAYMENT_STATUS_PAID,
        "",
        "",
        order_line.order.reference_number,
        payment_record_id=STRIPE_TEST_PAYMENT_RECORD_ID,
    )
    mocker.patch(
        "ecommerce.api._get_stripe_checkout_session_v1", return_value=cs_client
    )

    event = _configure_checkout_session_object(order_line)
    event.type = event_type
    updated_order = process_stripe_checkout_completed(event)

    assert updated_order.state == OrderStatus.FULFILLED
    payment_data = updated_order.transactions.get(
        transaction_type=TRANSACTION_TYPE_PAYMENT
    ).data
    if payment_method_types_enabled:
        assert cs_client.retrieve_options["stripe_version"].endswith(".preview")
        assert (
            payment_data["data"]["object"]["payment_record"]
            == STRIPE_TEST_PAYMENT_RECORD_ID
        )
        assert (
            find_order_for_stripe_payment_record(STRIPE_TEST_PAYMENT_RECORD_ID)
            == updated_order
        )
    else:
        assert cs_client.retrieve_options is None
        assert "payment_record" not in payment_data["data"]["object"]


@pytest.mark.parametrize("state", [OrderStatus.PENDING, OrderStatus.CANCELED])
def test_process_stripe_checkout_expired(bootstrapped_verified_program, state):
    """
    Test that expiry works as expected.

    This works a bit differenty than the completed webhook; a hit here signifies
    that the order is effectively cancelled so we can do less processing. The
    order may already be cancelled, as expiring a session ourselves cancels it.
    """

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        order__state=state,
    )

    event = _configure_checkout_session_object(order_line, is_expired=True)

    updated_order = process_stripe_checkout_expired(event)

    assert updated_order
    assert updated_order.id == order_line.order.id
    assert updated_order.state == OrderStatus.CANCELED


def test_process_stripe_checkout_expired_no_order(bootstrapped_verified_program):
    """An expired session that doesn't belong to an order (e.g. the admin's check) is ignored."""

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
    )

    event = _configure_checkout_session_object(order_line, is_expired=True)
    event.data.object.client_reference_id = "payment-method-validation"

    assert process_stripe_checkout_expired(event) is False
    order_line.order.refresh_from_db()
    assert order_line.order.state == OrderStatus.PENDING


def _mock_paid_checkout_session(mocker, order_line):
    """Make the session status lookup report a paid session for the order."""

    mocker.patch(
        "ecommerce.api._get_stripe_checkout_session_v1",
        side_effect=lambda: MockedCheckoutSessionClient(
            STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
            STRIPE_PAYMENT_STATUS_PAID,
            STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
            "",
            order_line.order.reference_number,
        ),
    )


def test_process_stripe_checkout_async_payment_succeeded_fulfills(
    mocker, bootstrapped_verified_program
):
    """A delayed payment clearing should fulfill the pending order."""

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        order__state=OrderStatus.PENDING,
    )
    _mock_paid_checkout_session(mocker, order_line)
    mocked_fulfill = mocker.patch("ecommerce.api.fulfill_completed_order")

    event = _configure_checkout_session_object(order_line)
    event.type = "checkout.session.async_payment_succeeded"

    process_stripe_checkout_completed(event)

    mocked_fulfill.assert_called_once()
    assert mocked_fulfill.call_args.args[0] == order_line.order


@pytest.mark.parametrize(
    ("order_state", "is_error"),
    [
        (OrderStatus.FULFILLED, False),
        (OrderStatus.REFUNDED, False),
        (OrderStatus.PARTIALLY_REFUNDED, False),
        (OrderStatus.CANCELED, True),
        (OrderStatus.DECLINED, True),
        (OrderStatus.ERRORED, True),
        (OrderStatus.REVIEW, True),
    ],
)
def test_process_stripe_checkout_completed_paid_order_not_pending(
    mocker, bootstrapped_verified_program, order_state, is_error
):
    """
    A paid event for an order that isn't pending isn't fulfilled again.

    A repeat event for an order that was already fulfilled is expected, so it's
    only logged; one for an order that was canceled, declined or errored means
    the learner paid for nothing, so it's logged as an error.
    """

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        order__state=order_state,
    )
    _mock_paid_checkout_session(mocker, order_line)
    mocked_fulfill = mocker.patch("ecommerce.api.fulfill_completed_order")
    mocked_log = mocker.patch("ecommerce.api.log")

    event = _configure_checkout_session_object(order_line)
    event.type = "checkout.session.async_payment_succeeded"

    updated_order = process_stripe_checkout_completed(event)

    mocked_fulfill.assert_not_called()
    assert updated_order.state == order_state
    assert mocked_log.error.called is is_error


@pytest.mark.parametrize(
    ("starting_state", "expected_state"),
    [
        (OrderStatus.PENDING, OrderStatus.ERRORED),
        (OrderStatus.FULFILLED, OrderStatus.FULFILLED),
    ],
)
def test_process_stripe_checkout_async_payment_failed(
    bootstrapped_verified_program, starting_state, expected_state
):
    """A failed delayed payment should error a pending order and leave others alone."""

    *_, cr_product = bootstrapped_verified_program

    product_version = Version.objects.get_for_object(cr_product).get()
    order_line = LineFactory.create(
        product_version=product_version,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        order__state=starting_state,
    )

    event = _configure_checkout_session_object(order_line, was_successful=False)
    event.type = "checkout.session.async_payment_failed"

    updated_order = process_stripe_checkout_async_payment_failed(event)

    assert updated_order.id == order_line.order.id
    assert updated_order.state == expected_state


@pytest.mark.parametrize("test_type", ["empty", "completed", "cancelled"])
def test_retrieve_pending_cs_orders(mocker, test_type):
    """Test that pending CyberSource order get pulled successfully."""

    if test_type == "empty":
        order = []
        return_value = {}
    else:
        order = [OrderFactory.create(state=OrderStatus.PENDING)]
        return_value = {
            order[0].reference_number: {
                "req_reference_number": order[0].reference_number,
                "reason_code": 100 if test_type == "completed" else 999,
            }
        }

    mocked_cs_gateway = mocker.patch(
        "mitol.payment_gateway.api.CyberSourcePaymentGateway.find_and_get_transactions",
        return_value=return_value,
    )

    completed, cancelled = _retrieve_pending_cybersource_orders(order)

    if test_type == "empty":
        mocked_cs_gateway.asesrt_not_called()
        assert len(completed.keys()) == 0
        assert len(cancelled.keys()) == 0
    else:
        mocked_cs_gateway.assert_called()
        assert len(completed.keys()) == (0 if test_type == "cancelled" else 1)
        assert len(cancelled.keys()) == (0 if test_type == "completed" else 1)


def test_apply_discount_validates_against_the_whole_basket(
    paid_amount_off_source,
):
    """A discount linked to the second basket item is applied, not refused against the first."""
    basket = Basket.objects.create(user=paid_amount_off_source.user)
    BasketItem.objects.create(
        basket=basket, product=ProductFactory.create(), quantity=1
    )
    BasketItem.objects.create(
        basket=basket, product=paid_amount_off_source.program_product, quantity=1
    )
    UserDiscount.objects.create(
        user=paid_amount_off_source.user, discount=paid_amount_off_source.discount
    )

    apply_discount_to_basket(basket, paid_amount_off_source.discount)

    assert basket.discounts.get().redeemed_discount == paid_amount_off_source.discount


def test_revalidation_passes_a_resolvable_program_child_purchase_discount(
    paid_amount_off_source,
):
    """
    Both revalidation call sites hand the basket's products to is_redeemable_by.
    Without them a program-child-purchase discount fails closed, and a False from
    check_basket_discounts_for_validity wipes every basket discount and blocks
    checkout.
    """
    basket = Basket.objects.create(user=paid_amount_off_source.user)
    BasketItem.objects.create(
        basket=basket, product=paid_amount_off_source.program_product, quantity=1
    )
    UserDiscount.objects.create(
        user=paid_amount_off_source.user, discount=paid_amount_off_source.discount
    )

    apply_discount_to_basket(basket, paid_amount_off_source.discount)

    assert basket.discounts.get().redeemed_discount == paid_amount_off_source.discount
    assert check_basket_discounts_for_validity(basket) is True


STRIPE_TEST_PAYMENT_INTENT_ID = "pi_1GszsK2eZvKYlo2CfhZyoZLp"
STRIPE_TEST_PAYMENT_RECORD_ID = "pr_test_65Vn0dl402JSKo4eCDq41Ae4ZdXmfNLVJQ"


def _stripe_payment_transaction_data(
    data_shape,
    payment_intent_id,
    *,
    payment_status="paid",
    amount_total=1000,
):
    """
    Return payment transaction data for a Stripe order.

    - event: a checkout.session.completed Event (from the webhook)
    - session: a CheckoutSession with an unexpanded PaymentIntent
    - session_expanded: a CheckoutSession with the PaymentIntent expanded
      (from the pending order check)
    - record_event / record_session: the event or CheckoutSession for a custom
      payment method payment, which has a PaymentRecord and no PaymentIntent
      (payment_intent_id is used as the PaymentRecord ID)
    """

    if data_shape == "record_event":
        return {
            "id": f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "data": {
                "object": {
                    "id": "cs_test",
                    "object": "checkout.session",
                    "payment_intent": None,
                    "payment_record": payment_intent_id,
                }
            },
        }

    if data_shape == "record_session":
        return {
            "id": f"cs_{uuid.uuid4().hex}",
            "object": "checkout.session",
            "payment_intent": None,
            "payment_record": payment_intent_id,
        }

    if data_shape == "event":
        return {
            "id": f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "data": {
                "object": {
                    "id": "cs_test",
                    "object": "checkout.session",
                    "payment_intent": payment_intent_id,
                    "payment_status": payment_status,
                    "amount_total": amount_total,
                    "currency": "usd",
                }
            },
        }

    if data_shape == "session":
        return {
            "id": f"cs_{uuid.uuid4().hex}",
            "object": "checkout.session",
            "payment_intent": payment_intent_id,
            "payment_status": payment_status,
            "amount_total": amount_total,
            "currency": "usd",
        }

    return {
        "id": f"cs_{uuid.uuid4().hex}",
        "object": "checkout.session",
        "payment_intent": {"id": payment_intent_id, "object": "payment_intent"},
        "payment_status": payment_status,
        "amount_total": amount_total,
        "currency": "usd",
    }


def _create_stripe_order_with_payment(
    *,
    state=OrderStatus.FULFILLED,
    data_shape="event",
    payment_intent_id=STRIPE_TEST_PAYMENT_INTENT_ID,
    **data_kwargs,
):
    """Create a Stripe order with a payment transaction for the PaymentIntent."""

    order = OrderFactory.create(
        state=state,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    data = _stripe_payment_transaction_data(
        data_shape, payment_intent_id, **data_kwargs
    )
    TransactionFactory.create(
        order=order,
        transaction_id=data["id"],
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data=data,
    )

    return order


def _configure_refund_event(
    event_type=STRIPE_EVENT_REFUND_UPDATED,
    *,
    status="succeeded",
    payment_intent_id=STRIPE_TEST_PAYMENT_INTENT_ID,
    payment_record_id=None,
    amount=1000,
):
    """Generate a Stripe refund event."""

    refund = stripe_refund()
    refund.status = status
    refund.payment_intent = payment_intent_id
    refund.payment_record = payment_record_id
    refund.amount = amount

    event = stripe_event()
    event.id = f"evt_{uuid.uuid4().hex}"
    event.type = event_type
    event.data.object = refund

    return event


@pytest.mark.parametrize("data_shape", ["event", "session", "session_expanded"])
def test_find_order_for_stripe_payment_intent(data_shape):
    """The order should be found no matter how the payment was recorded."""

    order = _create_stripe_order_with_payment(data_shape=data_shape)
    _create_stripe_order_with_payment(payment_intent_id="pi_someotherintent")

    assert find_order_for_stripe_payment_intent(STRIPE_TEST_PAYMENT_INTENT_ID) == order


@pytest.mark.parametrize("data_shape", ["record_event", "record_session"])
def test_find_order_for_stripe_payment_record(data_shape):
    """The order should be found from the PaymentRecord of a custom payment."""

    order = _create_stripe_order_with_payment(
        data_shape=data_shape, payment_intent_id=STRIPE_TEST_PAYMENT_RECORD_ID
    )
    _create_stripe_order_with_payment(
        data_shape=data_shape, payment_intent_id="pr_test_someotherrecord"
    )
    _create_stripe_order_with_payment()

    assert find_order_for_stripe_payment_record(STRIPE_TEST_PAYMENT_RECORD_ID) == order
    assert find_order_for_stripe_payment_record("pr_test_nomatch") is None


@pytest.mark.parametrize(
    ("paid_session_payment", "find_order", "payment_id"),
    [
        (
            {"payment_intent": None, "payment_record": STRIPE_TEST_PAYMENT_RECORD_ID},
            find_order_for_stripe_payment_record,
            STRIPE_TEST_PAYMENT_RECORD_ID,
        ),
        (
            {"payment_intent": {"id": STRIPE_TEST_PAYMENT_INTENT_ID}},
            find_order_for_stripe_payment_intent,
            STRIPE_TEST_PAYMENT_INTENT_ID,
        ),
    ],
)
def test_stripe_order_fulfilled_from_session_can_be_found_for_refund(
    paid_session_payment, find_order, payment_id
):
    """
    The pending and stale order checks fulfill an order with its CheckoutSession,
    which has the same ID as the session logged at checkout. The paid session
    should replace that one, since only it has the PaymentIntent or
    PaymentRecord that refunds are matched on.
    """

    order = OrderFactory.create(
        state=OrderStatus.PENDING,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    session = {
        "id": "cs_test_fulfilled_from_session",
        "object": STRIPE_OBJECT_CHECKOUT_SESSION,
    }
    order.get_object_flow().create_transaction(
        {**session, "payment_intent": None},
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
    )
    assert find_order(payment_id) is None

    PendingOrder.objects.get(pk=order.id).get_object_flow().fulfill(
        {
            **session,
            **paid_session_payment,
            "payment_status": STRIPE_PAYMENT_STATUS_PAID,
            "amount_total": 1000,
        }
    )

    assert find_order(payment_id) == order
    assert order.transactions.count() == 1
    assert order.transactions.get().amount == Decimal("10.00")


def test_stripe_order_cancelled_from_session_records_no_amount():
    """
    The pending order check cancels an order whose CheckoutSession expired, and
    passes that session along. Nothing was paid, so the transaction logged at
    checkout shouldn't pick up the session's total as its amount.
    """

    order = OrderFactory.create(
        state=OrderStatus.PENDING,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    session = {
        "id": "cs_test_cancelled_from_session",
        "object": STRIPE_OBJECT_CHECKOUT_SESSION,
        "payment_intent": None,
        "amount_total": 1000,
    }
    order.get_object_flow().create_transaction(
        {**session, "status": "open", "payment_status": STRIPE_PAYMENT_STATUS_UNPAID},
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
    )

    PendingOrder.objects.get(pk=order.id).get_object_flow().cancel(
        api_response_data={
            **session,
            "status": "expired",
            "payment_status": STRIPE_PAYMENT_STATUS_UNPAID,
        }
    )

    order.refresh_from_db()
    assert order.state == OrderStatus.CANCELED
    assert order.transactions.get().amount == Decimal(0)


def test_find_order_for_stripe_payment_intent_no_match():
    """None should be returned if nothing matches the PaymentIntent."""

    _create_stripe_order_with_payment(payment_intent_id="pi_someotherintent")

    assert find_order_for_stripe_payment_intent(STRIPE_TEST_PAYMENT_INTENT_ID) is None


@pytest.mark.parametrize(
    "event_type", [STRIPE_EVENT_REFUND_UPDATED, STRIPE_EVENT_CHARGE_REFUND_UPDATED]
)
@pytest.mark.parametrize("amount", [1000, 500])
def test_process_stripe_refund_updated(
    mocker, event_type, amount, django_capture_on_commit_callbacks
):
    """A succeeded refund should refund the order and downgrade the learner."""

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment()
    event = _configure_refund_event(event_type, amount=amount)

    with django_capture_on_commit_callbacks(execute=True):
        result = process_stripe_refund_updated(event)

    assert result == order
    assert result.state == OrderStatus.REFUNDED

    refund_transaction = order.transactions.get(
        transaction_type=TRANSACTION_TYPE_REFUND
    )
    assert refund_transaction.transaction_id == event.data.object.id
    assert refund_transaction.amount == Decimal(amount) / 100
    assert refund_transaction.data == event.data.object.to_dict(for_json=True)

    downgrade_task_mock.assert_called_once_with(order.id)


def test_process_stripe_refund_updated_payment_record(
    mocker, django_capture_on_commit_callbacks
):
    """
    A refund for a custom payment method (e.g. PayPal) has a PaymentRecord and
    no PaymentIntent; it should refund the order paid with that PaymentRecord.
    """

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment(
        data_shape="record_event", payment_intent_id=STRIPE_TEST_PAYMENT_RECORD_ID
    )
    event = _configure_refund_event(
        payment_intent_id=None, payment_record_id=STRIPE_TEST_PAYMENT_RECORD_ID
    )

    with django_capture_on_commit_callbacks(execute=True):
        result = process_stripe_refund_updated(event)

    assert result == order
    assert result.state == OrderStatus.REFUNDED
    assert (
        order.transactions.get(transaction_type=TRANSACTION_TYPE_REFUND).transaction_id
        == event.data.object.id
    )
    downgrade_task_mock.assert_called_once_with(order.id)


def test_process_stripe_refund_updated_both_events(
    mocker, django_capture_on_commit_callbacks
):
    """Stripe sends two events per refund; only one should refund the order."""

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment()

    with django_capture_on_commit_callbacks(execute=True):
        assert (
            process_stripe_refund_updated(
                _configure_refund_event(STRIPE_EVENT_REFUND_UPDATED)
            )
            == order
        )
        assert (
            process_stripe_refund_updated(
                _configure_refund_event(STRIPE_EVENT_CHARGE_REFUND_UPDATED)
            )
            is True
        )

    assert (
        order.transactions.filter(transaction_type=TRANSACTION_TYPE_REFUND).count() == 1
    )
    downgrade_task_mock.assert_called_once_with(order.id)


@pytest.mark.parametrize("status", ["pending", "requires_action", "failed", "canceled"])
def test_process_stripe_refund_updated_not_succeeded(mocker, status):
    """Refunds that haven't succeeded should be skipped."""

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment()

    assert process_stripe_refund_updated(_configure_refund_event(status=status)) is True

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    assert not order.transactions.filter(
        transaction_type=TRANSACTION_TYPE_REFUND
    ).exists()
    downgrade_task_mock.assert_not_called()


@pytest.mark.parametrize(
    ("order_state", "expected_result"),
    [
        (OrderStatus.REFUNDED, True),
        (OrderStatus.PENDING, False),
        (OrderStatus.CANCELED, False),
        (OrderStatus.PARTIALLY_REFUNDED, False),
    ],
)
def test_process_stripe_refund_updated_wrong_order_state(
    mocker, order_state, expected_result
):
    """Orders that aren't fulfilled should be left alone."""

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment(state=order_state)

    assert process_stripe_refund_updated(_configure_refund_event()) is expected_result

    order.refresh_from_db()
    assert order.state == order_state
    assert not order.transactions.filter(
        transaction_type=TRANSACTION_TYPE_REFUND
    ).exists()
    downgrade_task_mock.assert_not_called()


@pytest.mark.parametrize(
    ("payment_intent_id", "payment_record_id"),
    [
        (None, None),
        ("pi_nomatchingorder", None),
        (None, "pr_test_nomatchingorder"),
    ],
)
def test_process_stripe_refund_updated_no_order(
    mocker, payment_intent_id, payment_record_id
):
    """The refund should fail if there's no order for it."""

    downgrade_task_mock = mocker.patch(
        "ecommerce.tasks.perform_downgrade_from_order.delay"
    )
    order = _create_stripe_order_with_payment()

    assert (
        process_stripe_refund_updated(
            _configure_refund_event(
                payment_intent_id=payment_intent_id,
                payment_record_id=payment_record_id,
            )
        )
        is False
    )

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    downgrade_task_mock.assert_not_called()


def test_process_stripe_refund_updated_links_event_log(mocker):
    """The logged event should be linked to the refunded order."""

    mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    order = _create_stripe_order_with_payment()
    event = _configure_refund_event()
    log_stripe_event(event)

    process_stripe_refund_updated(event)

    assert StripeEventLog.objects.get(event_id=event.id).related_order == order


def test_process_stripe_refund_updated_wrong_event_type():
    """Non-refund events should be rejected."""

    with pytest.raises(ValueError):  # noqa: PT011
        process_stripe_refund_updated(
            _configure_refund_event(STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED)
        )


@pytest.mark.parametrize(
    "item_b2b_only",
    [
        "b2b_only",
        False,
    ],
)
@pytest.mark.parametrize(
    "user_in_contract",
    [
        "user_in_contract",
        False,
    ],
)
@pytest.mark.parametrize(
    "b2b_line",
    [
        "b2b_line",
        False,
    ],
)
def test_generate_checkout_payload_b2b_optional_run(
    bootstrapped_verified_program, item_b2b_only, user_in_contract, b2b_line
):
    """
    Test that we get proper validation if the basket contains B2B-adjacent items.

    The purchasable item can be either B2B-only or not. If it's B2B-only,
    we need to make sure the basket is OK for B2B purchasing.

    The line items can be attached to a contract. If they are, the basket
    needs to be checked for the appropriate discount. (The B2B process will
    add these, so this is checking that someone isn't trying to get around
    that.)

    If no lines have contracts, and no items are B2B only, then it's not B2B
    so even if the items _have_ contracts, these will be public enrollments
    so no further checking.

    This does not apply any discounts so it can check to make sure things
    fail as expected.
    """

    from b2b.models import ContractProgramItem  # noqa: PLC0415

    (prog, *_, run, run_prod) = bootstrapped_verified_program

    # Set these to $0 to avoid payment processing
    with reversion.create_revision():
        run_prod.price = 0
        run_prod.save()

    contract = ContractPageFactory.create(
        membership_type=CONTRACT_MEMBERSHIP_CODE, max_learners=1
    )

    user = UserFactory.create()
    if user_in_contract:
        user.b2b_contracts.add(contract)

    run.b2b_contracts.add(contract)
    cpi = ContractProgramItem(contract=contract, program=prog, sort_order=0)
    cpi.save(skip_run_creation=True)

    if item_b2b_only:
        run.b2b_only = True
        run.save()

    basket = create_basket(user, [run_prod])

    if b2b_line:
        basket.basket_items.update(b2b_contract=contract)

    request = authed_request(user)

    result = generate_checkout_payload(request)

    if (b2b_line or item_b2b_only) and not user_in_contract:
        assert "error" in result
    else:
        assert "error" not in result


@pytest.mark.parametrize("raise_compliance_data_errors", [False, True])
def test_generate_checkout_payload_compliance_data_error(
    mocker, user, products, raise_compliance_data_errors
):
    """
    Profile data the export compliance check can't use comes back as a
    profile_incomplete payload naming the fields (for the cart), or is raised
    (for callers whose errors the API exception handler turns into CS_701).
    """
    create_basket(user, products)
    mocker.patch(
        "ecommerce.models.Basket.has_user_blocked_products",
        side_effect=ExportComplianceDataError(user, ["last_name"]),
    )
    request = authed_request(user)

    if raise_compliance_data_errors:
        with pytest.raises(ExportComplianceDataError):
            generate_checkout_payload(request, raise_compliance_data_errors=True)
    else:
        assert generate_checkout_payload(request) == {
            "profile_incomplete": True,
            "error": USER_MSG_TYPE_PROFILE_INCOMPLETE,
            "missing_fields": ["last_name"],
            "reason_code": "CS_701",
        }
    assert not PendingOrder.objects.filter(purchaser=user).exists()


@pytest.mark.parametrize("get_url", [get_checkout_success_url, get_checkout_cancel_url])
def test_get_checkout_return_url_cybersource(settings, get_url):
    """
    CyberSource keeps returning to the callback route on this app's host, with
    no reference number, even for a checkout started from Learn.
    """

    settings.SITE_BASE_URL = "https://mitxonline.example.com"
    settings.MIT_LEARN_API_BASE_URL = "https://api.learn.example.com"

    assert get_url(
        MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
        "mitxonline-test-1",
        return_to_learn=True,
    ) == urljoin(settings.SITE_BASE_URL, reverse("checkout-result-callback"))


@pytest.mark.parametrize(
    ("get_url", "route", "path_part"),
    [
        (get_checkout_success_url, "checkout-result-success", "success"),
        (get_checkout_cancel_url, "checkout-result-cancel", "cancel"),
    ],
)
def test_get_checkout_return_url_stripe(settings, get_url, route, path_part):
    """Stripe return URLs have the order reference number built in."""

    settings.SITE_BASE_URL = "https://mitxonline.example.com"
    reference_number = "mitxonline-test-1"

    url, _, query = get_url(MITOL_PAYMENT_GATEWAY_STRIPE, reference_number).partition(
        "?"
    )

    assert url == urljoin(
        settings.SITE_BASE_URL,
        reverse(route, kwargs={"reference_number": reference_number}),
    )
    assert url.endswith(f"/checkout/result/{path_part}/{reference_number}/")
    # Only the cancel URL is signed, since only it changes anything.
    params = parse_qs(query)
    tokens = params.get("token", [])
    if path_part == "cancel":
        assert len(tokens) == 1
        assert is_checkout_cancel_signed(reference_number, tokens[0])
    else:
        assert tokens == []
    assert "return" not in params


@pytest.mark.parametrize(
    ("learn_api_base_url", "expected_base_url", "expected_return"),
    [
        (
            "https://api.learn.example.com/",
            "https://api.learn.example.com/mitxonline",
            ["learn"],
        ),
        # Unset, the checkout returns like one from this app's own cart.
        ("", "https://mitxonline.example.com", []),
    ],
)
@pytest.mark.parametrize("path_part", ["success", "cancel"])
def test_get_checkout_return_url_stripe_for_learn(
    settings, learn_api_base_url, expected_base_url, expected_return, path_part
):
    """
    A checkout started from Learn's cart returns through this app's prefix on
    Learn's API host, with both return URLs marked as Learn's. Without that
    host it returns to this app's host, unmarked.
    """

    settings.SITE_BASE_URL = "https://mitxonline.example.com"
    settings.MIT_LEARN_API_BASE_URL = learn_api_base_url
    reference_number = "mitxonline-test-1"
    get_url = (
        get_checkout_success_url if path_part == "success" else get_checkout_cancel_url
    )

    url, _, query = get_url(
        MITOL_PAYMENT_GATEWAY_STRIPE, reference_number, return_to_learn=True
    ).partition("?")

    assert url == f"{expected_base_url}/checkout/result/{path_part}/{reference_number}/"
    params = parse_qs(query)
    assert params.pop("return", []) == expected_return
    if path_part == "cancel":
        assert is_checkout_cancel_signed(reference_number, params.pop("token")[0])
    assert params == {}


@pytest.mark.parametrize(
    ("token_reference", "expected"),
    [("mitxonline-test-1", True), ("mitxonline-test-2", False), (None, False)],
)
def test_is_checkout_cancel_signed(token_reference, expected):
    """A cancel token is only valid for the order it was signed for."""

    token = sign_checkout_cancel(token_reference) if token_reference else None

    assert is_checkout_cancel_signed("mitxonline-test-1", token) is expected
    assert is_checkout_cancel_signed("mitxonline-test-1", "forged:token") is False


@pytest.mark.parametrize("get_url", [get_checkout_success_url, get_checkout_cancel_url])
def test_get_checkout_return_url_stripe_requires_reference(get_url):
    """Stripe return URLs can't be built without a reference number."""

    with pytest.raises(ValidationError):
        get_url(MITOL_PAYMENT_GATEWAY_STRIPE)


@pytest.mark.parametrize("get_url", [get_checkout_success_url, get_checkout_cancel_url])
def test_get_checkout_return_url_unknown_gateway(get_url):
    """An unmapped gateway raises a ValidationError."""

    with pytest.raises(ValidationError):
        get_url("not-a-gateway", "mitxonline-test-1")


@pytest.mark.parametrize(
    ("gateway_type", "expect_reference"),
    [
        (MITOL_PAYMENT_GATEWAY_STRIPE, True),
        (MITOL_PAYMENT_GATEWAY_CYBERSOURCE, False),
    ],
)
def test_generate_checkout_payload_return_urls(
    mocker, user, products, gateway_type, expect_reference
):
    """Stripe gets return URLs with the order's reference number; CyberSource doesn't."""

    create_basket(user, products)
    mock_start_payment = mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value={"payload": mocker.MagicMock()},
    )
    # Stripe logs the CheckoutSession as a transaction; that's not under test.
    mocker.patch("ecommerce.models.Order.get_object_flow")

    generate_checkout_payload(authed_request(user), gateway_type=gateway_type)

    order = PendingOrder.objects.get(purchaser=user)
    success_url, cancel_url = mock_start_payment.call_args.args[2:4]

    if expect_reference:
        assert success_url.endswith(
            f"/checkout/result/success/{order.reference_number}/"
        )
        assert cancel_url.partition("?")[0].endswith(
            f"/checkout/result/cancel/{order.reference_number}/"
        )
    else:
        assert success_url.endswith(reverse("checkout-result-callback"))
        assert cancel_url.endswith(reverse("checkout-result-callback"))


@pytest.mark.parametrize(
    ("gateway_type", "enabled", "retry_fails", "expect_retry"),
    [
        (MITOL_PAYMENT_GATEWAY_STRIPE, True, False, True),
        (MITOL_PAYMENT_GATEWAY_STRIPE, True, True, True),
        (MITOL_PAYMENT_GATEWAY_STRIPE, False, False, False),
        (MITOL_PAYMENT_GATEWAY_CYBERSOURCE, True, False, False),
    ],
)
def test_generate_checkout_payload_retries_without_payment_method_types(  # noqa: PLR0913
    mocker, settings, user, products, gateway_type, enabled, retry_fails, expect_retry
):
    """
    If Stripe rejects the session, checkout should try once more without the
    default payment method types, so a bad default doesn't stop learners paying.
    """

    settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES = enabled
    rejection = InvalidRequestError("Invalid allowed_payment_method_types", None)
    session = mocker.MagicMock()
    mock_start_payment = mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        side_effect=[
            rejection,
            rejection if retry_fails else {"payload": session},
        ],
    )
    # Stripe logs the CheckoutSession as a transaction; that's not under test.
    mocker.patch("ecommerce.models.Order.get_object_flow")
    create_basket(user, products)
    request = authed_request(user)

    if expect_retry and not retry_fails:
        result = generate_checkout_payload(request, gateway_type=gateway_type)
        assert result["payload"] is session
    else:
        with pytest.raises(InvalidRequestError):
            generate_checkout_payload(request, gateway_type=gateway_type)

    assert mock_start_payment.call_count == (2 if expect_retry else 1)
    first, last = (
        mock_start_payment.call_args_list[0],
        mock_start_payment.call_args_list[-1],
    )
    assert "payment_method_types" not in first.kwargs
    if expect_retry:
        assert last.args == first.args
        assert last.kwargs["payment_method_types"] == []
        assert last.kwargs["merchant_fields"] == first.kwargs["merchant_fields"]


def _create_stripe_order(user, product):
    """Create a pending Stripe order for the product."""

    return LineFactory.create(
        product_version=Version.objects.get_for_object(product).first(),
        order__purchaser=user,
        order__state=OrderStatus.PENDING,
        order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
    ).order


def _create_stripe_checkout_order(user, product, session_id="cs_test_open"):
    """Create a pending Stripe order for the product, with its CheckoutSession logged."""

    order = _create_stripe_order(user, product)
    TransactionFactory.create(
        order=order,
        transaction_id=session_id,
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
        data={"object": STRIPE_OBJECT_CHECKOUT_SESSION, "id": session_id},
    )
    return order


@pytest.mark.parametrize(
    ("session_status", "action_reason", "cancel_reason", "expected", "cancelled"),
    [
        # Expired: the call goes through
        (None, None, "", True, True),
        # Refused: the session already expired
        (
            STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
            None,
            STRIPE_CANCEL_REASON_EXPIRED_UNPAID,
            True,
            True,
        ),
        # Refused: the payment was cancelled
        (STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED, None, "abandoned", True, True),
        # Refused: the payment failed and needs a new payment method
        (
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD,
            "",
            True,
            True,
        ),
        # Refused: the payment went through or is still in flight
        (STRIPE_OVERALL_CHECKOUT_STATUS_PAID, None, "", False, False),
        (STRIPE_OVERALL_CHECKOUT_STATUS_PENDING, None, "", False, False),
        (
            STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
            STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_ACTION,
            "",
            False,
            False,
        ),
    ],
)
def test_expire_stripe_checkout_session(  # noqa: PLR0913
    mocker,
    user,
    products,
    session_status,
    action_reason,
    cancel_reason,
    expected,
    cancelled,
):
    """
    The order's CheckoutSession is expired. If Stripe refuses, the session's
    payment is checked, and only one that can't succeed counts as expired.
    The order is cancelled once its session is expired, without waiting for
    the webhook.
    """

    mock_client = mocker.patch("ecommerce.api._get_stripe_checkout_session_v1")()
    mock_status = mocker.patch(
        "ecommerce.api.process_stripe_checkout_session_status",
        return_value={
            "status": session_status,
            "action_reason": action_reason,
            "cancel_reason": cancel_reason,
        },
    )
    if session_status:
        mock_client.expire.side_effect = InvalidRequestError("not open", None)
    order = _create_stripe_checkout_order(user, products[0])

    assert expire_stripe_checkout_session(order) is expected

    mock_client.expire.assert_called_once_with("cs_test_open")
    if session_status:
        mock_status.assert_called_once_with("cs_test_open")
    else:
        mock_status.assert_not_called()
    order.refresh_from_db()
    assert order.state == (OrderStatus.CANCELED if cancelled else OrderStatus.PENDING)


@pytest.mark.parametrize(
    "state", [OrderStatus.FULFILLED, OrderStatus.CANCELED, OrderStatus.ERRORED]
)
def test_expire_stripe_checkout_session_keeps_moved_order(
    mocker, user, products, state
):
    """An order that left pending meanwhile keeps its state when its session expires."""

    mocker.patch("ecommerce.api._get_stripe_checkout_session_v1")
    order = _create_stripe_checkout_order(user, products[0])
    Order.objects.filter(pk=order.pk).update(state=state)

    assert expire_stripe_checkout_session(order) is True

    order.refresh_from_db()
    assert order.state == state


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [(STRIPE_ERROR_CODE_RESOURCE_MISSING, True), ("parameter_invalid", None)],
)
def test_expire_stripe_checkout_session_missing_in_stripe(
    mocker, user, products, error_code, expected
):
    """
    A session Stripe has no record of can't be paid, so it doesn't block
    checkout; any other refusal to look it up still raises.
    """

    mock_client = mocker.patch("ecommerce.api._get_stripe_checkout_session_v1")()
    mock_client.expire.side_effect = InvalidRequestError("No such session", None)
    mock_client.retrieve.side_effect = InvalidRequestError(
        "No such session", None, code=error_code
    )
    order = _create_stripe_checkout_order(user, products[0])

    if expected is None:
        with pytest.raises(InvalidRequestError):
            expire_stripe_checkout_session(order)
    else:
        assert expire_stripe_checkout_session(order) is expected

    # No webhook will come for a session Stripe doesn't have.
    order.refresh_from_db()
    assert order.state == (
        OrderStatus.PENDING if expected is None else OrderStatus.CANCELED
    )


def test_expire_stripe_checkout_session_no_session(mocker, user):
    """An order with no CheckoutSession logged has nothing to expire."""

    mock_get_client = mocker.patch("ecommerce.api._get_stripe_checkout_session_v1")
    order = OrderFactory.create(
        purchaser=user, gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    assert expire_stripe_checkout_session(order) is True
    mock_get_client.assert_not_called()


PAYMENT_IN_PROGRESS = {
    "payment_in_progress": True,
    "error": USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
}


@pytest.mark.parametrize(
    ("already_paid", "same_product", "refused"),
    [
        (False, True, False),
        (True, True, True),
        (True, False, False),
    ],
)
def test_supersede_open_stripe_checkouts(  # noqa: PLR0913
    mocker, user, products, already_paid, same_product, refused
):
    """
    Earlier in-flight Stripe orders have their sessions expired, however old
    they are. Checkout is only refused when one of them is already paid for
    something in the new order.
    """

    mock_expire = mocker.patch(
        "ecommerce.api.expire_stripe_checkout_session", return_value=not already_paid
    )
    order = _create_stripe_checkout_order(
        user, products[0] if same_product else products[1]
    )
    # A delayed webhook can leave a paid order pending past a session's lifetime.
    Order.objects.filter(pk=order.pk).update(
        created_on=now_in_utc() - timedelta(days=3)
    )

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) == (
        {**PAYMENT_IN_PROGRESS, "order": order, "order_id": order.id}
        if refused
        else None
    )
    mock_expire.assert_called_once_with(order)


def test_supersede_open_stripe_checkouts_skips_other_orders(mocker, user, products):
    """
    The new order, and orders that aren't pending Stripe checkouts for this
    user, are left alone.
    """

    mock_expire = mocker.patch("ecommerce.api.expire_stripe_checkout_session")

    _create_stripe_checkout_order(UserFactory.create(), products[0])
    OrderFactory.create(
        purchaser=user,
        state=OrderStatus.PENDING,
        gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    )
    OrderFactory.create(
        purchaser=user,
        state=OrderStatus.CANCELED,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
    )

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) is None
    mock_expire.assert_not_called()


def test_supersede_open_stripe_checkouts_session_still_opening(mocker, user, products):
    """
    An earlier order whose session another checkout is still opening is
    cancelled, so that checkout refuses its page once it logs the session.
    """

    mock_expire = mocker.patch("ecommerce.api.expire_stripe_checkout_session")
    opening_order = _create_stripe_order(user, products[0])

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) is None

    opening_order.refresh_from_db()
    assert opening_order.state == OrderStatus.CANCELED
    mock_expire.assert_not_called()


def test_supersede_open_stripe_checkouts_skips_free_orders(mocker, user, products):
    """
    A free order is only pending while it's being fulfilled, and never opens a
    payment page, so it isn't cancelled.
    """

    mock_expire = mocker.patch("ecommerce.api.expire_stripe_checkout_session")
    free_order = _create_stripe_order(user, products[0])
    Order.objects.filter(pk=free_order.pk).update(total_price_paid=0)

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) is None

    free_order.refresh_from_db()
    assert free_order.state == OrderStatus.PENDING
    mock_expire.assert_not_called()


def test_supersede_open_stripe_checkouts_leaves_newer_orders(mocker, user, products):
    """
    A newer order isn't superseded, so two checkouts at once don't cancel each
    other.
    """

    mock_expire = mocker.patch("ecommerce.api.expire_stripe_checkout_session")
    order = _create_stripe_order(user, products[0])
    newer_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(order) is None

    newer_order.refresh_from_db()
    assert newer_order.state == OrderStatus.PENDING
    mock_expire.assert_not_called()


def test_supersede_open_stripe_checkouts_fulfilled_before_lock(mocker, user, products):
    """
    An earlier order a webhook fulfils after it was read, but before it's
    locked, refuses checkout rather than being skipped.
    """

    earlier_order = _create_stripe_order(user, products[0])
    new_order = _create_stripe_order(user, products[0])

    def _lock_sees_fulfilled(order):
        # The webhook fulfils the order just before it's locked.
        Order.objects.filter(pk=earlier_order.pk).update(state=OrderStatus.FULFILLED)
        return _cancel_if_no_stripe_session(order)

    mocker.patch(
        "ecommerce.api._cancel_if_no_stripe_session", side_effect=_lock_sees_fulfilled
    )

    payload = supersede_open_stripe_checkouts(new_order)

    assert payload == {
        **PAYMENT_IN_PROGRESS,
        "order": earlier_order,
        "order_id": earlier_order.id,
    }
    # The Learn redirect reports this state, so it has to be the current one.
    assert payload["order"].state == OrderStatus.FULFILLED


def test_supersede_open_stripe_checkouts_stripe_error(mocker, user, products):
    """
    If Stripe can't confirm an earlier session can't be paid, checkout is
    refused with an error the learner can retry.
    """

    mock_expire = mocker.patch(
        "ecommerce.api.expire_stripe_checkout_session",
        side_effect=APIConnectionError("Stripe is down"),
    )
    mock_log = mocker.patch("ecommerce.api.log")
    order = _create_stripe_checkout_order(user, products[1])

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) == {
        "checkout_unavailable": True,
        "error": USER_MSG_TYPE_PAYMENT_ERROR,
    }
    mock_expire.assert_called_once_with(order)
    mock_log.exception.assert_called_once()


def test_supersede_open_stripe_checkouts_paid_beats_stripe_error(
    mocker, user, products
):
    """
    An earlier order already being paid is reported even if Stripe errors on
    another one, so the learner isn't told to retry a payment that went through.
    """

    paid_order = _create_stripe_checkout_order(user, products[0])
    erroring_order = _create_stripe_checkout_order(
        user, products[1], session_id="cs_test_other"
    )
    mock_expire = mocker.patch(
        "ecommerce.api.expire_stripe_checkout_session",
        side_effect=[False, APIConnectionError("Stripe is down")],
    )

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order) == {
        **PAYMENT_IN_PROGRESS,
        "order": paid_order,
        "order_id": paid_order.id,
    }
    assert mock_expire.call_args_list == [
        mocker.call(paid_order),
        mocker.call(erroring_order),
    ]


@pytest.mark.parametrize(
    ("fulfilled_after_start", "same_product", "refused"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_supersede_open_stripe_checkouts_fulfilled_since_start(
    user, products, fulfilled_after_start, same_product, refused
):
    """
    An order for the same thing fulfilled after this checkout started (e.g. by
    a webhook racing it) refuses checkout; one fulfilled before it was already
    covered by the checkout's duplicate checks.
    """

    fulfilled_order = _create_stripe_order(
        user, products[0] if same_product else products[1]
    )
    Order.objects.filter(pk=fulfilled_order.pk).update(
        state=OrderStatus.FULFILLED,
        updated_on=now_in_utc()
        + timedelta(seconds=1 if fulfilled_after_start else -60),
    )

    new_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(new_order, since=now_in_utc()) == (
        {
            **PAYMENT_IN_PROGRESS,
            "order": fulfilled_order,
            "order_id": fulfilled_order.id,
        }
        if refused
        else None
    )


@pytest.mark.parametrize("supersede_error", [None, PAYMENT_IN_PROGRESS])
def test_generate_checkout_payload_supersedes_checkouts(
    mocker, user, products, supersede_error
):
    """
    Checkout supersedes earlier checkouts before starting the payment, and
    cancels the new order if that returns an error.
    """

    create_basket(user, products)
    mock_supersede = mocker.patch(
        "ecommerce.api.supersede_open_stripe_checkouts", return_value=supersede_error
    )
    mock_start_payment = mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value={
            "payload": mocker.Mock(
                to_dict=mocker.Mock(
                    return_value={
                        "object": STRIPE_OBJECT_CHECKOUT_SESSION,
                        "id": "cs_new",
                    }
                )
            )
        },
    )

    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    order = Order.objects.get(purchaser=user)
    mock_supersede.assert_called_once_with(order, since=mocker.ANY)
    if supersede_error:
        assert payload == supersede_error
        assert order.state == OrderStatus.CANCELED
        mock_start_payment.assert_not_called()
    else:
        assert order.state == OrderStatus.PENDING
        mock_start_payment.assert_called_once()


def test_generate_checkout_payload_cancelled_during_start_payment(
    mocker, user, products
):
    """
    An order staff cancel while Stripe opens its session has that session
    expired once it's logged, and its payment page isn't handed out.
    """

    create_basket(user, products)
    mocker.patch("ecommerce.api.supersede_open_stripe_checkouts", return_value=None)
    mock_expire = mocker.patch("ecommerce.api.expire_cancelled_stripe_checkout.delay")

    def _start_payment(*args, **kwargs):
        Order.objects.filter(purchaser=user).update(state=OrderStatus.CANCELED)
        return {
            "payload": mocker.Mock(
                to_dict=mocker.Mock(
                    return_value={
                        "object": STRIPE_OBJECT_CHECKOUT_SESSION,
                        "id": "cs_new",
                    }
                )
            )
        }

    mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment", side_effect=_start_payment
    )

    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    order = Order.objects.get(purchaser=user)
    assert payload == {
        "order_cancelled": True,
        "error": USER_MSG_TYPE_PAYMENT_ERROR,
    }
    assert order.transactions.filter(
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION
    ).exists()
    mock_expire.assert_called_once_with(order.id)


def _stripe_session_payload(mocker, session_id):
    """Return what start_payment returns for a Stripe CheckoutSession."""

    return {
        "payload": mocker.Mock(
            to_dict=mocker.Mock(
                return_value={
                    "object": STRIPE_OBJECT_CHECKOUT_SESSION,
                    "id": session_id,
                }
            )
        )
    }


def test_generate_checkout_payload_superseded_while_opening(mocker, user, products):
    """
    A newer checkout that supersedes this one while Stripe opens its session
    cancels the order, so this checkout expires the session once it's logged
    and doesn't hand out the page.
    """

    create_basket(user, products[:1])
    mock_expire_later = mocker.patch(
        "ecommerce.api.expire_cancelled_stripe_checkout.delay"
    )
    mock_expire_now = mocker.patch("ecommerce.api.expire_stripe_checkout_session")

    def _start_payment(*args, **kwargs):
        # The newer checkout runs while this one waits on Stripe.
        newer_order = _create_stripe_order(user, products[0])
        assert supersede_open_stripe_checkouts(newer_order) is None
        return _stripe_session_payload(mocker, "cs_first")

    mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment", side_effect=_start_payment
    )

    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    first_order = Order.objects.filter(purchaser=user).order_by("id").first()
    assert payload == {
        "order_cancelled": True,
        "error": USER_MSG_TYPE_PAYMENT_ERROR,
    }
    assert first_order.state == OrderStatus.CANCELED
    mock_expire_now.assert_not_called()
    mock_expire_later.assert_called_once_with(first_order.id)


def test_generate_checkout_payload_superseded_after_opening(mocker, user, products):
    """
    A newer checkout that runs once this one has logged its session expires
    that session through Stripe instead of cancelling the order.
    """

    create_basket(user, products[:1])
    mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value=_stripe_session_payload(mocker, "cs_first"),
    )
    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )
    first_order = Order.objects.get(purchaser=user)
    assert "payload" in payload

    mock_expire = mocker.patch(
        "ecommerce.api.expire_stripe_checkout_session", return_value=True
    )
    newer_order = _create_stripe_order(user, products[0])

    assert supersede_open_stripe_checkouts(newer_order) is None
    mock_expire.assert_called_once_with(first_order)
    first_order.refresh_from_db()
    assert first_order.state == OrderStatus.PENDING


def test_generate_checkout_payload_free_skips_supersede(mocker, user):
    """A free checkout opens no payment page, so it leaves open ones alone."""

    with reversion.create_revision():
        product = ProductFactory.create(price=0)
    create_basket(user, [product])
    mock_supersede = mocker.patch("ecommerce.api.supersede_open_stripe_checkouts")
    mock_start_payment = mocker.patch("ecommerce.api.PaymentGateway.start_payment")
    mocker.patch("ecommerce.api.fulfill_completed_order")

    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    assert payload["no_checkout"] is True
    mock_supersede.assert_not_called()
    mock_start_payment.assert_not_called()


def test_generate_checkout_payload_cybersource_skips_supersede(mocker, user, products):
    """A CyberSource checkout doesn't touch the learner's Stripe checkouts."""

    create_basket(user, products)
    mock_supersede = mocker.patch("ecommerce.api.supersede_open_stripe_checkouts")
    mock_start_payment = mocker.patch("ecommerce.api.PaymentGateway.start_payment")

    payload = generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE
    )

    assert payload == mock_start_payment.return_value
    mock_supersede.assert_not_called()


@pytest.mark.parametrize(
    ("order_total", "discount", "holds_program", "program_entitled", "restored"),
    [
        (10, None, False, False, True),  # bought the run
        (0, "code", False, False, True),  # bought it with a 100%-off code
        (0, "program", True, False, True),  # free with a program the learner holds
        (0, "program", False, True, True),  # free with a program, caller checked it
        (0, "program", False, False, False),  # free with a program that was refunded
    ],
)
def test_restore_paid_course_run_enrollment_payment(  # noqa: PLR0913
    mocker, user, order_total, discount, holds_program, program_entitled, restored
):
    """An order that came free with a program only counts while the program is paid for"""
    run = CourseRunFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user, run=run, enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE
    )
    order = OrderFactory.create(
        purchaser=user, state=OrderStatus.FULFILLED, total_price_paid=order_total
    )
    PaidCourseRun.objects.create(user=user, course_run=run, order=order)
    if discount:
        DiscountRedemptionFactory.create(
            redeemed_by=user,
            redeemed_order=order,
            redeemed_discount=(
                InternalDiscountFactory
                if discount == "program"
                else UnlimitedUseDiscountFactory
            ).create(amount=100, discount_type=DISCOUNT_TYPE_PERCENT_OFF),
        )
    if holds_program:
        program = ProgramFactory.create()
        program.add_requirement(run.course)
        PaidProgram.objects.create(
            user=user,
            program=program,
            order=OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED),
        )
    mocker.patch(
        "courses.models.CourseRun.is_upgradable",
        new_callable=mocker.PropertyMock,
        return_value=True,
    )
    mock_enroll = mocker.patch(
        "ecommerce.api.create_run_enrollments", return_value=([enrollment], True)
    )

    result = restore_paid_course_run_enrollment(
        user, run, program_entitled=program_entitled
    )

    assert (result == enrollment) is restored
    assert mock_enroll.called is restored


@pytest.mark.parametrize("case", ["already_verified", "not_upgradable"])
def test_restore_paid_course_run_enrollment_no_reenroll(mocker, user, case):
    """
    An enrollment that's already verified is returned without re-enrolling, and
    a run past its upgrade deadline isn't restored.
    """
    run = CourseRunFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE
        if case == "already_verified"
        else EDX_ENROLLMENT_AUDIT_MODE,
    )
    PaidCourseRun.objects.create(
        user=user,
        course_run=run,
        order=OrderFactory.create(purchaser=user, state=OrderStatus.FULFILLED),
    )
    mocker.patch(
        "courses.models.CourseRun.is_upgradable",
        new_callable=mocker.PropertyMock,
        return_value=case != "not_upgradable",
    )
    mock_enroll = mocker.patch("ecommerce.api.create_run_enrollments")

    result = restore_paid_course_run_enrollment(user, run)

    assert result == (enrollment if case == "already_verified" else None)
    mock_enroll.assert_not_called()


@pytest.mark.parametrize("edx_enrolled", [True, False])
def test_restore_paid_course_run_enrollment_resets_edx_retries(
    mocker, user, edx_enrolled
):
    """A restore whose edX call fails gets a fresh repair retry budget"""
    run = CourseRunFactory.create()
    enrollment = CourseRunEnrollmentFactory.create(
        user=user,
        run=run,
        enrollment_mode=EDX_ENROLLMENT_AUDIT_MODE,
        edx_enrolled=edx_enrolled,
        edx_enrollment_retry_count=5,
    )
    PaidCourseRun.objects.create(
        user=user,
        course_run=run,
        order=OrderFactory.create(
            purchaser=user, state=OrderStatus.FULFILLED, total_price_paid=10
        ),
    )
    mocker.patch(
        "courses.models.CourseRun.is_upgradable",
        new_callable=mocker.PropertyMock,
        return_value=True,
    )
    mocker.patch(
        "ecommerce.api.create_run_enrollments", return_value=([enrollment], True)
    )

    restore_paid_course_run_enrollment(user, run)

    enrollment.refresh_from_db()
    assert enrollment.edx_enrollment_retry_count == (5 if edx_enrolled else 0)


def _stripe_refund_response(status="succeeded", **overrides):
    """A ProcessorResponse like the one StripePaymentGateway.perform_refund returns."""

    refund = stripe_refund()
    refund.status = status
    refund.amount = 1000
    state = {
        "succeeded": ProcessorResponse.STATE_ACCEPTED,
        "pending": ProcessorResponse.STATE_PENDING,
        "requires_action": ProcessorResponse.STATE_PENDING,
        "canceled": ProcessorResponse.STATE_CANCELLED,
        "failed": ProcessorResponse.STATE_ERROR,
    }[status]

    return ProcessorResponse(
        state=state,
        message=f"Stripe refund {refund.id} status: {status}",
        response_code=status,
        transaction_id=refund.id,
        response_data=refund.to_dict(for_json=True),
        **overrides,
    )


@pytest.fixture
def stripe_refund_gateway(mocker):
    """Mock the Stripe client call; returns the mock for PaymentGateway.start_refund."""

    mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    return mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.start_refund",
        return_value=_stripe_refund_response("succeeded"),
    )


@pytest.mark.parametrize("data_shape", ["event", "session", "session_expanded"])
def test_refund_order_stripe_succeeded(
    settings,
    stripe_refund_gateway,
    data_shape,
    django_capture_on_commit_callbacks,
    mocker,
):
    """A succeeded Stripe refund is recorded now; the order's gateway is used, not the default."""

    settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY = MITOL_PAYMENT_GATEWAY_CYBERSOURCE
    downgrade_mock = mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    order = _create_stripe_order_with_payment(data_shape=data_shape)

    with django_capture_on_commit_callbacks(execute=True):
        result = refund_order(
            order_id=order.id, refund_reason="Learner asked", unenroll=True
        )

    assert result == (True, "")
    assert stripe_refund_gateway.call_args.args[0] == MITOL_PAYMENT_GATEWAY_STRIPE
    refund_request = stripe_refund_gateway.call_args.args[1]
    assert refund_request.transaction_id == STRIPE_TEST_PAYMENT_INTENT_ID
    assert refund_request.refund_amount == Decimal("10.00")
    # Our free-text reason is not passed to Stripe as its refund reason.
    assert "refund_reason" not in stripe_refund_gateway.call_args.kwargs

    order.refresh_from_db()
    assert order.state == OrderStatus.REFUNDED
    refund_transaction = order.transactions.get(
        transaction_type=TRANSACTION_TYPE_REFUND
    )
    assert refund_transaction.transaction_id == "re_1Nispe2eZvKYlo2Cd31jOCgZ"
    assert refund_transaction.amount == Decimal("10.00")
    assert refund_transaction.reason == "Learner asked"
    assert refund_transaction.data["object"] == "refund"
    downgrade_mock.assert_called_once_with(order.id)


@pytest.mark.parametrize("status", ["pending", "requires_action"])
def test_refund_order_stripe_pending(stripe_refund_gateway, status):
    """A refund Stripe hasn't finished isn't recorded; the webhook does that."""

    stripe_refund_gateway.return_value = _stripe_refund_response(status)
    order = _create_stripe_order_with_payment()

    assert refund_order(order_id=order.id, unenroll=True) == (
        True,
        STRIPE_REFUND_PENDING_MESSAGE,
    )

    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED
    assert not order.transactions.filter(
        transaction_type=TRANSACTION_TYPE_REFUND
    ).exists()


@pytest.mark.parametrize("status", ["failed", "canceled"])
def test_refund_order_stripe_unsuccessful(stripe_refund_gateway, status):
    """Failed or canceled Stripe refunds return a failure and change nothing."""

    stripe_refund_gateway.return_value = _stripe_refund_response(status)
    order = _create_stripe_order_with_payment()

    success, message = refund_order(order_id=order.id)

    assert success is False
    assert "was not successful" in message
    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED


@pytest.mark.parametrize(
    "error",
    [
        InvalidRequestError(
            "Charge ch_123 has already been refunded.", param="payment_intent"
        ),
        APIConnectionError("no connection"),
    ],
)
def test_refund_order_stripe_api_error(stripe_refund_gateway, error):
    """Stripe errors (including an already-refunded PaymentIntent) return a failure."""

    stripe_refund_gateway.side_effect = error
    order = _create_stripe_order_with_payment()

    success, message = refund_order(order_id=order.id)

    assert success is False
    assert str(error) in message
    order.refresh_from_db()
    assert order.state == OrderStatus.FULFILLED


def test_refund_order_stripe_no_payment_intent(stripe_refund_gateway):
    """Orders with no PaymentIntent can't be refunded through the gateway."""

    order = _create_stripe_order_with_payment(payment_intent_id=None)

    success, message = refund_order(order_id=order.id)

    assert success is False
    assert "no Stripe PaymentIntent" in message
    stripe_refund_gateway.assert_not_called()


@pytest.mark.parametrize(
    ("refund_amount", "allowed"),
    [(None, True), (10.0, True), ("10.00", True), (5.0, False), (11, False)],
)
def test_refund_order_stripe_amount(stripe_refund_gateway, refund_amount, allowed):
    """Only a refund of the full order total is allowed for Stripe orders."""

    order = _create_stripe_order_with_payment()

    success, message = refund_order(order_id=order.id, refund_amount=refund_amount)

    assert success is allowed
    if not allowed:
        assert "only a full refund" in message
        stripe_refund_gateway.assert_not_called()


@pytest.mark.parametrize("webhook_first", [True, False])
def test_refund_order_stripe_webhook_race(
    mocker,
    stripe_refund_gateway,
    webhook_first,
    django_capture_on_commit_callbacks,
):
    """
    refund_order and process_stripe_refund_updated recording the same refund,
    in either order, makes one refund transaction and one downgrade.
    """

    downgrade_mock = mocker.patch("ecommerce.tasks.perform_downgrade_from_order.delay")
    order = _create_stripe_order_with_payment()
    event = _configure_refund_event()

    def run_webhook():
        process_stripe_refund_updated(event)

    def webhook_lands_during_refund(*_args, **_kwargs):
        run_webhook()
        return _stripe_refund_response("succeeded")

    with django_capture_on_commit_callbacks(execute=True):
        if webhook_first:
            # The webhook lands while refund_order waits on Stripe.
            stripe_refund_gateway.side_effect = webhook_lands_during_refund
            result = refund_order(order_id=order.id, unenroll=True)
        else:
            result = refund_order(order_id=order.id, unenroll=True)
            run_webhook()

    assert result == (True, "")
    order.refresh_from_db()
    assert order.state == OrderStatus.REFUNDED
    assert (
        order.transactions.filter(transaction_type=TRANSACTION_TYPE_REFUND).count() == 1
    )
    downgrade_mock.assert_called_once_with(order.id)


@pytest.mark.parametrize("data_shape", ["event", "session", "session_expanded"])
def test_has_gateway_refundable_payment_stripe(data_shape):
    """A paid Stripe card payment is refundable, whatever shape the data is in."""

    order = _create_stripe_order_with_payment(data_shape=data_shape)

    assert _has_gateway_refundable_payment(order) is True


@pytest.mark.parametrize(
    "data_kwargs",
    [
        {"payment_intent_id": None},
        {"amount_total": 0},
    ],
)
def test_has_gateway_refundable_payment_stripe_not_refundable(data_kwargs):
    """No PaymentIntent or a $0 session isn't refundable."""

    order = _create_stripe_order_with_payment(**data_kwargs)

    assert _has_gateway_refundable_payment(order) is False


def test_has_gateway_refundable_payment_stripe_stale_unpaid_status():
    """
    The order was only fulfilled because Stripe reported the payment, so a
    stored session snapshot that still says unpaid (a delayed payment method
    that settled before the webhook arrived) doesn't make it unrefundable.
    """

    order = _create_stripe_order_with_payment(payment_status="unpaid")

    assert _has_gateway_refundable_payment(order) is True


def test_has_gateway_refundable_payment_stripe_administrative():
    """Administratively fulfilled orders aren't refundable."""

    order = OrderFactory.create(
        state=OrderStatus.FULFILLED, gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )
    TransactionFactory.create(
        order=order,
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data={**ADMIN_FULFILLED_PAYMENT_DATA},
    )

    assert _has_gateway_refundable_payment(order) is False


def test_has_gateway_refundable_payment_stripe_card_with_payment_record():
    """A PaymentRecord alone doesn't make a card payment non-refundable."""

    order = _create_stripe_order_with_payment()
    payment = order.transactions.get(transaction_type=TRANSACTION_TYPE_PAYMENT)
    payment.data["data"]["object"]["payment_record"] = "pr_123"
    payment.save()

    assert _has_gateway_refundable_payment(order) is True


def test_has_gateway_refundable_payment_stripe_ignores_cybersource_fields():
    """Stripe orders are judged by Stripe data, not CyberSource's req_amount."""

    order = _create_stripe_order_with_payment(payment_intent_id=None)
    payment = order.transactions.get(transaction_type=TRANSACTION_TYPE_PAYMENT)
    payment.data.update({"req_amount": 10, "req_currency": "USD"})
    payment.save()

    assert _has_gateway_refundable_payment(order) is False


def test_auto_refund_request_stripe_refunds_and_approves(stripe_refund_gateway):
    """A Stripe order is auto-refunded and the request approved."""

    order = _create_stripe_order_with_payment()
    request = _refund_request(order)

    assert auto_refund_request(request.id) == (True, "")

    request.refresh_from_db()
    order.refresh_from_db()
    assert request.status == RefundRequestStatus.APPROVED
    assert order.state == OrderStatus.REFUNDED


def test_auto_refund_request_stripe_pending_stays_approved(stripe_refund_gateway):
    """A Stripe refund that's pending keeps the request approved."""

    stripe_refund_gateway.return_value = _stripe_refund_response("pending")
    order = _create_stripe_order_with_payment()
    request = _refund_request(order)

    assert auto_refund_request(request.id) == (True, "")

    request.refresh_from_db()
    order.refresh_from_db()
    assert request.status == RefundRequestStatus.APPROVED
    assert order.state == OrderStatus.FULFILLED


def test_auto_refund_request_stripe_failure_reverts_to_pending(stripe_refund_gateway):
    """A definite Stripe failure puts the request back to pending."""

    stripe_refund_gateway.return_value = _stripe_refund_response("failed")
    order = _create_stripe_order_with_payment()
    request = _refund_request(order)

    refunded, message = auto_refund_request(request.id)

    assert refunded is False
    assert message
    request.refresh_from_db()
    assert request.status == RefundRequestStatus.PENDING


def _log_initial_stripe_session(order, session_id="cs_initial"):
    """Log the unpaid CheckoutSession as checkout does, before the payment."""

    return TransactionFactory.create(
        order=order,
        transaction_id=session_id,
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
        data={
            "id": session_id,
            "object": "checkout.session",
            "payment_intent": None,
            "payment_status": "unpaid",
            "amount_total": 1000,
            "currency": "usd",
        },
    )


def test_stripe_refund_uses_paid_transaction_not_initial_session(
    stripe_refund_gateway,
):
    """The unpaid session logged at checkout (oldest row) isn't mistaken for the payment."""

    order = OrderFactory.create(
        state=OrderStatus.FULFILLED,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    _log_initial_stripe_session(order)
    data = _stripe_payment_transaction_data("event", STRIPE_TEST_PAYMENT_INTENT_ID)
    TransactionFactory.create(
        order=order,
        transaction_id=data["id"],
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data=data,
    )

    assert _has_gateway_refundable_payment(order) is True
    assert refund_order(order_id=order.id) == (True, "")
    refund_request = stripe_refund_gateway.call_args.args[1]
    assert refund_request.transaction_id == STRIPE_TEST_PAYMENT_INTENT_ID


def test_fulfillment_refreshes_reused_initial_session_transaction():
    """Fulfilling from the session itself (same ID) stores the paid session data."""

    order = OrderFactory.create(
        state=OrderStatus.FULFILLED,
        gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        total_price_paid=Decimal("10.00"),
    )
    _log_initial_stripe_session(order, session_id="cs_reused")
    paid_session = _stripe_payment_transaction_data(
        "session", STRIPE_TEST_PAYMENT_INTENT_ID
    )
    paid_session["id"] = "cs_reused"

    order.get_object_flow().create_transaction(paid_session)

    assert order.transactions.count() == 1
    assert _has_gateway_refundable_payment(order) is True


def _checkout(mocker, user):
    """Generate the checkout payload for the user's basket, with the gateway mocked."""

    mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value={"payload": mocker.MagicMock()},
    )
    return generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE
    )


def test_generate_checkout_payload_same_location(mocker, settings, user, taxed_locale):
    """Checkout goes ahead when the user is where the basket was taxed."""

    settings.LOCATION_FORCE_COUNTRY = "IN"
    basket = BasketFactory.create(user=user)
    locate_basket(authed_request(user), basket)
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    BasketItemFactory.create(basket=basket, product=product)
    # The IP isn't part of the location: a new one in the same country is fine.
    basket.location_data = [
        {**location, "ip": "5.6.7.8"} for location in basket.location_data
    ]
    basket.save()
    _assess_tax(basket)

    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    order = PendingOrder.objects.get(purchaser=user)
    assert order.location_country_code == "IN"
    assert order.lines.get().tax_amount == Decimal("18.00")


def test_generate_checkout_payload_location_changed(
    mocker, settings, user, taxed_locale
):
    """
    A user who has moved since the basket was taxed goes back to the cart with
    the basket re-taxed, and no order is made.
    """

    basket = _located_basket(user, country_code="IN")
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    _assess_tax(basket)
    assert item.tax_amount == Decimal("18.00")
    settings.LOCATION_FORCE_COUNTRY = "US"

    payload = _checkout(mocker, user)

    assert payload == {
        "location_changed": True,
        "error": USER_MSG_TYPE_LOCATION_CHANGED,
    }
    assert not PendingOrder.objects.filter(purchaser=user).exists()
    basket.refresh_from_db()
    assert basket.location_country_code == "US"
    assert item.tax_amount == Decimal("0.00")


def test_generate_checkout_payload_lookup_fails_keeps_the_location(
    mocker, user, taxed_locale
):
    """
    A failed lookup at checkout keeps where the user was last found, so it
    neither bounces them nor charges them less tax.
    """

    basket = _located_basket(user, country_code="IN")
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    BasketItemFactory.create(basket=basket, product=product)
    _assess_tax(basket)
    mocker.patch(
        "location.api.determine_user_location", side_effect=RuntimeError("boom")
    )

    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    order = PendingOrder.objects.get(purchaser=user)
    assert order.location_country_code == "IN"
    assert order.lines.get().tax_amount == Decimal("18.00")


def test_generate_checkout_payload_moved_between_untaxed_countries(
    mocker, settings, user, taxed_locale
):
    """A move that leaves the user untaxed doesn't send them back to the cart."""

    settings.LOCATION_FORCE_COUNTRY = "GB"
    basket = _located_basket(user, country_code="US")
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    BasketItemFactory.create(basket=basket, product=product)
    _assess_tax(basket)

    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    order = PendingOrder.objects.get(purchaser=user)
    assert order.location_country_code == "GB"
    assert order.lines.get().tax_amount == Decimal("0.00")


def test_generate_checkout_payload_moved_to_a_different_zero_tax(
    mocker, settings, user
):
    """
    A move to a country with a different tax goes back to the cart, even when
    both come to nothing, so the user sees which tax they're charged.
    """

    for country in ("DE", "FR"):
        LocationFlagFactory.create(
            flag_type=LOCATION_FLAG_TYPE_TAX,
            determination_rule=LOCATION_FLAG_RULE_MATCH_ANY,
            country_code=country,
        )
        TaxRateFactory.create(
            country_code=country, tax_rate=Decimal(0), tax_rate_name=f"VAT {country}"
        )
    settings.LOCATION_FORCE_COUNTRY = "FR"
    basket = _located_basket(user, country_code="DE")
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    item = BasketItemFactory.create(basket=basket, product=product)
    _assess_tax(basket)
    assert item.taxes.get().tax_rate_name == "VAT DE"

    payload = _checkout(mocker, user)

    assert payload == {
        "location_changed": True,
        "error": USER_MSG_TYPE_LOCATION_CHANGED,
    }
    assert not PendingOrder.objects.filter(purchaser=user).exists()
    assert item.taxes.get().tax_rate_name == "VAT FR"

    # They've now seen the FR tax, so checkout goes ahead.
    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    assert (
        PendingOrder.objects.get(purchaser=user).lines.get().taxes.get().tax_rate_name
        == "VAT FR"
    )


def test_generate_checkout_payload_basket_never_taxed(mocker, user, taxed_locale):
    """
    A basket that was never taxed (one from before tax decisions, say) is taxed
    at checkout and goes back to the cart, so the user sees the tax first.
    """

    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    item = BasketItem.objects.create(basket=basket, product=product)
    assert basket.tax_assessed_on is None

    payload = _checkout(mocker, user)

    assert payload == {
        "location_changed": True,
        "error": USER_MSG_TYPE_LOCATION_CHANGED,
    }
    assert item.taxes.get().tax_amount == Decimal("18.00")
    assert not PendingOrder.objects.filter(purchaser=user).exists()


def test_add_product_to_basket_uses_the_saved_location(mocker, settings, user):
    """
    An add on a basket instance loaded before another request moved the basket
    sees the saved location, so the move isn't overwritten without a re-tax.
    """

    settings.LOCATION_FORCE_COUNTRY = "US"
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    stale = _located_basket(user, "US")
    moved = Basket.objects.get(pk=stale.pk)
    moved.set_location(
        [UserCalculatedLocation("IN", GEOLOCATION_TYPE_GEOIP, "1.2.3.4")]
    )
    moved.save()
    seen = []
    real_locate = api_module.locate_basket

    def locate_spy(request, basket):
        seen.append(basket.location_country_code)
        return real_locate(request, basket)

    mocker.patch.object(api_module, "locate_basket", side_effect=locate_spy)

    add_product_to_basket(authed_request(user), stale, product)

    # locate_basket saw the saved IN location, not the stale instance's US.
    assert seen == ["IN"]


def test_tax_determination_cites_the_flag_version_it_evaluated(user):
    """The flag's version comes from the same read as the flag."""

    with reversion.create_revision():
        flag = LocationFlagFactory.create(
            flag_type=LOCATION_FLAG_TYPE_TAX,
            determination_rule=LOCATION_FLAG_RULE_MATCH_ANY,
            country_code="IN",
        )
    TaxRateFactory.create(country_code="IN", tax_rate=Decimal(18), tax_rate_name="VAT")
    expected = Version.objects.get_for_object(flag).first()
    basket = _located_basket(user, "IN")

    determination = get_tax_determination_for_locations(basket.user_locations)

    assert determination.location_flag == flag
    assert determination.location_flag_version == expected


def test_generate_checkout_payload_location_changed_preflight_error(
    mocker, settings, user, taxed_locale
):
    """
    When a pre-flight check fails, checkout leaves the tax alone: the cart the
    user goes back to assesses it for where they are then.
    """

    basket = _located_basket(user, country_code="IN")
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    _assess_tax(basket)
    settings.LOCATION_FORCE_COUNTRY = "US"
    preflight_error = {"error": "preflight"}
    mocker.patch("ecommerce.api._run_checkout_preflight", return_value=preflight_error)

    payload = _checkout(mocker, user)

    assert payload == preflight_error
    assert item.tax_amount == Decimal("18.00")


def test_generate_checkout_payload_location_changed_free(
    mocker, settings, user, taxed_locale
):
    """A basket that costs nothing checks out even if the location changed."""

    settings.LOCATION_FORCE_COUNTRY = "US"
    basket = _located_basket(user, country_code="IN")
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("0.00"))
    BasketItemFactory.create(basket=basket, product=product)

    payload = _checkout(mocker, user)

    assert payload["no_checkout"] is True
    assert payload["order"].location_country_code == "US"


def test_locate_basket_lookup_error(mocker, user, caplog):
    """A failed lookup on a basket never located records no location."""

    mocker.patch(
        "location.api.determine_user_location", side_effect=RuntimeError("boom")
    )
    basket = BasketFactory.create(user=user, located=False)

    locate_basket(authed_request(user), basket)

    basket.refresh_from_db()
    assert basket.location_source == GEOLOCATION_TYPE_NONE
    assert basket.location_determined_on is not None
    assert f"Couldn't determine the location for basket {basket.id}" in caplog.text


def test_locate_basket_lookup_error_keeps_the_last_location(mocker, user):
    """A failed lookup doesn't move a located basket to nowhere."""

    basket = _located_basket(user, "IN")
    mocker.patch(
        "location.api.determine_user_location", side_effect=RuntimeError("boom")
    )

    locate_basket(authed_request(user), basket)

    basket.refresh_from_db()
    assert basket.location_country_code == "IN"
    assert basket.location_source == GEOLOCATION_TYPE_GEOIP


@pytest.mark.django_db(transaction=True)
def test_locate_basket_database_error_leaves_the_transaction_usable(mocker, user):
    """
    A database error in the lookup falls back like any other, and doesn't leave
    the caller's transaction aborted.
    """

    basket = BasketFactory.create(user=user, located=False)

    def broken_lookup(_request):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1/0")

    mocker.patch("location.api.determine_user_location", side_effect=broken_lookup)
    with transaction.atomic():
        locate_basket(authed_request(user), basket)
        # The enclosing transaction still works.
        assert Basket.objects.filter(pk=basket.pk).exists()

    basket.refresh_from_db()
    assert basket.location_source == GEOLOCATION_TYPE_NONE


@pytest.fixture
def basket_hooks(mocker):
    """Spy on the basket update hooks, recording the order they run in."""

    calls = []
    pm = mocker.Mock()
    pm.hook.basket_pre_update.side_effect = lambda **kwargs: calls.append(
        ("pre", kwargs)
    )
    pm.hook.basket_post_update.side_effect = lambda **kwargs: calls.append(
        ("post", kwargs)
    )
    mocker.patch("ecommerce.api.get_plugin_manager", return_value=pm)
    return calls


def test_add_product_to_basket_runs_hooks(user, basket_hooks):
    """add_product_to_basket runs the pre hook, adds the item, then the post hook."""

    product = ProductFactory.create()
    basket = BasketFactory.create(user=user)
    request = RequestFactory().get("/")
    request.user = user

    item, created = add_product_to_basket(request, basket, product, quantity=2)

    assert created is True
    assert item.basket == basket
    assert item.product == product
    assert item.quantity == 2

    assert [stage for stage, _ in basket_hooks] == ["pre", "post"]
    pre, post = basket_hooks[0][1], basket_hooks[1][1]
    for kwargs in (pre, post):
        assert kwargs["request"] is request
        assert kwargs["basket"] is basket
        assert kwargs["update"].operation == BASKET_UPDATE_ADD_ITEM
        assert kwargs["update"].product == product
    assert pre["update"].basket_item is None
    assert post["update"].basket_item == item


def test_add_product_to_basket_existing_item(user, basket_hooks):
    """Adding a product that's already in the basket updates its quantity."""

    basket = BasketFactory.create(user=user)
    existing = BasketItemFactory.create(basket=basket, quantity=1)
    request = RequestFactory().get("/")
    request.user = user

    item, created = add_product_to_basket(request, basket, existing.product, quantity=3)

    assert created is False
    assert item.id == existing.id
    assert item.quantity == 3
    assert basket.basket_items.count() == 1

    # Without a quantity, an existing item's quantity is left alone.
    item, created = add_product_to_basket(request, basket, existing.product)

    assert created is False
    assert item.quantity == 3


def test_add_product_to_basket_default_quantity(user, basket_hooks):
    """A new item defaults to a quantity of 1."""

    basket = BasketFactory.create(user=user)
    request = RequestFactory().get("/")
    request.user = user

    item, created = add_product_to_basket(request, basket, ProductFactory.create())

    assert created is True
    assert item.quantity == 1


@pytest.mark.parametrize("pass_contract", [True, False])
def test_add_product_to_basket_contract(user, basket_hooks, pass_contract):
    """A contract is set when given, and an existing one kept when not."""

    contract = ContractPageFactory.create()
    basket = BasketFactory.create(user=user)
    existing = BasketItemFactory.create(basket=basket, b2b_contract=contract)
    request = RequestFactory().get("/")
    request.user = user

    item, _ = add_product_to_basket(
        request,
        basket,
        existing.product,
        b2b_contract=contract if pass_contract else None,
    )

    assert item.b2b_contract == contract


def test_add_product_to_basket_pre_hook_can_stop_the_add(user, mocker):
    """An exception from a pre hook stops the item being added."""

    pm = mocker.Mock()
    pm.hook.basket_pre_update.side_effect = ValueError("no")
    mocker.patch("ecommerce.api.get_plugin_manager", return_value=pm)
    basket = BasketFactory.create(user=user)
    request = RequestFactory().get("/")
    request.user = user

    with pytest.raises(ValueError, match="no"):
        add_product_to_basket(request, basket, ProductFactory.create())

    assert basket.basket_items.count() == 0
    pm.hook.basket_post_update.assert_not_called()


def test_add_product_to_basket_records_location(settings, user):
    """With the real hooks, adding an item records the user's location."""

    settings.LOCATION_FORCE_COUNTRY = "IN"
    basket = BasketFactory.create(user=user)
    request = RequestFactory().get("/")
    request.user = user

    add_product_to_basket(request, basket, ProductFactory.create())

    basket.refresh_from_db()
    assert basket.location_country_code == "IN"
    assert basket.location_source == GEOLOCATION_TYPE_GEOIP


def test_claim_anonymous_basket_runs_hooks(user, basket_hooks):
    """Claiming an anonymous basket runs the basket update hooks."""

    anon_request = RequestFactory().get("/")
    anon_request.session = {}
    anon_request.user = AnonymousUser()
    anon_basket = establish_basket_for_request(anon_request)

    claim_request = RequestFactory().get("/")
    claim_request.session = anon_request.session
    claim_request.user = user

    claim_anonymous_basket(claim_request)

    assert [stage for stage, _ in basket_hooks] == ["pre", "post"]
    for _, kwargs in basket_hooks:
        assert kwargs["basket"].id == anon_basket.id
        assert kwargs["basket"].user_id == user.id
        assert kwargs["update"].operation == BASKET_UPDATE_CLAIM


def test_claim_anonymous_basket_pre_hook_can_stop_the_claim(user, mocker):
    """An exception from a pre hook leaves both baskets and the session alone."""

    pm = mocker.Mock()
    pm.hook.basket_pre_update.side_effect = ValueError("no")
    mocker.patch("ecommerce.api.get_plugin_manager", return_value=pm)
    existing_basket = BasketFactory.create(user=user)

    anon_request = RequestFactory().get("/")
    anon_request.session = {}
    anon_request.user = AnonymousUser()
    anon_basket = establish_basket_for_request(anon_request)

    claim_request = RequestFactory().get("/")
    claim_request.session = anon_request.session
    claim_request.user = user

    with pytest.raises(ValueError, match="no"):
        claim_anonymous_basket(claim_request)

    assert Basket.objects.filter(pk=existing_basket.pk, user=user).exists()
    anon_basket.refresh_from_db()
    assert anon_basket.user is None
    assert anon_basket.anonymous_id is not None
    assert ANONYMOUS_BASKET_SESSION_KEY in claim_request.session
    pm.hook.basket_post_update.assert_not_called()


def test_add_product_to_basket_locates_once_per_request(settings, user, mocker):
    """Adding several products in one request looks the location up once."""

    settings.LOCATION_FORCE_COUNTRY = "IN"
    locate = mocker.spy(location_api, "determine_user_location")
    basket = BasketFactory.create(user=user, located=False)
    request = RequestFactory().get("/")
    request.user = user

    for _ in range(3):
        add_product_to_basket(request, basket, ProductFactory.create())

    locate.assert_called_once_with(request)
    assert basket.basket_items.count() == 3
    basket.refresh_from_db()
    assert basket.location_country_code == "IN"


def _located_basket(user, country_code="IN"):
    """Return a basket for the user, located in the given country."""

    basket = BasketFactory.create(user=user)
    basket.set_location(
        [UserCalculatedLocation(country_code, GEOLOCATION_TYPE_GEOIP, "1.2.3.4")]
    )
    basket.save()
    return basket


def _assess_tax(basket, *, locate=False):
    """
    Assess the basket's tax as the user's own request would.

    By default the request finds the user where the basket already has them,
    so a test controls the location through the basket; pass locate=True to
    look the user up (see LOCATION_FORCE_COUNTRY).

    Returns the TaxRate version the basket was taxed at before.
    """

    request = authed_request(basket.user)
    if not locate:
        request.__dict__["_user_locations"] = {
            basket.user.pk: list(basket.user_locations)
        }
    return assess_basket_tax(request, basket)


def test_assess_basket_tax(user, taxed_locale):
    """Each item is taxed on its price, at the located country's rate version."""

    basket = _located_basket(user)
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )

    _assess_tax(basket)

    tax = item.taxes.get()
    assert tax.tax_amount == Decimal("18.00")
    assert tax.rate == Decimal(18)
    assert tax.tax_rate_name == "VAT"
    assert tax.taxable_amount == Decimal("100.00")
    assert tax.tax_rate_version == taxed_locale.current_version
    assert tax.calculated_on is not None


def test_assess_basket_tax_untaxed(user, taxed_locale):
    """A basket outside a taxed country has its old tax records removed."""

    basket = _located_basket(user)
    item = BasketItemFactory.create(basket=basket)
    _assess_tax(basket)
    assert item.taxes.count() == 1

    basket.set_location(
        [UserCalculatedLocation("US", GEOLOCATION_TYPE_GEOIP, "1.2.3.4")]
    )
    basket.save()
    _assess_tax(basket)

    assert item.taxes.count() == 0


def test_assess_basket_tax_uses_the_discounted_price(user, taxed_locale):
    """An item is taxed on its discounted price."""

    basket = _located_basket(user)
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_DOLLARS_OFF, amount=Decimal(50)
    )
    apply_discount_to_basket(basket, discount)

    # Applying the discount doesn't tax the basket; the next assessment does.
    assert not item.taxes.exists()
    _assess_tax(basket)

    tax = item.taxes.get()
    assert tax.taxable_amount == Decimal("50.00")
    assert tax.tax_amount == Decimal("9.00")


def test_assess_basket_tax_returns_the_version_shown_before(user, taxed_locale):
    """The caller learns which rate version the basket was taxed at until now."""

    basket = _located_basket(user)
    BasketItemFactory.create(basket=basket)

    assert _assess_tax(basket) is None
    first_version = basket.tax_rate_version_id
    assert first_version == taxed_locale.current_version.pk

    _save_new_rate(taxed_locale, 20)

    assert _assess_tax(basket) == first_version
    assert basket.tax_rate_version_id != first_version


def test_add_product_to_basket_does_not_tax_the_item(user, taxed_locale):
    """
    Adding an item records where the user is, but leaves the tax to the cart
    and checkout: the rate can change before the user is charged.
    """

    basket = BasketFactory.create(user=user)

    item, _ = add_product_to_basket(
        authed_request(user),
        basket,
        ProductFactory.create(price=Decimal("10.00")),
    )

    basket.refresh_from_db()
    assert basket.location_country_code == "IN"
    assert basket.tax_assessed_on is None
    assert item.tax_amount == Decimal("0.00")

    assess_basket_tax(authed_request(user), basket)

    assert item.tax_amount == Decimal("1.80")


def test_generate_checkout_payload_records_the_location_flag_version(
    mocker, settings, user
):
    """The order's tax records cite the version of the rule that taxed the user."""

    settings.LOCATION_FORCE_COUNTRY = "IN"
    with reversion.create_revision():
        flag = LocationFlagFactory.create(
            flag_type=LOCATION_FLAG_TYPE_TAX,
            determination_rule=LOCATION_FLAG_RULE_MATCH_ANY,
            country_code="IN",
        )
        product = ProductFactory.create(price=Decimal("100.00"))
    TaxRateFactory.create(country_code="IN", tax_rate=Decimal(18), tax_rate_name="VAT")
    flag_version = Version.objects.get_for_object(flag).first()
    basket = BasketFactory.create(user=user)
    locate_basket(authed_request(user), basket)
    BasketItemFactory.create(basket=basket, product=product)
    _assess_tax(basket)

    _checkout(mocker, user)

    order = PendingOrder.objects.get(purchaser=user)
    assert order.lines.get().taxes.get().location_flag_version == flag_version


@pytest.mark.parametrize("taxed", [True, False])
def test_generate_checkout_payload_tax(mocker, settings, user, taxed_locale, taxed):
    """Checkout sends each line's tax to the gateway, and the order total includes it."""

    if not taxed:
        settings.LOCATION_FORCE_COUNTRY = "US"
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(basket=basket, product=product)
    _assess_tax(basket)
    mock_start_payment = mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value={"payload": mocker.MagicMock()},
    )

    generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE
    )

    expected_tax = Decimal("18.00") if taxed else Decimal("0.00")
    gateway_order = mock_start_payment.call_args.args[1]
    assert [item.taxable for item in gateway_order.items] == [expected_tax]
    assert [item.unitprice for item in gateway_order.items] == [Decimal("100.00")]

    order = PendingOrder.objects.get(purchaser=user)
    assert order.total_price_paid == Decimal("100.00") + expected_tax
    assert order.lines.get().tax_amount == expected_tax
    # Checkout re-locates the user, and the order records it.
    assert order.location_country_code == ("IN" if taxed else "US")


def test_generate_checkout_payload_tax_on_discounted_price(mocker, user, taxed_locale):
    """Checkout taxes the discounted price, not the product's full price."""

    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(basket=basket, product=product)
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_DOLLARS_OFF, amount=Decimal(50)
    )
    BasketDiscount.objects.create(
        redeemed_basket=basket,
        redeemed_discount=discount,
        redeemed_by=user,
        redemption_date=now_in_utc(),
    )
    # The cart showed the tax on the discounted price.
    _assess_tax(basket, locate=True)
    mock_start_payment = mocker.patch(
        "ecommerce.api.PaymentGateway.start_payment",
        return_value={"payload": mocker.MagicMock()},
    )

    generate_checkout_payload(
        authed_request(user), gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE
    )

    gateway_order = mock_start_payment.call_args.args[1]
    assert [item.taxable for item in gateway_order.items] == [Decimal("9.00")]
    order = PendingOrder.objects.get(purchaser=user)
    assert order.lines.get().tax_amount == Decimal("9.00")
    assert order.total_price_paid == Decimal("59.00")


def _save_new_rate(tax_rate, percent):
    """Change a saved TaxRate, as staff would, so it gets a new version."""

    tax_rate.tax_rate = Decimal(percent)
    tax_rate.save()


def test_assess_basket_tax_follows_a_rate_change(user, taxed_locale):
    """A rate change after the cart was taxed shows in the next assessment."""

    basket = _located_basket(user)
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    _assess_tax(basket)
    first_version = item.taxes.get().tax_rate_version

    _save_new_rate(taxed_locale, 20)
    _assess_tax(basket)

    tax = item.taxes.get()
    assert tax.tax_amount == Decimal("20.00")
    assert tax.tax_rate_version != first_version
    assert basket.tax_rate_version == tax.tax_rate_version


def test_saving_an_unchanged_tax_rate_adds_no_version(taxed_locale):
    """Only a real change to a rate is a new version, so it can't bounce checkout."""

    version_count = Version.objects.get_for_object(taxed_locale).count()

    taxed_locale.save()
    assert Version.objects.get_for_object(taxed_locale).count() == version_count

    taxed_locale.tax_rate_name = "GST"
    taxed_locale.save()
    assert Version.objects.get_for_object(taxed_locale).count() == version_count + 1


def test_assess_basket_tax_picks_up_a_rate_added_later(user):
    """A basket that wasn't taxed is taxed once a rate is added."""

    basket = _located_basket(user, "IN")
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    _assess_tax(basket)
    assert not item.taxes.exists()
    assert basket.tax_assessed_on is not None

    LocationFlagFactory.create(
        flag_type=LOCATION_FLAG_TYPE_TAX,
        determination_rule=LOCATION_FLAG_RULE_MATCH_ANY,
        country_code="IN",
    )
    TaxRateFactory.create(country_code="IN", tax_rate=Decimal(18), tax_rate_name="VAT")
    _assess_tax(basket)

    assert item.taxes.get().tax_amount == Decimal("18.00")


def test_basket_tax_assessment_outlasts_its_items(user, taxed_locale):
    """Emptying the basket doesn't lose what the user was last shown."""

    basket = _located_basket(user)
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    _assess_tax(basket)
    first_version = item.taxes.get().tax_rate_version
    item.delete()

    basket.refresh_from_db()
    assert basket.tax_rate_version == first_version
    assert basket.tax_assessed_on is not None


def test_generate_checkout_payload_rate_changed_since_the_cart(
    mocker, user, taxed_locale
):
    """
    A rate change between the cart and checkout sends the user back to the
    cart, once: the new rate is then what they were shown.
    """

    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(basket=basket, product=product)
    _assess_tax(basket, locate=True)
    _save_new_rate(taxed_locale, 20)

    payload = _checkout(mocker, user)

    assert payload == {
        "location_changed": True,
        "error": USER_MSG_TYPE_LOCATION_CHANGED,
    }
    assert not PendingOrder.objects.filter(purchaser=user).exists()
    assert basket.basket_items.get().tax_amount == Decimal("20.00")

    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    order = PendingOrder.objects.get(purchaser=user)
    assert order.lines.get().tax_amount == Decimal("20.00")
    assert order.total_price_paid == Decimal("120.00")


def test_generate_checkout_payload_unchanged_rate_does_not_bounce(
    mocker, user, taxed_locale
):
    """Re-saving a rate without changing it doesn't send anyone back to the cart."""

    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(basket=basket, product=product)
    _assess_tax(basket, locate=True)
    taxed_locale.save()

    payload = _checkout(mocker, user)

    assert "location_changed" not in payload
    assert PendingOrder.objects.get(purchaser=user).lines.get().tax_amount == Decimal(
        "18.00"
    )


def test_tax_records_keep_the_location_flag_version(user):
    """Basket and order tax records show the rule that decided the user is taxed."""

    with reversion.create_revision():
        flag = LocationFlagFactory.create(
            flag_type=LOCATION_FLAG_TYPE_TAX,
            determination_rule=LOCATION_FLAG_RULE_MATCH_ANY,
            country_code="IN",
        )
    TaxRateFactory.create(country_code="IN", tax_rate=Decimal(18), tax_rate_name="VAT")
    flag_version = Version.objects.get_for_object(flag).first()
    basket = _located_basket(user, "IN")
    item = BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )

    _assess_tax(basket)

    assert item.taxes.get().location_flag_version == flag_version
    assert basket.tax_location_flag_version == flag_version


def test_assess_basket_tax_reads_the_shown_tax_under_the_lock(user, taxed_locale):
    """
    The tax a stale basket instance remembers isn't the tax that was shown: the
    version saved while this request waited for the lock is.
    """

    basket = _located_basket(user)
    BasketItemFactory.create(basket=basket)
    stale = Basket.objects.get(pk=basket.pk)
    assert _assess_tax(basket) is None
    assert stale.tax_rate_version_id is None

    assert _assess_tax(stale) == taxed_locale.current_version.pk


def test_assess_basket_tax_rejects_unversioned_rate(user, taxed_locale):
    """A rate changed without a revision raises, as calculate_tax does."""

    basket = _located_basket(user)
    BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    TaxRate.objects.filter(pk=taxed_locale.pk).update(tax_rate=Decimal("20"))

    with pytest.raises(TaxRateVersionError):
        _assess_tax(basket)


def test_assess_basket_tax_free_basket_ignores_unversioned_rate(user, taxed_locale):
    """A basket that costs nothing isn't blocked by a rate we can't tax on."""

    basket = _located_basket(user)
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("0.00"))
    BasketItemFactory.create(basket=basket, product=product)
    TaxRate.objects.filter(pk=taxed_locale.pk).update(tax_rate=Decimal("20"))

    assert _assess_tax(basket) is None

    assert basket.tax_rate_version_id is None
    assert not BasketItemTax.objects.filter(basket_item__basket=basket).exists()


def test_generate_checkout_payload_free_basket_ignores_unversioned_rate(
    mocker, user, taxed_locale
):
    """Free checkouts go ahead in a country whose rate is broken."""

    basket = _located_basket(user)
    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("0.00"))
    BasketItemFactory.create(basket=basket, product=product)
    TaxRate.objects.filter(pk=taxed_locale.pk).update(tax_rate=Decimal("20"))

    payload = _checkout(mocker, user)

    assert not payload.get("checkout_unavailable")
    assert PendingOrder.objects.filter(purchaser=user).exists()


def test_assess_basket_tax_for_display_restores_the_basket_on_rate_error(
    user, taxed_locale
):
    """
    A failed assessment leaves the instance as the database has it, not with
    the location the rolled-back attempt set.
    """

    basket = _located_basket(user, "PK")
    BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    TaxRate.objects.filter(pk=taxed_locale.pk).update(tax_rate=Decimal("20"))

    # The request finds the user in India (LOCATION_FORCE_COUNTRY), where the
    # rate can't be assessed.
    assess_basket_tax_for_display(authed_request(user), basket)

    assert basket.location_country_code == "PK"
    assert basket.tax_rate_version_id is None
    assert Basket.objects.get(pk=basket.pk).location_country_code == "PK"


def test_generate_checkout_payload_unversioned_rate_is_unavailable(
    mocker, user, taxed_locale
):
    """A rate that can't be assessed refuses checkout, and creates no order."""

    basket = _located_basket(user)
    BasketItemFactory.create(
        basket=basket, product=ProductFactory.create(price=Decimal("100.00"))
    )
    TaxRate.objects.filter(pk=taxed_locale.pk).update(tax_rate=Decimal("20"))

    payload = _checkout(mocker, user)

    assert payload == {
        "checkout_unavailable": True,
        "error": USER_MSG_TYPE_PAYMENT_ERROR,
    }
    assert not PendingOrder.objects.filter(purchaser=user).exists()


def test_user_discount_is_an_allow_list(user):
    """With UserDiscount rows, only those users may redeem the discount."""
    discount = UnlimitedUseDiscountFactory.create()
    other = UserFactory.create()
    stranger = UserFactory.create()
    product = ProductFactory.create()
    basket = Basket.objects.create(user=user)
    BasketItem.objects.create(basket=basket, product=product, quantity=1)

    # no rows: open to everyone
    assert discount.is_redeemable_by(user)

    UserDiscount.objects.create(discount=discount, user=other)

    assert not discount.is_redeemable_by(user)
    assert not discount.is_redeemable_by(stranger)
    assert not discount.is_redeemable_by(AnonymousUser())
    assert discount.is_redeemable_by(other)
    assert apply_discount_to_basket(basket, discount) == DiscountApplication.NOT_VALID

    UserDiscount.objects.create(discount=discount, user=user)

    assert apply_discount_to_basket(basket, discount) == DiscountApplication.APPLIED


def test_user_discount_is_not_applied_automatically(user):
    """A UserDiscount alone doesn't put the discount in the learner's basket."""
    discount = UnlimitedUseDiscountFactory.create()
    UserDiscount.objects.create(discount=discount, user=user)
    basket = Basket.objects.create(user=user)
    BasketItem.objects.create(basket=basket, product=ProductFactory.create())

    apply_user_discounts(basket)

    assert not basket.discounts.exists()
