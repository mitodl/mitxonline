"""Tests for the Stripe webhook view."""

import logging

import pytest
from django.test import Client
from django.urls import reverse

from ecommerce.factories import OrderFactory
from ecommerce.fixtures import stripe_event
from ecommerce.models import OrderStatus

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("hook_result", "outcome"),
    [
        ("order", "processed"),
        ("errored order", "error"),
        (False, "error"),
        (ValueError("hookimpl failed"), "exception"),
    ],
)
def test_stripe_webhook_logs_event(mocker, caplog, hook_result, outcome):
    """
    Each event is logged with its order and outcome, including when a
    hookimpl errors or raises. With no order returned, the line falls back to
    the session's client_reference_id, which the fixture's object lacks unless
    the test sets it.
    """

    order = OrderFactory.create()
    if hook_result == "errored order":
        order.state = OrderStatus.ERRORED
    event = stripe_event()
    mocker.patch(
        "ecommerce.views.webhooks.api.PaymentGateway.validate_processor_response",
        return_value=event,
    )
    stripe_event_hook = mocker.patch(
        "ecommerce.views.webhooks.get_plugin_manager"
    ).return_value.hook.stripe_event
    if isinstance(hook_result, Exception):
        event.data.object.client_reference_id = order.reference_number
        stripe_event_hook.side_effect = hook_result
    else:
        stripe_event_hook.return_value = [
            None,
            order if isinstance(hook_result, str) else hook_result,
        ]

    with caplog.at_level(logging.INFO):
        resp = Client(raise_request_exception=False).post(
            reverse("stripe_webhook_api"), {}, content_type="application/json"
        )

    assert resp.status_code == (500 if outcome == "exception" else 200)
    if hook_result is False:
        expected_order, expected_state, expected_user = None, None, None
    elif isinstance(hook_result, Exception):
        expected_order, expected_state, expected_user = (
            order.reference_number,
            None,
            None,
        )
    else:
        expected_order, expected_state, expected_user = (
            order.reference_number,
            order.state,
            order.purchaser_id,
        )
    assert (
        f"StripeWebhookView: event_id={event.id} event_type={event.type} "
        f"object_id={event.data.object.id} order={expected_order} "
        f"order_state={expected_state} user={expected_user} outcome={outcome} "
        "duration_ms="
    ) in caplog.text
