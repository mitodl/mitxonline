"""Tests for the refund sheet plugin"""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from mitol.google_sheets.utils import ResultType
from mitol.payment_gateway.constants import MITOL_PAYMENT_GATEWAY_STRIPE

from courses.factories import CourseRunFactory
from ecommerce.constants import STRIPE_REFUND_PENDING_MESSAGE, TRANSACTION_TYPE_PAYMENT
from ecommerce.factories import TransactionFactory, make_purchase
from ecommerce.models import OrderStatus
from sheets.refunds_plugin import RefundPlugin
from users.factories import UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def mock_refund_order(mocker):
    """Patch refund_order so no payment gateway is called"""
    return mocker.patch("sheets.refunds_plugin.refund_order", return_value=(True, ""))


def _pay(order, data=None):
    """Give the order a CyberSource-style payment the gateway can refund"""
    TransactionFactory.create(
        order=order,
        transaction_type=TRANSACTION_TYPE_PAYMENT,
        data=data
        or {"transaction_id": "1234", "req_amount": "100", "req_currency": "USD"},
    )


def _row(order_ref_num, learner_email, product_id=""):
    """The refund sheet row fields the plugin reads"""
    return SimpleNamespace(
        order_ref_num=order_ref_num,
        learner_email=learner_email,
        product_id=product_id,
    )


def _process(row):
    return RefundPlugin().refunds_process_request(refund_request_row=row)


def test_refund_row_matching_learner_is_refunded(mock_refund_order):
    """
    A row whose learner placed its order is refunded. The email match ignores
    case, and the row's product isn't checked.
    """
    user = UserFactory.create(email="Learner@Example.com")
    order = make_purchase(user, CourseRunFactory.create(), Decimal("100.00")).order
    _pay(order)

    result = _process(
        _row(
            order.reference_number,
            " learner@example.com ",
            product_id=CourseRunFactory.create().courseware_id,
        )
    )

    assert result.result_type == ResultType.PROCESSED
    mock_refund_order.assert_called_once_with(
        reference_number=order.reference_number, unenroll=True
    )


@pytest.mark.parametrize(
    "mismatch, expected_message",  # noqa: PT006
    [
        ("unknown_order", "No fulfilled order with reference number"),
        ("unfulfilled_order", "No fulfilled order with reference number"),
        ("other_learner", "does not match the purchaser"),
        ("blank_learner", "does not match the purchaser"),
    ],
)
def test_refund_row_mismatch_fails_without_refunding(
    mock_refund_order, mismatch, expected_message
):
    """A row that doesn't match its order fails and refunds nothing"""
    user = UserFactory.create()
    order = make_purchase(
        user,
        CourseRunFactory.create(),
        Decimal("100.00"),
        state=(
            OrderStatus.REFUNDED
            if mismatch == "unfulfilled_order"
            else OrderStatus.FULFILLED
        ),
    ).order

    row = _row(
        "not-a-real-order" if mismatch == "unknown_order" else order.reference_number,
        {
            "other_learner": UserFactory.create().email,
            "blank_learner": "",
        }.get(mismatch, user.email),
    )

    result = _process(row)

    assert result.result_type == ResultType.FAILED
    assert expected_message in result.message
    mock_refund_order.assert_not_called()


def test_refund_row_failed_refund_fails_the_row(mock_refund_order):
    """A matching row whose refund fails is reported as failed with the reason"""
    user = UserFactory.create()
    order = make_purchase(user, CourseRunFactory.create(), Decimal("100.00")).order
    _pay(order)
    mock_refund_order.return_value = (False, "gateway said no")

    result = _process(_row(order.reference_number, user.email))

    assert result.result_type == ResultType.FAILED
    assert result.message == "gateway said no"


def _stripe_data(payment_intent="pi_123"):
    return {
        "object": "event",
        "data": {
            "object": {
                "object": "checkout.session",
                "payment_intent": payment_intent,
                "payment_status": "paid",
                "amount_total": 10000,
                "currency": "usd",
            }
        },
    }


def test_refund_row_stripe_order_is_refunded(mock_refund_order):
    """A Stripe order paid with a PaymentIntent is refunded; the gateway comes from the order"""
    user = UserFactory.create()
    order = make_purchase(user, CourseRunFactory.create(), Decimal("100.00")).order
    order.gateway_type = MITOL_PAYMENT_GATEWAY_STRIPE
    order.save()
    _pay(order, _stripe_data())

    result = _process(_row(order.reference_number, user.email))

    assert result.result_type == ResultType.PROCESSED
    mock_refund_order.assert_called_once()


def test_refund_row_stripe_pending_is_reported(mock_refund_order):
    """A Stripe refund still pending at Stripe is processed, with a message saying so"""
    user = UserFactory.create()
    order = make_purchase(user, CourseRunFactory.create(), Decimal("100.00")).order
    order.gateway_type = MITOL_PAYMENT_GATEWAY_STRIPE
    order.save()
    _pay(order, _stripe_data())
    mock_refund_order.return_value = (True, STRIPE_REFUND_PENDING_MESSAGE)

    result = _process(_row(order.reference_number, user.email))

    assert result.result_type == ResultType.PROCESSED
    assert result.message == STRIPE_REFUND_PENDING_MESSAGE


def test_refund_row_unsupported_payment_fails_row(mock_refund_order):
    """An order with no gateway-refundable payment fails the row instead of raising"""
    user = UserFactory.create()
    order = make_purchase(user, CourseRunFactory.create(), Decimal("100.00")).order
    order.gateway_type = MITOL_PAYMENT_GATEWAY_STRIPE
    order.save()
    _pay(order, _stripe_data(payment_intent=None))

    result = _process(_row(order.reference_number, user.email))

    assert result.result_type == ResultType.FAILED
    assert "can't be refunded through the payment gateway" in result.message
    mock_refund_order.assert_not_called()
