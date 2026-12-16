# ruff: noqa: PLC0415
import logging

import stripe

from main.celery import app

log = logging.getLogger(__name__)


@app.task
def send_ecommerce_order_receipt(order_id):
    from ecommerce.mail_api import send_ecommerce_order_receipt
    from ecommerce.models import Order

    order = Order.objects.get(pk=order_id)

    send_ecommerce_order_receipt(order)


@app.task(acks_late=True)
def perform_unenrollment_from_order(order_id):
    """
    Task to perform unenrollment from courses against a specific order

    Args:
       order_id (int): Id of the order
    """
    from ecommerce.api import unenroll_learner_from_order

    unenroll_learner_from_order(order_id)


@app.task(acks_late=True)
def perform_downgrade_from_order(order_id):
    """
    Task to perform enrollment downgrade from courses/programs against a
    specific order

    Args:
       order_id (int): Id of the order
    """
    from ecommerce.api import downgrade_enrollments_from_order

    downgrade_enrollments_from_order(order_id)


@app.task
def send_order_refund_email(order_id):
    from ecommerce.mail_api import send_ecommerce_refund_message
    from ecommerce.models import Order

    order = Order.objects.get(pk=order_id)

    send_ecommerce_refund_message(order)


def _run_logging_failure(check):
    """Run a check; log, don't raise, if it fails, so the next check still runs."""
    try:
        check()
    except Exception:
        log.exception("Discount redemption check %s failed", check.__name__)


@app.task(acks_late=True)
def perform_discount_redemption_checks():
    """
    Run the checks that log discounts redeemed more than they allow: one-time
    codes used twice and paid-amount-off sources spent twice. Each check runs
    even if the other fails.
    """
    from ecommerce.api import (
        check_for_double_spent_sources,
        check_for_duplicate_discount_redemptions,
    )

    _run_logging_failure(check_for_duplicate_discount_redemptions)
    _run_logging_failure(check_for_double_spent_sources)


@app.task(acks_late=True)
def perform_cull_anonymous_baskets():
    from ecommerce.api import cull_anonymous_baskets

    cull_anonymous_baskets()


@app.task(acks_late=True)
def perform_cull_stale_pending_orders():
    from ecommerce.api import cull_stale_pending_orders

    cull_stale_pending_orders()


@app.task
def send_refund_request_notification_email(
    refund_request_id, *, auto_refunded=False, auto_refund_error=""
):
    from ecommerce.mail_api import send_refund_request_notification
    from ecommerce.models import RefundRequest

    refund_request = RefundRequest.objects.get(pk=refund_request_id)
    send_refund_request_notification(
        refund_request,
        auto_refunded=auto_refunded,
        auto_refund_error=auto_refund_error,
    )


@app.task(acks_late=True)
def process_refund_request(refund_request_id):
    """
    Refund a pending refund request without staff action when its order
    qualifies (`Order.is_auto_refund_eligible`), then tell support what
    happened. Anything else, or a failed refund, stays pending for review.
    """
    from ecommerce.api import auto_refund_request

    auto_refunded, error = auto_refund_request(refund_request_id)
    send_refund_request_notification_email.delay(
        refund_request_id, auto_refunded=auto_refunded, auto_refund_error=error
    )


# Retries back off 1s, 2s, 4s ... 512s, then every 10 minutes: 160 of them take
# about 25 hours, outlasting the 24-hour session lifetime, after which Stripe
# has expired the session itself.
@app.task(
    acks_late=True,
    autoretry_for=(stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=False,
    max_retries=160,
)
def expire_cancelled_stripe_checkout(order_id):
    """
    Expire the CheckoutSession of a Stripe order the learner or staff
    cancelled, so the payment page can't still be used (e.g. from another tab).

    Transient Stripe errors are retried until the session is closed.

    Args:
       order_id (int): Id of the order
    """
    from ecommerce.api import expire_stripe_checkout_session
    from ecommerce.models import Order, OrderStatus

    order = Order.objects.filter(
        pk=order_id, state__in=[OrderStatus.PENDING, OrderStatus.CANCELED]
    ).first()

    if order:
        expire_stripe_checkout_session(order)
