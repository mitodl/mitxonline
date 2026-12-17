"""
Webhook endpoints for ecommerce.

These are for handling events that are returned from the payment processors. As
such, they're specific to a particular payment processor and generally require
some authorization code that is also specific to the processor. So, these aren't
exposed via the OpenAPI spec.
"""

import logging
import time

from django.conf import settings
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from mitol.payment_gateway import api, constants
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from ecommerce.exceptions import PaymentGatewayError
from ecommerce.models import Order, OrderStatus
from main.plugin_manager import get_plugin_manager

log = logging.getLogger(__name__)


@method_decorator(csrf_exempt, name="dispatch")
class StripeWebhookView(APIView):
    """API view for Stripe webhooks."""

    authentication_classes = []  # disables authentication

    event = None  # current Stripe event

    def check_permissions(self, request):
        """
        Check that the request is a valid Stripe webhook hit.

        Webhook hits all have the event data wrapped in a uniform container, and
        Stripe posts a signature along with the data that can be validated. We
        should be able to validate the signature at this point. The validation
        function returns the event payload, so this saves the payload so we don't
        have to do it again later.
        """

        self.event = api.PaymentGateway.validate_processor_response(
            constants.MITOL_PAYMENT_GATEWAY_STRIPE,
            request,
        )

        if not self.event:
            msg = "StripeWebhookView: did not get an event and did not trigger a more specific error"
            raise PaymentGatewayError(msg)

        return True

    def post(self, request, *args, **kwargs):  # noqa: ARG002
        """
        Process a Stripe webhook event.

        There's a pretty big library of Stripe events, only some of which we need
        to handle. This uses Pluggy hooks to dispatch handlers for the events
        we care about, and to do whatever global tasks need to be done for events.

        This is a webhook so returning anything but 200 is not particularly useful.
        If something fails in the hookimpls, log it there.
        """

        pm = get_plugin_manager()
        started = time.monotonic()
        results = []
        order = None
        outcome = "exception"
        try:
            results = pm.hook.stripe_event(event=self.event)
            order = next((r for r in results if isinstance(r, Order)), None)
            # The hookspec reports an error as False when the hookimpl leaves
            # the order untouched, and as the order in the errored state when
            # it doesn't.
            outcome = (
                "error"
                if False in results or (order and order.state == OrderStatus.ERRORED)
                else "processed"
            )
        finally:
            # One line per event, logged even when a hookimpl raises, so a
            # single learner's checkout can be followed by order reference.
            stripe_object = self.event.data.object
            log.info(
                "StripeWebhookView: event_id=%s event_type=%s object_id=%s "
                "order=%s order_state=%s user=%s outcome=%s duration_ms=%d",
                self.event.id,
                self.event.type,
                getattr(stripe_object, "id", None),
                order.reference_number
                if order
                else getattr(stripe_object, "client_reference_id", None),
                order.state if order else None,
                order.purchaser_id if order else None,
                outcome,
                (time.monotonic() - started) * 1000,
            )

        if settings.DEBUG:
            for i, result in enumerate(results):
                if isinstance(result, Order):
                    log.debug(
                        "StripeWebhookView: step %s: order %s is now %s",
                        i,
                        result.id,
                        result.state,
                    )
                else:
                    log.debug("StripeWebhookView: step %i: no data returned", i)

        return Response(status=status.HTTP_200_OK)
