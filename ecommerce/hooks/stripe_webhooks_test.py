"""Tests for the Stripe webhook hookimpls."""

import pytest

from ecommerce.constants import (
    STRIPE_EVENT_CHARGE_REFUND_UPDATED,
    STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_FAILED,
    STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
    STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
    STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED,
    STRIPE_EVENT_REFUND_UPDATED,
)
from ecommerce.fixtures import stripe_event
from ecommerce.hooks.stripe_webhooks import CheckoutSessionEvents, RefundEvents
from main.plugin_manager import get_plugin_manager


@pytest.mark.parametrize(
    ("event_type", "should_process"),
    [
        (STRIPE_EVENT_REFUND_UPDATED, True),
        (STRIPE_EVENT_CHARGE_REFUND_UPDATED, True),
        (STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED, False),
        ("setup_intent.created", False),
    ],
)
def test_refund_webhooks(mocker, event_type, should_process):
    """Only refund events should be sent to refund processing."""

    mocked_process = mocker.patch(
        "ecommerce.api.process_stripe_refund_updated", return_value="processed"
    )
    event = stripe_event()
    event.type = event_type

    result = RefundEvents().refund_webhooks(event)

    if should_process:
        mocked_process.assert_called_once_with(event)
        assert result == "processed"
    else:
        mocked_process.assert_not_called()
        assert result is True


def test_refund_events_registered():
    """The refund hookimpl should be registered with the plugin manager."""

    pm = get_plugin_manager()

    assert any(isinstance(plugin, RefundEvents) for plugin in pm.get_plugins())


@pytest.mark.parametrize(
    ("event_type", "expected_handler"),
    [
        (STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED, "process_stripe_checkout_completed"),
        (
            STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
            "process_stripe_checkout_completed",
        ),
        (
            STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_FAILED,
            "process_stripe_checkout_async_payment_failed",
        ),
        (STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED, "process_stripe_checkout_expired"),
        (STRIPE_EVENT_REFUND_UPDATED, None),
    ],
)
def test_checkout_webhooks(mocker, event_type, expected_handler):
    """Each checkout session event should go to its handler."""

    handlers = {
        name: mocker.patch(f"ecommerce.api.{name}", return_value=name)
        for name in [
            "process_stripe_checkout_completed",
            "process_stripe_checkout_async_payment_failed",
            "process_stripe_checkout_expired",
        ]
    }
    event = stripe_event()
    event.type = event_type

    result = CheckoutSessionEvents().checkout_webhooks(event)

    for name, handler in handlers.items():
        if name == expected_handler:
            handler.assert_called_once_with(event)
        else:
            handler.assert_not_called()
    assert result == (expected_handler or True)
