"""Plugins for Stripe webhook processing."""

import logging

import pluggy
from stripe import Event

from ecommerce import constants

hookimpl = pluggy.HookimplMarker("mitxonline")
log = logging.getLogger(__name__)


class CheckoutSessionEvents:
    """
    Wrapper class for checkout session events.

    The event type should be checked here so the logic doesn't have to.
    """

    @hookimpl(specname="stripe_event", tryfirst=True)
    def log_event(self, event: Event):
        """Log the incoming Stripe event."""

        # Probably want to toggle this; Stripe's inbuilt logging is pretty good
        # so we might not want to continue to log things locally.

        from ecommerce.api import log_stripe_event  # noqa: PLC0415

        log_stripe_event(event)

        return True

    @hookimpl(specname="stripe_event")
    def checkout_webhooks(self, event: Event):
        """
        Call the function to process checkout events.

        This includes these events:
        - checkout.session.completed
        - checkout.session.async_payment_succeeded
        - checkout.session.async_payment_failed
        - checkout.session.expired

        Delayed payment methods (e.g. us_bank_account) complete the session
        before the payment clears, so the order stays pending until one of the
        async payment events arrives. The completed handler re-checks the
        session status, so it also handles the success event.
        """
        from ecommerce.api import (  # noqa: PLC0415
            process_stripe_checkout_async_payment_failed,
            process_stripe_checkout_completed,
            process_stripe_checkout_expired,
        )

        if event.type in (
            constants.STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
            constants.STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
        ):
            return process_stripe_checkout_completed(event)

        if event.type == constants.STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_FAILED:
            return process_stripe_checkout_async_payment_failed(event)

        if event.type == constants.STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED:
            return process_stripe_checkout_expired(event)

        return True


class RefundEvents:
    """
    Wrapper class for refund events.

    Stripe may send both of these for a refund; processing skips orders that
    are already refunded, so whichever arrives second is a no-op.
    """

    @hookimpl(specname="stripe_event")
    def refund_webhooks(self, event: Event):
        """
        Call the function to process refund events.

        This includes these events:
        - refund.updated
        - charge.refund.updated
        """
        from ecommerce.api import process_stripe_refund_updated  # noqa: PLC0415

        if event.type in constants.STRIPE_EVENTS_REFUND:
            return process_stripe_refund_updated(event)

        return True
