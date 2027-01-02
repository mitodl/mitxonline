"""Ecommerce APIs"""

import contextlib
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode, urljoin

import stripe
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.aggregates import ArrayAgg
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.urls import reverse
from ipware import get_client_ip
from mitol.common.utils.datetime import now_in_utc
from mitol.olposthog.features import is_enabled
from mitol.payment_gateway.api import CartItem as GatewayCartItem
from mitol.payment_gateway.api import Order as GatewayOrder
from mitol.payment_gateway.api import (
    PaymentGateway,
    ProcessorResponse,
    StripePaymentGateway,
)
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    MITOL_PAYMENT_GATEWAY_STRIPE,
)
from mitol.payment_gateway.exceptions import InvalidStripeCheckoutSessionError

from b2b.api import (
    get_active_contracts_from_basket_items,
    is_discount_supplied_for_b2b_purchase,
)
from courses.api import (
    create_run_enrollments,
    deactivate_run_enrollment,
    downgrade_program_enrollment_and_verified_runs,
)
from courses.constants import (
    ENROLL_CHANGE_STATUS_DEFERRED,
    ENROLL_CHANGE_STATUS_REFUNDED,
    PROGRAM_ENROLLMENT_UPGRADE_MODE,
)
from courses.models import CourseRunEnrollment, PaidCourseRun, PaidProgram, Program
from courses.utils import is_uai_course_run, is_xpro_course_run
from ecommerce.constants import (
    ADMIN_FULFILLED_PAYMENT_DATA,
    ALL_DISCOUNT_TYPES,
    ALL_PAYMENT_TYPES,
    ALL_REDEMPTION_TYPES,
    BASKET_UPDATE_ADD_ITEM,
    BASKET_UPDATE_CLAIM,
    CHECKOUT_CANCEL_ROUTE_MAP,
    CHECKOUT_CANCEL_SIGNING_SALT,
    CHECKOUT_RESULT_ROUTES_WITH_REFERENCE,
    CHECKOUT_RETURN_LEARN,
    CHECKOUT_RETURN_PARAM,
    CHECKOUT_SUCCESS_ROUTE_MAP,
    DISCOUNT_TYPE_PERCENT_OFF,
    LEARN_API_MITXONLINE_PATH_PREFIX,
    PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
    PAYMENT_TYPE_SALES,
    REDEMPTION_TYPE_INTERNAL,
    REDEMPTION_TYPE_ONE_TIME,
    REDEMPTION_TYPE_ONE_TIME_PER_USER,
    REDEMPTION_TYPE_UNLIMITED,
    REFUND_SUCCESS_STATES,
    STRIPE_CANCEL_REASON_EXPIRED_UNPAID,
    STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE,
    STRIPE_CHECKOUT_SESSION_STATUS_OPEN,
    STRIPE_ERROR_CODE_RESOURCE_MISSING,
    STRIPE_EVENTS_CHECKOUT_SESSION,
    STRIPE_EVENTS_REFUND,
    STRIPE_OBJECT_CHECKOUT_SESSION,
    STRIPE_OBJECT_REFUND,
    STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED,
    STRIPE_OVERALL_CHECKOUT_STATUS_ERROR,
    STRIPE_OVERALL_CHECKOUT_STATUS_PAID,
    STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
    STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
    STRIPE_PAYMENT_INTENT_STATUS_CANCELLED,
    STRIPE_PAYMENT_INTENT_STATUS_PROCESSING,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD,
    STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
    STRIPE_PAYMENT_STATUS_UNPAID,
    STRIPE_PAYMENT_STATUSES_GOOD,
    STRIPE_REFUND_PENDING_MESSAGE,
    STRIPE_REFUND_STATUS_SUCCEEDED,
    STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
    TRANSACTION_TYPE_PAYMENT,
    ZERO_PAYMENT_DATA,
    DiscountApplication,
)
from ecommerce.dataclasses import BasketUpdate
from ecommerce.discount_sources import (
    double_spent_source_line_ids,
    fulfilled_paid_amount_off_redemptions,
    source_line_for,
)
from ecommerce.exceptions import (
    VerifiedProgramCourseNotInProgramError,
    VerifiedProgramInvalidBasketError,
    VerifiedProgramInvalidOrderError,
    VerifiedProgramNoEnrollmentError,
    VerifiedProgramNoProductError,
)
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    BasketItemTax,
    Discount,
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
    Transaction,
)
from ecommerce.tasks import (
    expire_cancelled_stripe_checkout,
    perform_downgrade_from_order,
)
from ecommerce.tax import (
    TaxRateVersionError,
    calculate_tax_from_version,
    current_version_for_rate,
    get_tax_determination_for_locations,
)
from flexiblepricing.api import determine_courseware_flexible_price_discount
from hubspot_sync.task_helpers import sync_hubspot_cart_add, sync_hubspot_deal
from location.constants import GEOLOCATION_TYPE_NONE
from main import features
from main.constants import (
    USER_MSG_TYPE_B2B_ERROR_MISSING_ENROLLMENT_CODE,
    USER_MSG_TYPE_B2B_INVALID_BASKET,
    USER_MSG_TYPE_LOCATION_CHANGED,
    USER_MSG_TYPE_PAYMENT_ERROR,
    USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
)
from main.plugin_manager import get_plugin_manager
from main.utils import parse_supplied_date
from openedx.api import create_user
from openedx.constants import EDX_ENROLLMENT_AUDIT_MODE, EDX_ENROLLMENT_VERIFIED_MODE
from openedx.tasks import create_user_from_id

log = logging.getLogger(__name__)


def _returns_through_learn(gateway_type, return_to_learn):
    """
    Whether a checkout's return URLs go through MIT Learn and are marked as
    Learn's.

    That takes a Stripe checkout started from Learn's cart and Learn's API host
    being set. Any other checkout returns like one from this app's own cart: to
    this app's host, unmarked.
    """

    return bool(
        return_to_learn
        and gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE
        and settings.MIT_LEARN_API_BASE_URL
    )


def _get_checkout_return_url(
    route_map, gateway_type, reference_number, *, return_to_learn=False
):
    """
    Build an absolute return URL for the gateway from the given route map.

    Routes that identify the order in the URL get the reference number built
    in; the others (CyberSource's callback) are returned as-is.

    A return through MIT Learn (see _returns_through_learn) uses this app's
    prefix on Learn's API host, where the learner has Learn's session rather
    than this app's own.
    """

    route = route_map[gateway_type]

    if route in CHECKOUT_RESULT_ROUTES_WITH_REFERENCE:
        if not reference_number:
            msg = f"Gateway {gateway_type} requires an order reference number"
            raise ValidationError(msg)

        path = reverse(route, kwargs={"reference_number": reference_number})
    else:
        path = reverse(route)

    if _returns_through_learn(gateway_type, return_to_learn):
        learn_api_base_url = settings.MIT_LEARN_API_BASE_URL.rstrip("/")
        return f"{learn_api_base_url}{LEARN_API_MITXONLINE_PATH_PREFIX}{path}"

    return urljoin(settings.SITE_BASE_URL, path)


def get_checkout_success_url(
    gateway_type, reference_number=None, *, return_to_learn=False
):
    """
    Get the success endpoint for the gateway type.

    Set return_to_learn for a checkout started from MIT Learn's cart.
    """

    if gateway_type not in CHECKOUT_SUCCESS_ROUTE_MAP:
        msg = f"Gateway {gateway_type} has no success route mapped"
        raise ValidationError(msg)

    url = _get_checkout_return_url(
        CHECKOUT_SUCCESS_ROUTE_MAP,
        gateway_type,
        reference_number,
        return_to_learn=return_to_learn,
    )

    if _returns_through_learn(gateway_type, return_to_learn):
        url = f"{url}?{urlencode({CHECKOUT_RETURN_PARAM: CHECKOUT_RETURN_LEARN})}"

    return url


def get_checkout_cancel_url(
    gateway_type, reference_number=None, *, return_to_learn=False
):
    """
    Get the cancel endpoint for the gateway type.

    Set return_to_learn for a checkout started from MIT Learn's cart, so a
    cancelled Stripe checkout sends the learner back to that cart.
    """

    if gateway_type not in CHECKOUT_CANCEL_ROUTE_MAP:
        msg = f"Gateway {gateway_type} has no cancel route mapped"
        raise ValidationError(msg)

    url = _get_checkout_return_url(
        CHECKOUT_CANCEL_ROUTE_MAP,
        gateway_type,
        reference_number,
        return_to_learn=return_to_learn,
    )

    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
        # Cancelling expires the session, so only the URL Stripe was given can
        # do it, not a link to the (guessable) reference number.
        params = {"token": sign_checkout_cancel(reference_number)}
        if _returns_through_learn(gateway_type, return_to_learn):
            params[CHECKOUT_RETURN_PARAM] = CHECKOUT_RETURN_LEARN
        url = f"{url}?{urlencode(params)}"

    return url


def sign_checkout_cancel(reference_number):
    """Return the token that lets the Stripe cancel URL cancel this order."""

    return signing.Signer(salt=CHECKOUT_CANCEL_SIGNING_SALT).sign(reference_number)


def is_checkout_cancel_signed(reference_number, token) -> bool:
    """Check the token from a Stripe cancel URL is for this order."""

    try:
        unsigned = signing.Signer(salt=CHECKOUT_CANCEL_SIGNING_SALT).unsign(token or "")
    except signing.BadSignature:
        return False

    return unsigned == reference_number


def validate_basket_steps_for_b2b(basket):
    """
    Validate the basket for B2B.

    Only run the B2B validation if necessary - the basket either contains a
    B2B-only item, or a discount code has been applied for a B2B contract.
    """

    from b2b.api import validate_basket_for_b2b_purchase  # noqa: PLC0415

    item_qs = basket.basket_items.prefetch_related(
        "product", "product__purchasable_object"
    ).all()
    b2b_only_items = [
        item for item in item_qs if item.product.purchasable_object.b2b_only
    ]
    basket_item_contracts = [item.b2b_contract for item in item_qs if item.b2b_contract]

    if len(b2b_only_items) == 0 and len(basket_item_contracts) == 0:
        # No item in the cart is b2b-only
        # No basket lines have contracts attached to them
        # This is not a B2B-related purchase, so skip further validation
        return {}

    active_contracts = get_active_contracts_from_basket_items(basket)

    if not is_discount_supplied_for_b2b_purchase(basket, active_contracts):
        return {
            "invalid_discounts": True,
            "error": USER_MSG_TYPE_B2B_ERROR_MISSING_ENROLLMENT_CODE,
        }

    if not validate_basket_for_b2b_purchase(basket, active_contracts):
        return {
            "invalid_discounts": True,
            "error": USER_MSG_TYPE_B2B_INVALID_BASKET,
        }

    return {}


def _run_checkout_preflight(
    request,
    basket,
    *,
    skip_discount_check=False,
    raise_compliance_data_errors=False,
    raise_compliance_declines=False,
):
    """
    Run the checkout pre-flight hooks, in order.

    See the checkout_* hookspecs in ecommerce/hookspecs.py for what each step
    is for. The discount steps are skipped if skip_discount_check is set.

    Returns:
    - dict|None: the error payload from the first check that failed, or None
    """
    from b2b.api import apply_contract_discounts_to_basket  # noqa: PLC0415

    pm = get_plugin_manager()

    if result := pm.hook.checkout_validate_basket(
        request=request,
        basket=basket,
        options={
            "raise_compliance_data_errors": raise_compliance_data_errors,
            "raise_compliance_declines": raise_compliance_declines,
        },
    ):
        return result

    if not skip_discount_check:
        apply_contract_discounts_to_basket(basket)

    if not skip_discount_check and (
        result := pm.hook.checkout_validate_discounts(request=request, basket=basket)
    ):
        return result

    return pm.hook.checkout_finalize_basket(request=request, basket=basket)


def generate_checkout_payload(  # noqa: C901, PLR0913
    request,
    *,
    basket=None,
    skip_discount_check=False,
    skip_receipt=False,
    gateway_type=None,
    raise_compliance_data_errors=False,
    raise_compliance_declines=False,
    return_to_learn=False,
):
    """
    Generate the checkout payload for the current basket.

    Set skip_discount_check when generating a payload for a verified program
    enrollment. The discount in that case is attached to the program, not the
    courserun that's being purchased, so it's technically "invalid".

    This will use the default configured gateway unless it is able to determine that the current user should use a specific gateway. This can be
    overridden by specifying gateway_type.

    The purchaser is basket.user throughout; the request contributes only the
    client IP and, when no basket is passed, the user to establish one for.

    Args:
    - request: the incoming http request
    Kwargs:
    - basket: the basket to check out, for a caller that already established it
    - skip_discount_check: skip checking discounts for validity (default False)
    - skip_receipt: skip sending order receipt email (default False)
    - gateway_type: specify specific gateway type (default None)
    - raise_compliance_data_errors: raise ExportComplianceDataError rather than
      returning a profile_incomplete payload (default False)
    - raise_compliance_declines: raise ExportComplianceError rather than
      returning a compliance_declined payload (default False)
    - return_to_learn: the checkout was started from MIT Learn's cart, so
      Stripe returns the learner through Learn (default False)
    """
    if basket is None:
        basket = establish_basket(request)

    if not gateway_type:
        global_id = basket.user.global_id
        if global_id and is_enabled(
            features.STRIPE_ENABLE_FEATURE_FLAG,
            default=False,
            opt_unique_id=global_id,
        ):
            gateway_type = MITOL_PAYMENT_GATEWAY_STRIPE
        else:
            gateway_type = settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY

    # Anything fulfilled from here on got past the preflight duplicate checks.
    checkout_started_on = now_in_utc()

    preflight_error = _run_checkout_preflight(
        request,
        basket,
        skip_discount_check=skip_discount_check,
        raise_compliance_data_errors=raise_compliance_data_errors,
        raise_compliance_declines=raise_compliance_declines,
    )

    if preflight_error:
        return preflight_error

    # Work out the tax now, on the final prices (pre-flight can change the
    # basket's discounts). Hold the basket lock from here until the order is
    # created, so another request can't re-tax the basket while its tax is
    # copied into the order. If the tax is not what the cart last showed, the
    # user goes back to the cart to see it: the new tax is saved as what they
    # were shown, so their next try goes through.
    order, error_payload = _assess_and_create_order(request, basket, gateway_type)
    if error_payload:
        return error_payload
    total_price = 0

    ip = get_client_ip(request)[0]

    gateway_order = GatewayOrder(
        username=basket.user.edx_username,
        ip_address=ip,
        reference=order.reference_number,
        items=[],
    )

    for line_item in order.lines.prefetch_related("taxes"):
        field_dict = line_item.product_version.field_dict
        # The gateway takes the line's total tax. CyberSource sends it in its
        # tax fields; Stripe adds it to the line's price, as inclusive tax.
        line_tax = line_item.tax_amount
        gateway_order.items.append(
            GatewayCartItem(
                code=field_dict["content_type_id"],
                name=field_dict["description"],
                quantity=1,
                sku=f"{field_dict['content_type_id']}-{field_dict['object_id']}",
                unitprice=line_item.discounted_price,
                taxable=line_tax,
            )
        )
        total_price += line_item.discounted_price + line_tax

    if total_price == 0:
        with transaction.atomic():
            fulfill_completed_order(
                order,
                payment_data=ZERO_PAYMENT_DATA,
                basket=basket,
                skip_receipt=skip_receipt,
            )

        order.refresh_from_db()

        return {
            "no_checkout": True,
            "order": order,
            "order_id": order.id,
        }

    # A free order (fulfilled above) opens no payment page, so it leaves the
    # learner's open ones alone. So does a checkout through another gateway,
    # which shouldn't depend on Stripe.
    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE and (
        supersede_error := supersede_open_stripe_checkouts(
            order, since=checkout_started_on
        )
    ):
        order.get_object_flow().cancel()
        return supersede_error

    start_payment_args = (
        gateway_type,
        gateway_order,
        get_checkout_success_url(
            gateway_type, order.reference_number, return_to_learn=return_to_learn
        ),
        get_checkout_cancel_url(
            gateway_type, order.reference_number, return_to_learn=return_to_learn
        ),
    )
    try:
        payload = PaymentGateway.start_payment(
            *start_payment_args, merchant_fields=[basket.id]
        )
    except stripe.InvalidRequestError:
        if not (
            gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE
            and settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES
        ):
            raise

        # Stripe may have rejected the default payment method types (a typo, a
        # type that isn't enabled on the account, or types that can't be used
        # together). Try again without them, so the learner can still pay with
        # the methods set up in the Stripe dashboard. If that isn't why Stripe
        # rejected the session, this raises again.
        log.exception(
            "Stripe rejected the CheckoutSession for order %s; retrying without the default payment method types, which need fixing in the admin",
            order.reference_number,
        )
        payload = PaymentGateway.start_payment(
            *start_payment_args, merchant_fields=[basket.id], payment_method_types=[]
        )

    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
        # We will have gotten a CheckoutSession object from start_payment above.
        # This needs to be logged as a transaction, or we won't be able to find
        # this again in Stripe if something goes wrong after this step.
        # The order is locked for this, as superseding locks it to decide the
        # order has no session yet. Staff, or a newer checkout, may have
        # cancelled the order while Stripe was opening the session; there was
        # no session to expire then, so it's expired here.
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            locked_order.get_object_flow().create_transaction(
                payload["payload"].to_dict(for_json=True),
                reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
            )
            still_pending = locked_order.state == OrderStatus.PENDING

        if not still_pending:
            expire_cancelled_stripe_checkout.delay(order.id)
            return {
                "order_cancelled": True,
                "error": USER_MSG_TYPE_PAYMENT_ERROR,
            }

    payload["order_id"] = order.id
    return payload


def check_discount_for_products(discount, basket, products=None):
    """
    Checks the validity of the discount against what's in the basket.

    If the discount either has no products associated with it, or the products
    in the basket are applicable to the discount, this returns True.
    Otherwise, returns False.

    Args:
        - basket (Basket): the current basket
        - discount (Discount|string: the discount to apply (if a string, loads the discount code specified)
        - products (list or None): basket.get_products(), for a caller that already has it
    Returns:
        boolean
    """
    if not isinstance(discount, Discount):
        discount = Discount.objects.filter(discount_code=discount).first()

    basket_products = basket.get_products() if products is None else products

    return discount.check_validity_with_products(basket_products)


def check_basket_discounts_for_validity(basket):
    """
    Checks the validity of the discounts in the basket against the user and
    the products in the basket.

    Returns:
        boolean: True if all discounts are valid, False otherwise.
    """
    basket_products = basket.get_products()

    for basket_discount in basket.discounts.all():
        if not basket_discount.redeemed_discount.is_redeemable_by(
            basket.user, basket_products
        ) or not check_discount_for_products(
            basket_discount.redeemed_discount, basket, basket_products
        ):
            return False

    return True


def apply_user_discounts(basket):
    """
    Applies the user's financial assistance discount to the basket. (UserDiscount
    rows are an allow list and are not applied automatically.)

    Once that is sorted out, this applies the enrollment codes for any
    contracts the user is in that cover what's in the basket - see
    b2b.api.apply_contract_discounts_to_basket.

    Args:
        - basket (Basket): The basket of the user the discounts belong to.

    Returns:
        None
    """
    from b2b.api import apply_contract_discounts_to_basket  # noqa: PLC0415

    _apply_user_discounts_to_basket(basket, basket.user)
    apply_contract_discounts_to_basket(basket)


def _apply_user_discounts_to_basket(basket, user):
    """
    Apply the user's financial assistance discount to the basket.

    UserDiscount rows are an allow list, not an assignment, so they are not
    applied here; they only limit who can redeem a discount.
    """
    with transaction.atomic():
        # Lock the basket before touching its discounts (see apply_discount_to_basket).
        lock_basket(basket)
        discount = None

        BasketDiscount.objects.filter(
            redeemed_basket=basket,
            redeemed_discount__payment_type=PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
        ).delete()
        if BasketDiscount.objects.filter(redeemed_basket=basket).count() > 0:
            return

        # For multiple items, check each item for flexible pricing discounts
        basket_items = BasketItem.objects.filter(basket=basket)
        if basket_items.count() == 0:
            return

        # Use the first item's product for flexible pricing determination
        # This maintains backward compatibility while supporting multiple items
        product = basket_items.first().product
        flexible_price_discount = determine_courseware_flexible_price_discount(
            product, user
        )
        if flexible_price_discount:
            discount = flexible_price_discount

        if discount:
            basket_products = basket.get_products()
            # check for product specificity in the discount
            if not check_discount_for_products(
                discount, basket, basket_products
            ) or not discount.is_redeemable_by(user, basket_products):
                return

            bd = BasketDiscount(
                redeemed_basket=basket,
                redemption_date=now_in_utc(),
                redeemed_by=user,
                redeemed_discount=discount,
            )
            bd.save()

        return


def fulfill_completed_order(  # noqa: PLR0913
    order,
    payment_data,
    basket=None,
    already_enrolled=False,  # noqa: FBT002
    skip_receipt=False,  # noqa: FBT002
    skip_fulfillment=False,  # noqa: FBT002
):
    order_flow = order.get_object_flow()
    # Only passed when set, so the usual call to fulfill() is unchanged
    extra = {"skip_fulfillment": True} if skip_fulfillment else {}
    order_flow.fulfill(
        payment_data,
        already_enrolled=already_enrolled,
        skip_receipt=skip_receipt,
        **extra,
    )
    sync_hubspot_deal(order)

    if basket:
        # Lock the basket before deleting it. The delete cascades to the items
        # first, while an add locks the basket and then its item; taking the
        # locks in opposite orders could deadlock with a concurrent add.
        with transaction.atomic():
            lock_basket(basket)
            if basket.compare_to_order(order):
                basket.delete()


def get_order_from_cybersource_payment_response(request):
    payment_data = request.POST
    converted_order = PaymentGateway.get_gateway_class(
        settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY
    ).convert_to_order(payment_data)
    order_id = Order.decode_reference_number(converted_order.reference)

    try:
        order = Order.objects.select_for_update().get(pk=order_id)
    except ObjectDoesNotExist:
        order = None
    return order


def process_cybersource_payment_response(request, order):
    """
    Updates the order and basket based on the payment request from Cybersource.
    Returns the order state after applying update operations corresponding to the request.

    Args:
        - request (HttpRequest): The payment request received from Cybersource.
        - order (Order): The order corresponding to the request payload.
    Returns:
        Order.state
    """

    if not PaymentGateway.validate_processor_response(
        settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY, request
    ):
        raise PermissionDenied(
            "Could not validate response from the payment processor."  # noqa: EM101
        )

    processor_response = PaymentGateway.get_formatted_response(
        settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY, request
    )

    # Log message if reason_code is anything other than 100 (successful transaction)
    # only log 1xx as errors for now
    reason_code = processor_response.response_code
    transaction_id = processor_response.transaction_id
    if reason_code and reason_code.isdigit():
        reason_code = int(reason_code)
        message = "Transaction was not successful. Transaction ID:%s  Reason Code:%d  Message:%s"
        if 100 < reason_code < 200:  # noqa: PLR2004
            log.error(message, transaction_id, reason_code, processor_response.message)
        elif reason_code >= 200:  # noqa: PLR2004
            log.debug(message, transaction_id, reason_code, processor_response.message)

    return_message = ""

    if processor_response.state == ProcessorResponse.STATE_DECLINED:
        # Transaction declined for some reason
        # This probably means the order needed to go through the process
        # again so maybe tell the user to do a thing.
        log.debug(f"Transaction declined: {processor_response.message}")  # noqa: G004
        order_flow = order.get_object_flow()
        order_flow.decline()
        return_message = order.state
    elif processor_response.state == ProcessorResponse.STATE_ERROR:
        # Error - something went wrong with the request
        log.debug(
            f"Error happened submitting the transaction: {processor_response.message}"  # noqa: G004
        )
        order_flow = order.get_object_flow()
        order_flow.errored()
        return_message = order.state
    elif processor_response.state in [
        ProcessorResponse.STATE_CANCELLED,
        ProcessorResponse.STATE_REVIEW,
    ]:
        # Transaction cancelled or reviewed
        # Transaction could be cancelled for reasons that don't necessarily
        # mean that the entire order is invalid, so we'll do nothing with
        # the order here (other than set it to Cancelled).
        # Transaction could be
        log.debug(f"Transaction cancelled/reviewed: {processor_response.message}")  # noqa: G004
        order_flow = order.get_object_flow()
        order_flow.cancel()
        return_message = order.state

    elif (
        processor_response.state == ProcessorResponse.STATE_ACCEPTED
        or reason_code == 100  # noqa: PLR2004
    ):
        # It actually worked here
        basket = Basket.objects.filter(user=order.purchaser).first()
        try:
            log.debug(f"Transaction accepted!: {processor_response.message}")  # noqa: G004
            fulfill_completed_order(order, request.POST, basket)
        except ValidationError:
            log.debug(
                f"Missing transaction id from transaction response: {processor_response.message}"  # noqa: G004
            )
            raise

        return_message = order.state
    else:
        log.error(
            f"Unknown state {processor_response.state} found: transaction ID {transaction_id}, reason code {reason_code}, response message {processor_response.message}"  # noqa: G004
        )
        order_flow = order.get_object_flow()
        order_flow.cancel()
        return_message = order.state

    sync_hubspot_deal(order)
    return return_message


def establish_basket(request, *, no_delay=False):
    """
    Gets or creates the user's basket. Queue creation of their edX user if necessary.

    Kwargs:
        no_delay (bool): don't queue the edX user creation
    """
    user = request.user

    if not user.edx_username:
        if no_delay:
            create_user(user)
            user.clear_openedx_user_cache()
        else:
            create_user_from_id.delay(user.id)

    basket, _ = Basket.objects.get_or_create(user=user)
    # get_or_create caches the user only on a basket it created; one it fetched
    # would reload request.user from the database on the first basket.user read.
    basket.user = user

    return basket


def run_basket_pre_update_hooks(request, basket, update: BasketUpdate):
    """Run the basket_pre_update hooks for a basket change."""

    get_plugin_manager().hook.basket_pre_update(
        request=request, basket=basket, update=update
    )


def run_basket_post_update_hooks(request, basket, update: BasketUpdate):
    """Run the basket_post_update hooks for a basket change."""

    get_plugin_manager().hook.basket_post_update(
        request=request, basket=basket, update=update
    )


def _request_user_locations(request, basket: Basket):
    """
    Look up where the request's user is, once per request.

    The location can't change within a request, so a request that adds several
    products, or adds one and then works out the tax, looks the user up once;
    each locate_basket then saves that result under the lock it holds. Keyed
    by user too, since claiming a basket gives it one (and so a profile to
    look at).

    Returns:
    - list|None: the user's locations, or None if the lookup failed (a GeoIP
      table with duplicate rows, say)
    """

    # location.api imports users.models, which pulls in ecommerce models.
    from location.api import determine_user_location  # noqa: PLC0415

    cache = request.__dict__.setdefault("_user_locations", {})
    key = request.user.pk
    if key not in cache:
        try:
            # A savepoint, so a database error in the lookup doesn't leave the
            # caller's transaction aborted.
            with transaction.atomic():
                cache[key] = determine_user_location(request)
        except Exception:  # noqa: BLE001
            log.warning(
                "Couldn't determine the location for basket %s",
                basket.id,
                exc_info=True,
            )
            cache[key] = None
    return cache[key]


def locate_basket(request, basket: Basket) -> None:
    """
    Determine where the user is and record it on their basket.

    A failed lookup (a GeoIP table with duplicate rows, say) doesn't stop the
    caller. A basket that was never located records no location, so the user
    isn't taxed: tax is only charged where we can tell the user is. A basket
    that was located keeps the location it has.

    Args:
    - request (HttpRequest): the current request
    - basket (Basket): the basket to locate
    """

    locations = _request_user_locations(request, basket)
    if locations is None:
        if basket.location_determined_on is not None:
            # Keep where the user was last found, rather than flip to
            # "nowhere" (and to a different tax) because of a failed lookup.
            return
        locations = []

    basket.set_location(locations)
    basket.save(update_fields=[*basket.LOCATION_FIELDS, "updated_on"])

    log.log(
        logging.INFO
        if basket.location_source == GEOLOCATION_TYPE_NONE
        else logging.DEBUG,
        "Basket %s located in %s (%s)",
        basket.id,
        basket.location_country_code or "unknown",
        basket.location_source,
    )


def basket_location_key(basket: Basket) -> tuple:
    """
    Where the basket's location says the user is, for telling if it changed.

    Leaves out when the location was determined and the IP it came from, which
    change without the user moving.
    """

    return (
        basket.location_country_code,
        basket.location_source,
        tuple(
            sorted(
                (location.country_code or "", location.lookup_type)
                for location in basket.user_locations
            )
        ),
    )


def basket_charges_user(basket: Basket) -> bool:
    """Whether checking the basket out would charge the user anything."""

    items = list(basket.basket_items.select_related("product"))
    for item in items:
        # The item's discounted price reads its basket; reuse this one.
        item.basket = basket
    return any(item.discounted_price > 0 for item in items)


def _assess_and_create_order(request, basket: Basket, gateway_type):
    """
    Assess the basket's tax and create the pending order, under the basket lock.

    Returns:
    - tuple[PendingOrder|None, dict|None]: the order, or None and the checkout
      error payload when checkout can't go ahead
    """

    try:
        with transaction.atomic():
            shown_tax = assess_basket_tax(request, basket)
            if tax_error := _checkout_tax_error(basket, shown_tax):
                return None, tax_error

            return (
                PendingOrder.create_from_basket(basket, gateway_type=gateway_type),
                None,
            )
    except TaxRateVersionError:
        # A rate we can't tax on must stop the sale, with the same "try again
        # later" answer as any other checkout we can't offer.
        log.exception(
            "Checkout refused for basket %s: couldn't assess its tax", basket.id
        )
        return None, {
            "checkout_unavailable": True,
            "error": USER_MSG_TYPE_PAYMENT_ERROR,
        }


def _checkout_tax_error(basket: Basket, expected_tax_version_id: int | None):
    """
    The checkout error for a basket taxed differently than the user was shown.

    The user was shown the tax at expected_tax_version_id (None for no tax). A
    move that leaves that as it was, such as one between two countries that
    aren't taxed, needs no second look at the cart. A different tax needs one
    even if it comes to the same amount, so the user sees which tax they're
    charged. A basket that costs nothing has no tax to get wrong.

    Returns:
    - dict|None: the error payload, or None if checkout can go on
    """

    if basket.tax_rate_version_id == expected_tax_version_id or not basket_charges_user(
        basket
    ):
        return None

    log.info(
        "Basket %s tax changed at checkout from version %s to %s "
        "(location now %s); back to the cart",
        basket.id,
        expected_tax_version_id,
        basket.tax_rate_version_id,
        basket_location_key(basket),
    )
    return {
        "location_changed": True,
        "error": USER_MSG_TYPE_LOCATION_CHANGED,
    }


def add_product_to_basket(
    request,
    basket: Basket,
    product: Product,
    *,
    quantity: int | None = None,
    b2b_contract=None,
) -> tuple[BasketItem, bool]:
    """
    Add a product to a basket, running the basket update hooks around it.

    This is the one way to put an item in a basket, so the hooks see every
    addition. If the product is already in the basket, it isn't added again:
    its quantity is set if one is given, and its contract if one is given.

    Some callers apply automatic discounts afterwards; the hooks run first, so
    those discounts can rely on what the hooks recorded (such as the location).

    Args:
    - request (HttpRequest): the current request
    - basket (Basket): the basket to add to
    - product (Product): the product to add
    - quantity (int|None): how many; None means 1 for a new item, and leaves
      an existing item's quantity alone
    - b2b_contract (ContractPage|None): the contract the item is bought under

    Returns:
    - tuple[BasketItem, bool]: the item, and whether it was newly created
    """

    defaults = {}
    if quantity is not None:
        defaults["quantity"] = quantity
    if b2b_contract is not None:
        defaults["b2b_contract"] = b2b_contract

    # Concurrent adds to the same basket take turns, hooks and all.
    with transaction.atomic():
        # Another request may have moved the basket since it was loaded. Reload
        # the saved location, so that if the lookup fails the location hook
        # keeps the saved one rather than this instance's stale copy.
        lock_basket(basket, refresh_location=True)

        run_basket_pre_update_hooks(
            request,
            basket,
            BasketUpdate(operation=BASKET_UPDATE_ADD_ITEM, product=product),
        )

        item, created = BasketItem.objects.update_or_create(
            basket=basket,
            product=product,
            defaults=defaults,
            create_defaults={"quantity": 1, **defaults},
        )

        run_basket_post_update_hooks(
            request,
            basket,
            BasketUpdate(
                operation=BASKET_UPDATE_ADD_ITEM, product=product, basket_item=item
            ),
        )

    return item, created


def lock_basket(basket: Basket, *, refresh_location: bool = False):
    """
    Lock the basket's row until the end of the current transaction.

    Serializes changes to what's derived from the basket (such as its tax), so
    concurrent requests for the same basket take turns. Must be called inside
    a transaction; taking the lock again in the same transaction is a no-op.

    Kwargs:
    - refresh_location (bool): also reload the basket's location fields from
      the locked row, in case another request saved a new location while this
      one waited for the lock
    """

    if not refresh_location:
        Basket.objects.select_for_update().filter(pk=basket.pk).values_list(
            "pk", flat=True
        ).first()
        return

    location = (
        Basket.objects.select_for_update()
        .filter(pk=basket.pk)
        .values(*basket.LOCATION_FIELDS, *basket.TAX_DECISION_FIELDS)
        .first()
    )
    for field, value in (location or {}).items():
        setattr(basket, field, value)


def assess_basket_tax(request, basket: Basket) -> int | None:
    """
    Work out the tax on each item in the basket, replacing what was there.

    Whether the user is taxed comes from where the user is now (the basket is
    located again, once per request) and the "tax" LocationFlags. Each item is
    taxed on its discounted price, at the rates and rules in force now.

    This runs where the basket is read as a whole, rather than when it
    changes: the cart endpoints and checkout. A basket can live a long time,
    and its tax can change while it does, so the tax is worked out when the
    user is about to see or pay it.

    What was assessed is kept with the basket as what the user was last shown:
    the tax records point at the versions of the TaxRate and LocationFlag that
    were applied (the flag shows which rule was applied to the user), and
    Basket.tax_assessed_on says that an assessment was made, even if it was
    "not taxed". Checkout compares its own assessment with the one before it,
    and sends the user back to the cart if the tax changed.

    Args:
    - request (HttpRequest): the current request
    - basket (Basket): the basket to tax

    Returns:
    - int|None: the ID of the TaxRate version the basket was taxed at before
      this (None if it wasn't taxed). This is what the database held, which
      is the cart the user last loaded unless another tab changed the basket
      since; the comparison can't tell the difference.
    """

    with transaction.atomic():
        # Two requests replacing the same basket's tax at once could each
        # delete and then insert, leaving both sets; checkout would copy both
        # into the order. Every tax writer takes the basket lock first.
        # The location and the shown tax may have been saved by another
        # request while this one waited for the lock.
        lock_basket(basket, refresh_location=True)
        shown_tax = basket.tax_rate_version_id

        locate_basket(request, basket)

        tax_rate = None
        rate_version = flag_version = None
        determination = get_tax_determination_for_locations(basket.user_locations)
        if determination is not None:
            tax_rate = determination.tax_rate
            # The rate is read under the lock, so a change made while this
            # request waited for it is the one used. A rate with no version,
            # or changed without a revision, raises TaxRateVersionError, as
            # calculate_tax does.
            try:
                rate_version = current_version_for_rate(tax_rate)
            except TaxRateVersionError:
                # A basket that costs nothing has no tax to get wrong, so a
                # rate we can't tax on mustn't block it (free B2B and
                # verified-program enrollments); it's left untaxed.
                if basket_charges_user(basket):
                    raise
                log.warning(
                    "Basket %s costs nothing; skipping its unassessable tax rate",
                    basket.id,
                )
                tax_rate = None
            else:
                flag_version = determination.location_flag_version

        basket.tax_assessed_on = now_in_utc()
        basket.tax_rate_version = rate_version
        basket.tax_location_flag_version = flag_version
        basket.save(
            update_fields=[
                "tax_assessed_on",
                "tax_rate_version",
                "tax_location_flag_version",
            ]
        )

        BasketItemTax.objects.filter(basket_item__basket=basket).delete()

        if rate_version is not None:
            for item in basket.basket_items.select_related("product"):
                # The item's discounted price reads its basket; reuse this one.
                item.basket = basket
                calculated = replace(
                    calculate_tax_from_version(
                        item.discounted_price, rate_version, tax_rate=tax_rate
                    ),
                    location_flag_version=flag_version,
                )
                BasketItemTax.objects.create(
                    basket_item=item, **BasketItemTax.fields_from(calculated)
                )

    return shown_tax


def assess_basket_tax_for_display(request, basket: Basket) -> None:
    """
    Assess the basket's tax where the user is only looking at the cart.

    A rate that can't be taxed on (no version, or changed without a revision)
    must stop checkout, but it shouldn't break every cart read in that
    country. Here the failure is logged and the cart shows what was last
    assessed; checkout calls assess_basket_tax itself and still refuses.
    """

    try:
        assess_basket_tax(request, basket)
    except TaxRateVersionError:
        log.exception(
            "Couldn't assess the tax on basket %s; showing the last assessment",
            basket.id,
        )
        # The rollback undid what was saved, but not what locate_basket set on
        # this instance; reload so the cart's location matches its tax.
        basket.refresh_from_db(
            fields=[
                *basket.LOCATION_FIELDS,
                "tax_assessed_on",
                "tax_rate_version",
                "tax_location_flag_version",
            ]
        )


ANONYMOUS_BASKET_SESSION_KEY = "anonymous_basket_id"


def get_anonymous_basket_id(request, *, create=False):
    """
    Get the anonymous basket id stored in the request's session, minting one
    if requested and none exists yet.

    Kwargs:
        create (bool): mint and store a new id in the session if one isn't
            already present. Only pass True from call sites that are about to
            write to the basket - minting an id writes to the session, which
            forces a Set-Cookie header and defeats caching for anonymous page
            views that don't need one.
    """
    anonymous_id = request.session.get(ANONYMOUS_BASKET_SESSION_KEY)

    if anonymous_id is None and create:
        anonymous_id = str(uuid.uuid4())
        request.session[ANONYMOUS_BASKET_SESSION_KEY] = anonymous_id

    return anonymous_id


def establish_basket_for_request(request, *, for_update=False):
    """
    Get or create the basket for the current request, whether the requester
    is authenticated or anonymous.

    Kwargs:
        for_update (bool): re-fetch the basket with select_for_update() so it's
            locked for the remainder of the caller's transaction. Pass True
            when the caller is about to mutate basket contents.
    """
    if request.user.is_authenticated:
        basket = establish_basket(request)
    else:
        anonymous_id = get_anonymous_basket_id(request, create=True)
        basket, _ = Basket.objects.get_or_create(anonymous_id=anonymous_id)

    if for_update:
        basket = Basket.objects.select_for_update().get(pk=basket.pk)

    return basket


def claim_anonymous_basket(request):
    """
    Convert the anonymous basket identified by the current session into a
    basket for the now-authenticated request.user.

    If request.user already has a basket, it is discarded in favor of the
    anonymous basket - the anonymous basket reflects what was just shown on
    the cart page, and merging would silently change the price the user saw.

    Returns the claimed basket, or None if there's no anonymous basket to
    claim (e.g. an expired session).
    """
    anonymous_id = get_anonymous_basket_id(request, create=False)
    if anonymous_id is None:
        return None

    # The hooks run inside the claim's transaction, so a pre-update hook that
    # refuses the claim leaves both baskets (and the session) as they were.
    # Now that there's a user, the hooks may learn more (their profile).
    update = BasketUpdate(operation=BASKET_UPDATE_CLAIM)

    with transaction.atomic():
        try:
            anon_basket = Basket.objects.select_for_update().get(
                anonymous_id=anonymous_id
            )
        except Basket.DoesNotExist:
            return None

        run_basket_pre_update_hooks(request, anon_basket, update)

        Basket.objects.filter(user=request.user).exclude(pk=anon_basket.pk).delete()

        anon_basket.user = request.user
        anon_basket.anonymous_id = None
        anon_basket.save(update_fields=["user", "anonymous_id"])

        run_basket_post_update_hooks(request, anon_basket, update)

    del request.session[ANONYMOUS_BASKET_SESSION_KEY]

    apply_user_discounts(anon_basket)

    return anon_basket


def cull_anonymous_baskets():
    """
    Delete anonymous baskets that haven't been touched in a while (abandoned
    carts). A basket's anonymous_id is only reachable via its session cookie,
    so once that cookie could plausibly have expired there's no way for a
    basket to ever be claimed - it's safe to remove.
    """
    cutoff = now_in_utc() - timedelta(seconds=settings.ANONYMOUS_BASKET_CULL_AGE)

    Basket.objects.filter(anonymous_id__isnull=False, updated_on__lt=cutoff).delete()


def cull_stale_pending_orders():
    """
    Delete PendingOrders that are older than PENDING_ORDER_CULL_AGE_DAYS.
    Checkout creates a new PendingOrder each time, so abandoned checkouts
    leave these behind.

    Orders with any record of payment activity (transactions, Stripe events)
    are kept so they can still be resolved and audited, as are orders whose
    lines fund a discount redemption (those are protected). The transaction
    Stripe checkout records for its CheckoutSession before the learner pays
    doesn't count as payment activity, but that session is checked with Stripe
    before the order is deleted (see _check_stale_stripe_orders).
    """
    cutoff = now_in_utc() - timedelta(days=settings.PENDING_ORDER_CULL_AGE_DAYS)

    payment_transactions = Transaction.objects.filter(order=OuterRef("pk")).exclude(
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION
    )

    stale_orders = (
        PendingOrder.objects.filter(
            state=OrderStatus.PENDING,
            created_on__lt=cutoff,
            stripeeventlog__isnull=True,
        )
        .exclude(Exists(payment_transactions))
        .exclude(lines__funded_redemptions__isnull=False)
    )

    keep_ids = _check_stale_stripe_orders(
        stale_orders.filter(gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE)
    )

    _, deleted = stale_orders.exclude(id__in=keep_ids).delete()
    log.info("Culled stale pending orders: %s", deleted)


def _check_stale_stripe_orders(orders):  # noqa: C901
    """
    Check the CheckoutSession of each stale Stripe order with Stripe, so a
    paid order whose webhook never got processed isn't deleted.

    Only orders whose session was cancelled (or that have no session to check)
    can be deleted. Paid orders are fulfilled. Orders in any other state, or
    whose session couldn't be retrieved, are kept and checked again on the
    next run.

    Returns:
    - set of IDs of the orders to keep
    """
    session_ids = {
        txn.order_id: txn.data.get("id")
        for txn in Transaction.objects.filter(
            order__in=orders,
            reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
            data__object=STRIPE_OBJECT_CHECKOUT_SESSION,
        )
    }

    keep_ids = set()

    for order in orders:
        session_id = session_ids.get(order.id)

        if not session_id:
            continue

        try:
            session = process_stripe_checkout_session_status(session_id)
        except stripe.APIConnectionError:
            log.exception(
                "Stripe API connection error encountered checking order %s, can't continue.",
                order.reference_number,
            )
            raise
        except stripe.AuthenticationError:
            log.exception(
                "Stripe API authentication error encountered checking order %s, can't continue.",
                order.reference_number,
            )
            raise
        except stripe.PermissionError:
            log.exception(
                "Stripe API permission error encountered checking order %s, can't continue.",
                order.reference_number,
            )
            raise
        except stripe.RateLimitError:
            log.exception(
                "Hit Stripe rate limit checking order %s, can't continue.",
                order.reference_number,
            )
            raise
        except stripe.StripeError:
            log.exception(
                "StripeError encountered checking checkout session %s for stale order %s, can't continue",
                session_id,
                order.reference_number,
            )
            raise

        if session["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED:
            continue

        keep_ids.add(order.id)

        if session["status"] != STRIPE_OVERALL_CHECKOUT_STATUS_PAID:
            log.info(
                "Keeping stale order %s: CheckoutSession %s is %s",
                order.reference_number,
                session_id,
                session["status"],
            )
            continue

        # The row lock only works inside a transaction, and the Celery task
        # that runs this isn't in one.
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.id)
            if locked_order.state in [
                OrderStatus.FULFILLED,
                OrderStatus.CANCELED,
                OrderStatus.ERRORED,
                OrderStatus.REFUNDED,
                OrderStatus.DECLINED,
            ]:
                continue

            log.debug(
                "Stale order %s was paid in Stripe, fulfilling it",
                locked_order.reference_number,
            )
            fulfill_completed_order(locked_order, session["transaction"])

    return keep_ids


def refund_order(*, order_id: int = None, reference_number: str = None, **kwargs):  # noqa: RUF013
    """
    Refund a fulfilled order through the payment gateway the order was paid with
    (``order.gateway_type``, falling back to ECOMMERCE_DEFAULT_PAYMENT_GATEWAY).

    Args:
       order_id (int): Id of the order which is being refunded
       reference_number (str): Reference number of the order
       kwargs (dict): Other attributes: refund_amount, refund_reason, unenroll.
         CyberSource: if no refund_amount is provided, the amount from the
         Transaction obj is used.
         Stripe: only a full refund of order.total_price_paid is supported, so
         refund_amount must be omitted or equal to it.
         unenroll will never be performed if the refund fails. For a Stripe
         refund that is still pending, it happens later, when Stripe's webhook
         records the refund.

    Returns:
        tuple: (success, message). For a Stripe refund that Stripe hasn't
        finished yet, success is True and message is STRIPE_REFUND_PENDING_MESSAGE.
    """
    refund_amount = kwargs.get("refund_amount")
    refund_reason = kwargs.get("refund_reason", "")
    unenroll = kwargs.get("unenroll", False)
    message = ""
    if reference_number is not None:
        order = FulfilledOrder.objects.get(reference_number=reference_number)
    elif order_id is not None:
        order = FulfilledOrder.objects.get(pk=order_id)
    else:
        message = "Either order_id or reference_number is required to fetch the Order."
        log.error(message)
        return False, message
    if order.state != OrderStatus.FULFILLED:
        message = f"Order with order_id {order.id} is not in fulfilled state."
        log.error(message)
        return False, message

    gateway_type = order.gateway_type or settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY

    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
        order_recent_transaction = _get_stripe_payment_transaction(order)
    else:
        order_recent_transaction = order.transactions.first()

    if not order_recent_transaction:
        message = f"There is no associated transaction against order_id {order.id}"
        log.error(message)
        return False, message

    # Nothing was charged for a $0 order, so there's no processor transaction
    # to refund. Most of these are the course run orders made for a program
    # purchase, where the payment (and the refund) is on the program's order.
    if order.total_price_paid == 0:
        message = _zero_value_order_refund_message(order)
        log.error(message)
        return False, message

    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
        return _refund_via_stripe(
            order,
            order_recent_transaction,
            refund_amount=refund_amount,
            refund_reason=refund_reason,
            unenroll=unenroll,
        )

    return _refund_via_cybersource(
        order,
        order_recent_transaction,
        gateway_type=gateway_type,
        refund_amount=refund_amount,
        refund_reason=refund_reason,
        unenroll=unenroll,
    )


def _refund_via_cybersource(  # noqa: PLR0913
    order,
    order_recent_transaction,
    *,
    gateway_type,
    refund_amount,
    refund_reason,
    unenroll,
):
    """Refund an order through the gateway it was paid with (CyberSource data)."""
    message = ""
    transaction_dict = order_recent_transaction.data

    # Ensure the payment gateway can find the transaction ID — it may be stored
    # on the model field but absent from the raw data blob (e.g. legacy records).
    if "transaction_id" not in transaction_dict:
        transaction_dict = {
            **transaction_dict,
            "transaction_id": order_recent_transaction.transaction_id,
        }

    # Check for a PayPal payment - if there's one, we can't process it
    if "paypal_token" in transaction_dict:
        raise Exception(  # noqa: TRY002
            f"PayPal: Order {order.reference_number} contains a PayPal transaction. Please contact Finance to refund this order."  # noqa: EM102
        )

    # The refund amount can be different then the payment amount, so we override
    # that before PaymentGateway processing.
    # e.g. While refunding order from Django Admin we can select custom amount.
    if refund_amount:
        transaction_dict["req_amount"] = refund_amount

    refund_gateway_request = PaymentGateway.create_refund_request(
        gateway_type, transaction_dict
    )

    response = PaymentGateway.start_refund(
        gateway_type,
        refund_gateway_request,
    )

    if response.state not in REFUND_SUCCESS_STATES:
        log.error(
            "There was an error with the Refund API request %s",
            response.message,
        )
        # PaymentGateway didn't raise an exception and instead gave a Response but the response status was not
        # success so we manually rollback the transaction in this case.
        raise Exception(f"Payment gateway returned an error: {response.message}")  # noqa: EM102, TRY002

    # Record refund transaction with PaymentGateway's refund response
    record_order_refund(
        order,
        api_response_data=response.response_data,
        amount=transaction_dict["req_amount"],
        reason=refund_reason,
        unenroll=unenroll,
    )

    return True, message


def _refund_via_stripe(  # noqa: PLR0911
    order,
    order_recent_transaction,
    *,
    refund_amount,
    refund_reason,
    unenroll,
):
    """
    Refund the whole of a Stripe order through its PaymentIntent.

    Stripe may not finish the refund right away. If it hasn't, nothing is
    recorded here and (True, message) is returned; the refund.updated webhook
    (process_stripe_refund_updated) records it once it succeeds.

    Only full refunds are supported. The refund reason sent to Stripe is always
    the default (requested_by_customer); refund_reason is our own free-text
    reason and is only stored on the refund transaction.
    """
    transaction_dict = order_recent_transaction.data
    payment_intent_id = _stripe_payment_ids(transaction_dict).get("payment_intent")

    if not payment_intent_id:
        message = (
            f"Order {order.reference_number} has no Stripe PaymentIntent, so this "
            "type of payment can't be refunded through the payment gateway yet."
        )
        log.error(message)
        return False, message

    if refund_amount is not None and Decimal(str(refund_amount)) != Decimal(
        order.total_price_paid
    ):
        message = (
            f"Order {order.reference_number} was paid through Stripe, so only a "
            f"full refund of {order.total_price_paid} is supported (requested "
            f"{refund_amount})."
        )
        log.error(message)
        return False, message

    try:
        refund_gateway_request = PaymentGateway.create_refund_request(
            MITOL_PAYMENT_GATEWAY_STRIPE, transaction_dict
        )
        response = PaymentGateway.start_refund(
            MITOL_PAYMENT_GATEWAY_STRIPE, refund_gateway_request
        )
    except (stripe.StripeError, InvalidStripeCheckoutSessionError, ValueError) as exc:
        message = f"Stripe refund for order {order.reference_number} failed: {exc}"
        log.exception(message)
        return False, message

    if response.state == ProcessorResponse.STATE_PENDING:
        log.info(
            "Stripe refund %s for order %s is %s; waiting for Stripe's webhook",
            response.transaction_id,
            order.reference_number,
            response.response_code,
        )
        return True, STRIPE_REFUND_PENDING_MESSAGE

    if response.state != ProcessorResponse.STATE_ACCEPTED:
        message = f"Stripe refund for order {order.reference_number} was not successful: {response.message}"
        log.error(message)
        return False, message

    # The refund has happened in Stripe, so it's a success from here on. The
    # webhook may have recorded it already, so check under the order lock.
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.state == OrderStatus.REFUNDED:
            log.info(
                "Order %s was already recorded as refunded; not recording Stripe refund %s again",
                order.reference_number,
                response.transaction_id,
            )
            return True, ""

        record_order_refund(
            locked_order,
            api_response_data=response.response_data,
            amount=order.total_price_paid,
            reason=refund_reason,
            unenroll=unenroll,
        )

    return True, ""


def auto_refund_request(refund_request_id: int) -> tuple[bool, str]:
    """
    Refund the order behind a pending refund request when it qualifies for
    automatic approval (`Order.is_auto_refund_eligible`) and its payment can be
    refunded through the gateway, and mark the request approved. The learner is
    unenrolled, as on the Google Sheets path.

    The order row is locked while the request is checked and claimed
    (marked approved), and that is committed before the gateway is called, so
    concurrent or repeated runs see a non-pending request, or another request
    for the order already being refunded, and do nothing. The
    refund itself runs outside that transaction, so the refund record is
    committed as soon as the gateway responds. If the refund fails, the
    request goes back to pending for support.

    Returns:
        (auto_refunded, error): error is set only when a refund was attempted
        and failed; the request is then left pending for support.
    """
    with transaction.atomic():
        refund_request = RefundRequest.objects.get(pk=refund_request_id)
        order = Order.objects.select_for_update().get(pk=refund_request.order_id)
        # Re-read under the lock: another task may have decided it already.
        refund_request.refresh_from_db()
        if (
            refund_request.status != RefundRequestStatus.PENDING
            or not order.is_auto_refund_eligible
            # Admin-fulfilled, PayPal, custom-payment-method Stripe and $0
            # orders can't be refunded through the gateway, so they go to
            # support without an attempt.
            or order.total_price_paid <= 0
            or not _has_gateway_refundable_payment(order)
            # Claiming a request only protects that request. Another request
            # for this order already being refunded would double-refund it.
            or order.refund_requests.filter(status=RefundRequestStatus.APPROVED)
            .exclude(pk=refund_request.pk)
            .exists()
        ):
            return False, ""

        refund_request.status = RefundRequestStatus.APPROVED
        refund_request.save(update_fields=["status", "updated_on"])

    try:
        refunded, message = refund_order(
            order_id=order.id,
            refund_reason=f"Auto-approved refund request {refund_request.id}",
            unenroll=True,
        )
        if not refunded:
            raise Exception(message)  # noqa: TRY002, TRY301
        # A Stripe refund that's still pending at Stripe also returns success.
        # The request stays approved: the refund was approved and submitted, and
        # the webhook finishes recording it.
    except Exception as exc:
        log.exception(
            "Automatic refund failed for refund request %s; leaving it pending",
            refund_request_id,
        )
        refund_request.status = RefundRequestStatus.PENDING
        refund_request.save(update_fields=["status", "updated_on"])
        return False, str(exc)
    return True, ""


def find_paid_program_order_for_zero_value_order(order: Order) -> Order | None:
    """
    Find the order where the learner actually paid for the program.

    Buying a program costs money once, on the program's order. When the
    learner then enrolls in each course, the system also makes a $0 order for
    that course, just to record that they have a seat (see
    create_verified_program_course_run_order). To refund, you need the
    program's order, not the $0 course order. This finds it.

    The $0 order uses the program's 100% discount (see
    create_verified_program_discount), and that discount is how we know which
    program it came from. Matching on the course alone isn't enough: the
    course may be in more than one program the learner bought.

    Args:
    - order (Order): the $0 order
    Returns:
    - FulfilledOrder, the learner's order placed before this one that paid for
      that program, or None if there isn't exactly one
    """
    program_ctype = ContentType.objects.get_for_model(Program)
    program_ids = Product.objects.filter(
        content_type=program_ctype,
        discounts__discount__redemption_type=REDEMPTION_TYPE_INTERNAL,
        discounts__discount__order_redemptions__redeemed_order=order,
    ).values_list("object_id", flat=True)

    candidates = list(
        FulfilledOrder.objects.filter(
            purchaser=order.purchaser,
            state=OrderStatus.FULFILLED,
            created_on__lt=order.created_on,
            lines__purchased_content_type=program_ctype,
            lines__purchased_object_id__in=program_ids,
            lines__discounted_unit_price__gt=0,
        ).distinct()[:2]
    )

    return candidates[0] if len(candidates) == 1 else None


def _zero_value_order_refund_message(order: Order) -> str:
    """Explain why a $0 order can't be refunded, and what to refund instead."""
    message = f"Order {order.reference_number} is a $0 order, so there is no payment to refund."
    program_order = find_paid_program_order_for_zero_value_order(order)
    if not program_order:
        return message

    message += f" It was granted by program order {program_order.reference_number}"
    if _has_gateway_refundable_payment(program_order):
        return f"{message} - refund that order instead."
    return f"{message}, which has no payment gateway transaction to refund - Finance needs to refund it manually."


def _stripe_payment_ids(data: dict | None) -> dict:
    """
    Read the payment details out of Stripe payment transaction data.

    The data is either the checkout.session.completed Event (the session is in
    data.object) or a bare checkout.session. The PaymentIntent may be an ID or
    an expanded object.

    Returns:
    - dict: payment_intent (str|None), payment_status, amount_total and
      currency from the session; empty if the data isn't a checkout session
    """
    if not isinstance(data, dict):
        return {}

    session = data
    if data.get("object") == "event":
        session = (data.get("data") or {}).get("object")

    if (
        not isinstance(session, dict)
        or session.get("object") != STRIPE_OBJECT_CHECKOUT_SESSION
    ):
        return {}

    payment_intent = session.get("payment_intent")
    if isinstance(payment_intent, dict):
        payment_intent = payment_intent.get("id")

    return {
        "payment_intent": payment_intent or None,
        "payment_status": session.get("payment_status"),
        "amount_total": session.get("amount_total"),
        "currency": session.get("currency"),
    }


def _has_gateway_refundable_payment(order: Order) -> bool:
    """
    Whether refund_order can refund the order's payment through the gateway.

    What qualifies depends on the gateway the order was paid with.
    """
    gateway_type = order.gateway_type or settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY

    if gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
        payment = _get_stripe_payment_transaction(order)
        return _has_stripe_refundable_payment(payment.data if payment else {})

    payment = order.transactions.filter(
        transaction_type=TRANSACTION_TYPE_PAYMENT
    ).first()
    return _has_cybersource_refundable_payment(payment.data if payment else {})


def _get_stripe_payment_transaction(order: Order) -> Transaction | None:
    """
    Find the transaction that holds a Stripe order's completed payment.

    Checkout also logs the initial (unpaid) CheckoutSession as a payment
    transaction, so the oldest payment transaction isn't necessarily the paid
    one. This returns the newest one that is a refundable payment, or else the
    newest payment transaction.
    """
    payments = list(
        order.transactions.filter(transaction_type=TRANSACTION_TYPE_PAYMENT).order_by(
            "-pk"
        )
    )
    for payment in payments:
        if _has_stripe_refundable_payment(payment.data):
            return payment
    return payments[0] if payments else None


def _has_cybersource_refundable_payment(data: dict) -> bool:
    """
    Orders fulfilled administratively (ADMIN_FULFILLED_PAYMENT_DATA) and
    PayPal payments have no CyberSource transaction refund_order can use.
    """
    return (
        not data.get("is_administrative")
        and "paypal_token" not in data
        and "req_amount" in data
        and "req_currency" in data
    )


def _has_stripe_refundable_payment(data: dict) -> bool:
    """
    A Stripe payment is refundable when it's a checkout session with a
    PaymentIntent and a nonzero total. Payments without a PaymentIntent (custom
    payment methods) aren't supported yet.

    The session's stored payment_status isn't checked: orders are only
    fulfilled once Stripe reports the payment, and the stored snapshot can
    still say unpaid for a delayed payment method that settled before the
    webhook arrived.
    """
    if data.get("is_administrative"):
        return False

    ids = _stripe_payment_ids(data)
    return bool(ids.get("payment_intent") and (ids.get("amount_total") or 0) > 0)


def record_order_refund(
    order: Order,
    *,
    api_response_data: dict,
    amount,
    reason: str = "",
    unenroll: bool = False,
):
    """
    Record a refund that the payment processor has already completed.

    This moves the order into the refunded state, logs the refund transaction,
    and (optionally) queues the enrollment downgrade. It does not talk to the
    payment gateway - use refund_order if the refund still needs to be issued.

    Args:
    - order (Order): the fulfilled order that was refunded
    - api_response_data (dict): the processor's refund data; must have an "id"
    - amount (Decimal|str|float): the amount refunded
    - reason (str): the reason for the refund
    - unenroll (bool): downgrade the learner's enrollments for the order
    Returns:
    - Transaction: the refund transaction
    """

    refund_transaction = order.get_object_flow().refund(
        api_response_data=api_response_data,
        amount=amount,
        reason=reason,
    )

    # If unenroll requested, perform unenrollment after successful refund
    if unenroll:
        transaction.on_commit(lambda: perform_downgrade_from_order.delay(order.id))

    return refund_transaction


def _deactivate_refunded_enrollment(enrollment):
    """
    Deactivate one enrollment for a refund. If edX refuses the unenrollment,
    deactivate the local record anyway so the learner isn't left enrolled here.
    """
    if deactivate_run_enrollment(enrollment, ENROLL_CHANGE_STATUS_REFUNDED) is None:
        deactivate_run_enrollment(
            enrollment,
            ENROLL_CHANGE_STATUS_REFUNDED,
            keep_failed_enrollments=True,
        )


def _run_covered_by_other_purchase(order, run):
    """
    Whether the purchaser is still entitled to the run through a different
    fulfilled order: one that includes the run itself, or a program purchase
    whose program (or a nested one) contains the run's course.
    """
    for other in Order.objects.filter(
        purchaser=order.purchaser, state=OrderStatus.FULFILLED
    ).exclude(pk=order.pk):
        if run in other.purchased_runs:
            return True
        if any(
            program.courses_qset_recursive.filter(id=run.course_id).exists()
            for program in other.purchased_programs
        ):
            return True
    return False


def downgrade_learner_from_order(order_id):
    """
    Pulls the learner's enrollments from a specified order and downgrades them
    to audit. A run with no audit track is unenrolled instead. A run the learner
    is still entitled to through another fulfilled order or a fulfilled program
    purchase is left alone, and B2B-provisioned enrollments are never unenrolled
    here, since their contract governs them.
    """

    order = Order.objects.get(pk=order_id)

    # Only downgrade runs the learner still has an active enrollment in. If they
    # unenrolled themselves entirely (e.g. via the dashboard) before the refund
    # was processed, we leave their enrollment status alone rather than forcing
    # them back into the course as an audit learner. (See ticket #3696.)
    active_runs = [
        run
        for run in order.enrolled_paid_runs
        if CourseRunEnrollment.objects.filter(user=order.purchaser, run=run).exists()
        and not _run_covered_by_other_purchase(order, run)
    ]

    if not active_runs:
        return

    # Runs with no audit track have nothing to downgrade to, so the learner
    # should end up with no active enrollment rather than an audit one.
    audit_runs = [run for run in active_runs if run.has_free_audit]
    non_audit_runs = [run for run in active_runs if not run.has_free_audit]

    for run in non_audit_runs:
        # B2B-provisioned enrollments are governed by their contract, not by
        # this payment (same rule as the program refund path).
        for enrollment in CourseRunEnrollment.objects.filter(
            user=order.purchaser, run=run, b2b_contract__isnull=True
        ):
            _deactivate_refunded_enrollment(enrollment)

    if not audit_runs:
        return

    # Forcing the enrollment here - if the refund comes after the end date
    # for the course for whatever reason, we still want to revert the mode.
    # Downgrading only takes access away, and refunds are support-initiated
    # (e.g. from the refunds Google Sheet), so export compliance doesn't
    # apply. Skipping it records no compliance result, so the learner's next
    # self-service enrollment is screened as usual.
    create_run_enrollments(
        user=order.purchaser,
        runs=audit_runs,
        keep_failed_enrollments=True,
        mode=EDX_ENROLLMENT_AUDIT_MODE,
        change_status=ENROLL_CHANGE_STATUS_REFUNDED,
        skip_compliance_check=True,
        skip_country_block_check=True,
    )


def downgrade_enrollments_from_order(order_id):
    """
    Downgrade all enrollments tied to a refunded order back to audit (or
    unenroll them, where there is no audit track or nothing else covers them) -
    course-run enrollments (via downgrade_learner_from_order) and, for a
    program purchase, the ProgramEnrollment and the program's course-run
    enrollments that are verified only because of it (via
    downgrade_program_enrollment_and_verified_runs).

    An order only ever carries one purchasable-line kind in practice, so
    each branch is simply a no-op when its kind of line isn't present.
    """
    order = Order.objects.get(pk=order_id)

    downgrade_learner_from_order(order_id)

    for program in order.purchased_programs:
        downgrade_program_enrollment_and_verified_runs(order.purchaser, program)


def unenroll_learner_from_order(order_id):
    """
    A function that un-enrolls a learner from all the courses associated with specific order
    """
    order = Order.objects.get(pk=order_id)

    for run in order.enrolled_paid_runs:
        for enrollment in run.enrollments.filter(user=order.purchaser).all():
            with contextlib.suppress(ObjectDoesNotExist):
                _deactivate_refunded_enrollment(enrollment)


def _retrieve_pending_cybersource_orders(orders):
    """
    Retrieve the current status for CyberSource Secure Acceptance orders.

    For these, we look up the CyberSource order info in a batch and then sort
    them into buckets for further processing.
    """

    completed = {}
    cancelled = {}

    if len(orders) == 0:
        return (
            completed,
            cancelled,
        )

    order_refnos = [order.reference_number for order in orders]
    gateway = PaymentGateway.get_gateway_class(MITOL_PAYMENT_GATEWAY_CYBERSOURCE)

    results = gateway.find_and_get_transactions(order_refnos)

    if len(results.keys()) == 0:
        log.info("_retrieve_pending_cybersource_orders: No orders found to resolve.")
        return (
            completed,
            cancelled,
        )

    for payload in results.values():
        if int(payload["reason_code"]) == 100:  # noqa: PLR2004
            completed[payload["req_reference_number"]] = payload
        else:
            cancelled[payload["req_reference_number"]] = payload

    return (
        completed,
        cancelled,
    )


def _retrieve_pending_stripe_orders(orders):
    """
    Retrieve current status for Stripe orders.

    Stripe doesn't have a batch list, so retrieve status individually, and sort
    into the same buckets as _retrieve_pending_cybersource_orders. We must have
    a CheckoutSession stored for the order to be able to look it up later.
    """

    completed = {}
    cancelled = {}

    # We should be logging the initial checkout session in a specific way
    # (see generate_checkout_payload) so we can find those transactions for the
    # order. If there's not one then we skip it, so maybe it can be picked up
    # later in event processing.

    for order in orders:
        checkout_session_id = get_stripe_checkout_session_id(order)

        if not checkout_session_id:
            log.info(
                "Order %s (ref %s) has no apparent CheckoutSession logged.",
                order.id,
                order.reference_number,
            )
            continue

        checkout_session = process_stripe_checkout_session_status(checkout_session_id)

        if checkout_session["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED:
            cancelled[order.reference_number] = checkout_session["transaction"]
        elif checkout_session["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_PAID:
            completed[order.reference_number] = checkout_session["transaction"]

    return (
        completed,
        cancelled,
    )


def fulfill_order_from_cybersource_transaction(
    refno: str, transaction_id: str, *, skip_fulfillment: bool = False
):
    """
    Fulfill a Pending CyberSource order from a specific CyberSource transaction.

    check_and_process_pending_orders_for_resolution finds an order's
    transaction by searching CyberSource for its reference number. When that
    search can't find it, the transaction ID (from the CyberSource Business
    Center) can be used to fetch the transaction directly instead.

    Args:
    - refno: the order's reference number
    - transaction_id: the CyberSource transaction (request) ID
    Keyword Args:
    - skip_fulfillment: don't fulfill the order, just mark it as Fulfilled
    Returns:
    - Order, the fulfilled order
    Raises:
    - Order.DoesNotExist if there's no Pending CyberSource order with that
      reference number
    - ValueError if the transaction is for another order or wasn't successful
    """
    order = PendingOrder.objects.get(
        reference_number=refno,
        gateway_type=MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
        state=OrderStatus.PENDING,
    )

    gateway = PaymentGateway.get_gateway_class(MITOL_PAYMENT_GATEWAY_CYBERSOURCE)
    _, payload = gateway.get_transaction_details(transaction_id)

    if payload["req_reference_number"] != order.reference_number:
        msg = (
            f"Transaction {transaction_id} is for order "
            f"{payload['req_reference_number']}, not {order.reference_number}"
        )
        raise ValueError(msg)
    if int(payload["reason_code"]) != 100:  # noqa: PLR2004
        msg = (
            f"Transaction {transaction_id} wasn't successful "
            f"(reason code {payload['reason_code']})"
        )
        raise ValueError(msg)

    order.get_object_flow().fulfill(payload, skip_fulfillment=skip_fulfillment)
    sync_hubspot_deal(order)
    log.info(
        "Fulfilled order %s from transaction %s.",
        order.reference_number,
        transaction_id,
    )
    return order


def check_and_process_pending_orders_for_resolution(
    refnos: list[str], *, check_status: bool = True, skip_fulfillment: bool = False
):
    """
    Checks pending orders for resolution. By default, this will pull all the
    pending orders that are in the system.

    Args:
    - refnos: list of reference numbers to check - empty list to check all Pending
    Keyword Args:
    - check_status: get the status of the order from the payment processor (default True)
    - skip_fulfillment: don't fulfill the order, just mark it as Fulfilled
    Returns:
    - Tuple of counts: fulfilled count, cancelled count, error count

    """

    fulfilled_count = cancel_count = error_count = 0

    if len(refnos) > 0:
        pending_orders = PendingOrder.objects.filter(
            state=OrderStatus.PENDING, reference_number__in=refnos
        )
    else:
        pending_orders = PendingOrder.objects.filter(state=OrderStatus.PENDING)

    if len(pending_orders) == 0:
        return (0, 0, 0)

    log.info("Resolving %s orders", len(pending_orders))

    if check_status:
        cs_gateway_orders = [
            pending_order
            for pending_order in pending_orders
            if pending_order.gateway_type == MITOL_PAYMENT_GATEWAY_CYBERSOURCE
        ]
        stripe_gateway_orders = [
            pending_order
            for pending_order in pending_orders
            if pending_order.gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE
        ]

        cs_success, cs_cancel = _retrieve_pending_cybersource_orders(cs_gateway_orders)
        stripe_success, stripe_cancel = _retrieve_pending_stripe_orders(
            stripe_gateway_orders
        )

        success_orders = {**cs_success, **stripe_success}
        cancel_orders = {**cs_cancel, **stripe_cancel}
    else:
        cancel_orders = {}
        success_orders = {}
        for order in pending_orders:
            success_orders[order.reference_number] = ADMIN_FULFILLED_PAYMENT_DATA

    for refno, payload in success_orders.items():
        try:
            order = PendingOrder.objects.filter(
                state=OrderStatus.PENDING,
                reference_number=refno,
            ).get()
            order_flow = order.get_object_flow()
            order_flow.fulfill(payload, skip_fulfillment=skip_fulfillment)
            sync_hubspot_deal(order)
            fulfilled_count += 1

            log.info("Fulfilled order %s.", order.reference_number)
        except Exception:  # noqa: PERF203
            log.exception(
                "Couldn't process pending order for fulfillment %s",
                refno,
            )
            error_count += 1

    for refno, payload in cancel_orders.items():
        try:
            order = PendingOrder.objects.filter(
                state=OrderStatus.PENDING,
                reference_number=refno,
            ).get()
            order_flow = order.get_object_flow()
            order_flow.cancel(api_response_data=payload)
            sync_hubspot_deal(order)
            cancel_count += 1

            log.info("Cancelled order %s.", order.reference_number)
        except Exception:  # noqa: PERF203
            log.exception(
                "Couldn't process pending order for cancellation %s",
                refno,
            )
            error_count += 1

    return (fulfilled_count, cancel_count, error_count)


def check_for_duplicate_discount_redemptions():
    """
    Checks for multiple redemptions for discount codes, and makes noise if
    there are any.

    For discounts that are one-time or one-time-per-user redemptions, there's a
    possibility that the code can be redeemed more than once. This will check
    for that and log an error naming the discount and the orders to review.
    (This can happen if the code is entered into two orders and those orders are
    completed simultaneously.) Only redemptions on fulfilled orders count.

    The log names the discount and learner by ID rather than code and username:
    a one-time-per-user code stays redeemable by other learners.

    Returns:
    - List of the IDs of the discounts redeemed more than once
    """
    fulfilled = DiscountRedemption.objects.filter(
        redeemed_order__state=OrderStatus.FULFILLED
    )
    one_time = (
        fulfilled.filter(redeemed_discount__redemption_type=REDEMPTION_TYPE_ONE_TIME)
        .values("redeemed_discount")
        .annotate(
            redemptions=Count("id"),
            orders=ArrayAgg("redeemed_order__reference_number", distinct=True),
        )
        .filter(redemptions__gt=1)
        .order_by("redeemed_discount")
    )
    per_user = (
        fulfilled.filter(
            redeemed_discount__redemption_type=REDEMPTION_TYPE_ONE_TIME_PER_USER
        )
        .values("redeemed_discount", "redeemed_by")
        .annotate(
            redemptions=Count("id"),
            orders=ArrayAgg("redeemed_order__reference_number", distinct=True),
        )
        .filter(redemptions__gt=1)
        .order_by("redeemed_discount", "redeemed_by")
    )

    flagged = []
    for duplicate in one_time:
        log.error(
            "Discount %s is a one-time discount redeemed more than once, on "
            "fulfilled orders %s; review manually.",
            duplicate["redeemed_discount"],
            ", ".join(sorted(duplicate["orders"])),
        )
        flagged.append(duplicate["redeemed_discount"])

    for duplicate in per_user:
        log.error(
            "Discount %s is a one-time-per-user discount that user %s redeemed "
            "more than once, on fulfilled orders %s; review manually.",
            duplicate["redeemed_discount"],
            duplicate["redeemed_by"],
            ", ".join(sorted(duplicate["orders"])),
        )
        if duplicate["redeemed_discount"] not in flagged:
            flagged.append(duplicate["redeemed_discount"])

    return flagged


def check_for_double_spent_sources():
    """
    The safety net behind OrderFlow.fulfill's source check: log every source
    line funding a fulfilled paid-amount-off redemption on more than one order,
    naming the orders to review.

    Returns:
    - List of the double-spent source line IDs
    """
    double_spent = double_spent_source_line_ids()
    for source_line_id in double_spent:
        reference_numbers = (
            fulfilled_paid_amount_off_redemptions()
            .filter(source_line_id=source_line_id)
            .order_by("redeemed_order__reference_number")
            .values_list("redeemed_order__reference_number", flat=True)
            .distinct()
        )
        log.error(
            "Line %s funds fulfilled paid-amount-off redemptions on more than one "
            "order (%s); review manually.",
            source_line_id,
            ", ".join(reference_numbers),
        )

    return double_spent


def _coerce_supplied_date(value):
    """
    Normalize a date reaching generate_discount_code either as a management
    command's raw string or as a datetime BulkDiscountSerializer already parsed.
    """
    if value is None or isinstance(value, datetime):
        return value

    return parse_supplied_date(value)


def generate_discount_code(**kwargs):  # noqa: C901
    """
    Generates a discount code (or a batch of discount codes) as specified by the
    arguments passed.

    Note that the prefix argument will not add any characters between it and the
    UUID - if you want one (the convention is a -), you need to ensure it's
    there in the prefix (and that counts against the limit)

    If you specify redemption_type, specifying one_time or once_per_user will not be
    honored.

    Keyword Args:
    * discount_type - one of the valid discount types
    * payment_type - one of the valid payment types
    * redemption_type - one of the valid redemption types (overrules use of the flags)
    * amount - the value of the discount
    * one_time - boolean; discount can only be redeemed once
    * once_per_user - boolean; discount can only be redeemed once per user
    * activates - date to activate
    * expires - date to expire the code
    * prefix - prefix to append to generated codes (max 63 characters)
    * count - how many codes to generate from prefix; defaults to 1
    * codes - the exact codes to create, instead of generating from a prefix

    Returns:
    * List of generated codes, with the following fields:
      code, type, amount, expiration_date

    """
    discount_type = kwargs["discount_type"]
    redemption_type = REDEMPTION_TYPE_UNLIMITED
    payment_type = kwargs["payment_type"]
    amount = Decimal(kwargs["amount"])

    if kwargs["discount_type"] not in ALL_DISCOUNT_TYPES:
        raise Exception(f"Discount type {kwargs['discount_type']} is not valid.")  # noqa: EM102, TRY002

    if payment_type not in ALL_PAYMENT_TYPES:
        raise Exception(f"Payment type {payment_type} is not valid.")  # noqa: EM102, TRY002

    if kwargs["discount_type"] == DISCOUNT_TYPE_PERCENT_OFF and amount > 100:  # noqa: PLR2004
        raise Exception(  # noqa: TRY002
            f"Discount amount {amount} not valid for discount type {DISCOUNT_TYPE_PERCENT_OFF}."  # noqa: EM102
        )

    count = kwargs.get("count")
    prefix = kwargs.get("prefix")
    codes = kwargs.get("codes")

    # A caller either names the codes to create or asks for some to be generated
    # from a prefix. Honoring both at once has no unambiguous reading, so they are
    # mutually exclusive, and count only means anything in the generated case.
    if bool(codes) == bool(prefix):
        msg = "Supply either codes, or a prefix to generate them from."
        raise Exception(msg)  # noqa: TRY002

    if codes:
        if count is not None:
            msg = "count applies only when generating codes from a prefix."
            raise Exception(msg)  # noqa: TRY002

        codes_to_generate = codes
    else:
        count = 1 if count is None else count

        if count < 1:
            msg = f"count must be at least 1, got {count}."
            raise Exception(msg)  # noqa: TRY002

        # upped the discount code limit to 100 characters - this used to be 13 (50 - 37 for the UUID)
        if len(prefix) > 63:  # noqa: PLR2004
            msg = f"Prefix {prefix} is {len(prefix)} - prefixes must be 63 characters or less."
            raise Exception(msg)  # noqa: TRY002

        codes_to_generate = [f"{prefix}{uuid.uuid4()}" for _ in range(count)]

    if kwargs.get("one_time"):
        redemption_type = REDEMPTION_TYPE_ONE_TIME

    if kwargs.get("once_per_user"):
        redemption_type = REDEMPTION_TYPE_ONE_TIME_PER_USER

    if (
        "redemption_type" in kwargs
        and kwargs["redemption_type"] in ALL_REDEMPTION_TYPES
    ):
        redemption_type = kwargs["redemption_type"]

    expiration_date = _coerce_supplied_date(kwargs.get("expires"))
    activation_date = _coerce_supplied_date(kwargs.get("activates"))

    generated_codes = []

    for code_to_generate in codes_to_generate:
        discount = Discount.objects.create(
            discount_type=discount_type,
            redemption_type=redemption_type,
            payment_type=payment_type,
            expiration_date=expiration_date,
            activation_date=activation_date,
            discount_code=code_to_generate,
            amount=amount,
            is_bulk=True,
        )

        generated_codes.append(discount)

    return generated_codes


def _active_discounts() -> QuerySet[Discount]:
    """Every discount inside its activation and expiration window right now."""
    now = now_in_utc()
    return Discount.objects.filter(
        Q(activation_date__lte=now) | Q(activation_date=None),
        Q(expiration_date__gt=now) | Q(expiration_date=None),
    )


def _discounts_offered(flexible_price_discounts) -> QuerySet[Discount]:
    """
    Every active discount that may apply to a learner on its own: the automatic
    ones and ``flexible_price_discounts``, the financial-assistance tier
    discounts already determined for the products in question. A UserDiscount
    row doesn't put a discount on this list; it only limits who may redeem one.

    A tier discount carries no product links, so naming its id is what offers
    it for the product it was determined for and no other.

    Offered is not the same as applicable: an automatic discount may also carry
    UserDiscount rows naming other learners, and product scope, redemption
    limits and the program-child-purchase source are all still open. Callers
    narrow from here.
    """
    return _active_discounts().filter(
        Q(automatic=True)
        | Q(pk__in=[discount.id for discount in flexible_price_discounts])
    )


@dataclass(frozen=True)
class UserPriceQuote:
    """
    What this user pays for one product, and why.

    ``flexible_price_discount`` is the learner's approved financial assistance
    discount whether or not it won the price -- a tier whose redemptions are
    spent, one another candidate undercuts, and the top tier that prices at
    list all still answer "is this learner approved for aid", which is a
    different question from what checkout charges.

    ``source_line`` is the prior purchase a winning paid-amount-off discount
    spends, so the caller can name the credit without resolving it again.
    """

    discount: Discount | None
    price: Decimal
    flexible_price_discount: Discount | None
    source_line: Line | None


def quote_user_price(product, user) -> UserPriceQuote:
    """
    What checkout charges ``user`` for ``product``.

    The cheapest applicable discount wins, which is the rule
    apply_discount_to_basket applies: it keeps a candidate only when the
    candidate prices an item at or below the applied price, so no class of
    discount outranks another.

    The price therefore agrees with what the basket charges for the
    single-item baskets checkout builds; only the discount named can differ,
    in two ways. On an exact tie the basket keeps whichever discount it applied
    last while this names the lowest id. And a discount that beats no other
    candidate but still quotes the list price is recorded on the basket, while
    this reports no discount, because the basket's price is the discount's
    price capped at the list price.

    Applicability restates is_valid_for_basket for a single product: the
    discount is inside its window, in scope for the product, offered to this
    learner rather than tied to another, inside its redemption limits, and --
    for a program-child-purchase discount -- backed by an unconsumed
    qualifying prior purchase. The first three are the candidate query;
    discount_product enforces the rest.

    The work is bounded by the discounts that can price this product, not by
    anything about the request. Checkout's own bound is looser: it checks every
    discount on offer to the learner, in scope for the basket or not.

    Args:
        product (Product): the product to price
        user (User or None): the learner, or None/anonymous for list price
    Returns:
        UserPriceQuote
    """
    if user is None or user.is_anonymous:
        return UserPriceQuote(
            discount=None,
            price=product.price,
            flexible_price_discount=None,
            source_line=None,
        )

    finaid = determine_courseware_flexible_price_discount(product, user)
    candidates = (
        _discounts_offered([finaid] if finaid else [])
        .filter(
            # A discount carrying DiscountProduct rows applies only to the
            # products named by them; one carrying none applies to everything.
            # Scoping in SQL rather than per candidate is what keeps the cost
            # independent of how many discounts are live for other products.
            Q(products__isnull=True) | Q(products__product=product)
        )
        .filter(
            # A discount carrying UserDiscount rows is offered only to the
            # users named by them. This excludes an automatic discount whose
            # allow list leaves this learner out; eligibility_for enforces the
            # same rule, this just keeps such discounts out of the loop.
            Q(user_discount_discount__isnull=True)
            | Q(user_discount_discount__user=user)
        )
        .distinct()
        # Ordering is what makes a price tie resolve on the lowest id rather
        # than on however the database returned the rows.
        .order_by("id")
    )

    best, best_price = None, product.price
    for discount in candidates:
        price = discount.discount_product(product, user)
        if price is not None and price < best_price:
            best, best_price = discount, price
    return UserPriceQuote(
        discount=best,
        price=best_price,
        flexible_price_discount=finaid,
        # discount_product resolves a paid-amount-off winner's source to price
        # it and discards the line; resolving that one discount a second time
        # is cheaper than threading the line out through every pricing caller.
        source_line=source_line_for(best, user, [product]) if best else None,
    )


def get_auto_apply_discounts_for_basket(basket_id: int) -> QuerySet[Discount]:
    """
    Get the auto-apply discounts that can be applied to a basket.

    This includes the financial assistant discounts for the user and products,
    if there are any, since those are also automatically applied regardless of
    the flag on the discount. This does not include B2B discounts because those
    are applied in a different manner - either through a separate API, or by the
    learner via the cart interface.

    Args:
        basket_id (int): The ID of the basket to get the auto-apply discounts for.

    Returns:
        QuerySet: The auto-apply discounts that can be applied to the basket.
    """
    basket = Basket.objects.get(pk=basket_id)
    flexible_price_discounts = [
        discount
        for product in basket.get_products()
        if (
            discount := determine_courseware_flexible_price_discount(
                product, basket.user
            )
        )
    ]
    return _discounts_offered(flexible_price_discounts)


def apply_discount_to_basket(
    basket: Basket, discount: Discount, *, allow_finaid=False
) -> DiscountApplication:
    """
    Apply a discount to a basket.

    Discount application is subject to rules:
    - The discount itself must be valid on its face (inside its
      activation/expiration window, applies to products, open to this user
      under its UserDiscount allow list (if it has one), within its
      redemption limits, and -- for a
      program-child-purchase discount -- the learner still holds an unconsumed
      qualifying prior purchase among the basket's products)
    - The discount is not a discount marked as financial assistance
      (``payment_type``), unless allow_finaid is set
    - The discount prices some basket item at or below that item's current
      discounted price (comparing line totals, so quantity counts)
    - The discount doesn't replace a contract's code while a basket item is
      tied to that contract, unless it's a code for the same contract: checkout
      rejects an item tied to a paid contract without its code
      (``b2b.api.validate_basket_for_b2b_purchase``)

    For the single-item baskets checkout builds -- ``_create_basket_from_product``
    and ``create_basket_with_products`` in ecommerce/views/v0 empty the basket
    before adding, unless ENABLE_MULTIPLE_CART_ITEMS is on, which it is not by
    default -- the cheapest applicable discount wins whatever order the
    candidates arrive in, except that a tied contract's code stays (bullet 4):
    otherwise no class of discount outranks another, so a financial assistance
    tier discount, an automatic discount and a typed-in
    code all compete on price alone, and a candidate that ties the applied price
    replaces it, which is why the basket view applies the code the learner typed
    in last. Those views tie an item to a contract only after every other
    discount is applied. With several items bullet 3 applies as written: a
    candidate is kept when it prices *some* item at or below the applied price,
    so which candidates survive, and the basket total, depend on the order they
    arrive in.

    This function is not for use with B2B or verified program enrollment code
    redemption. Those use cases have their own redemption code paths because
    they need different verification steps.

    Args:
        discount (Discount): The Discount to apply to the basket.
    Keyword Args:
        allow_finaid (bool): Allow a financial assistance discount through.
    Returns:
        DiscountApplication: APPLIED if the basket now carries the discount,
        NOT_VALID if it failed bullet 1 or 2, NOT_BETTER if it failed bullet 3,
        CONTRACT_CODE_KEPT if it failed bullet 4.
    """

    with transaction.atomic():
        # Lock the basket before reading or writing its discounts. Tax
        # assessment and fulfillment take it before touching the discounts, so
        # taking it after the discount row could deadlock with them.
        lock_basket(basket)

        if not discount.is_valid_for_basket(basket, allow_finaid=allow_finaid):
            return DiscountApplication.NOT_VALID

        if (
            basket.discounts.filter(
                redeemed_discount__b2b_contract__in=basket.basket_items.values(
                    "b2b_contract"
                )
            )
            .exclude(redeemed_discount__b2b_contract=discount.b2b_contract_id)
            .exists()
        ):
            return DiscountApplication.CONTRACT_CODE_KEPT

        defaults = {
            "redeemed_discount": discount,
            "redemption_date": now_in_utc(),
        }

        if basket.discounts.count() > 0 and basket.basket_items.count() > 0:
            found_better = False

            for item in basket.basket_items.all():
                test_price = discount.discount_product(item.product, basket.user)
                # test_price is a unit price; discounted_price is the line total.
                if (
                    test_price is not None
                    and item.discounted_price >= test_price * item.quantity
                ):
                    found_better = True
                    break

            if not found_better:
                return DiscountApplication.NOT_BETTER

        BasketDiscount.objects.update_or_create(
            redeemed_by=basket.user,
            redeemed_basket=basket,
            defaults=defaults,
            create_defaults=defaults,
        )
        return DiscountApplication.APPLIED


def create_verified_program_discount(program):
    """
    Create discount (enrollment) codes for a program.

    When a learner buys a program, they need to be able to get verified enrollments
    in the courses that are in the program. We generally do this with enrollment
    codes - this creates one for the program that is set up to make the order
    zero-value, so the learner doesn't have to pay for upgraded enrollments.

    This creates a single 100%-off discount with the "internal" redemption type
    and no redemption cap: learners cannot redeem it, and it prices whatever the
    verified-enrollment flow attaches it to. Callers are responsible for
    checking the run belongs to the program before attaching it.

    If a discount already exists for this purpose, this will return it.

    Args:
    - program (Program): the program to create a discount for
    Returns:
    - Discount, the discount that was created
    """

    content_type = ContentType.objects.get_for_model(program)
    product = Product.objects.filter(
        content_type=content_type, object_id=program.id
    ).get()

    existing_discount_qs = Discount.objects.filter(
        Q(activation_date__isnull=True) | Q(activation_date__lte=now_in_utc()),
        Q(expiration_date__isnull=True) | Q(expiration_date__gte=now_in_utc()),
        products__product=product,
        redemption_type=REDEMPTION_TYPE_INTERNAL,
        discount_type=DISCOUNT_TYPE_PERCENT_OFF,
        amount=100,
    )

    if existing_discount_qs.exists():
        return existing_discount_qs.last()

    discount = Discount.objects.create(
        amount=Decimal(100),
        automatic=False,
        discount_type=DISCOUNT_TYPE_PERCENT_OFF,
        redemption_type=REDEMPTION_TYPE_INTERNAL,
        payment_type=PAYMENT_TYPE_SALES,
        discount_code=Discount.make_program_discount_code(program.readable_id),
        is_bulk=True,
    )

    DiscountProduct.objects.create(discount=discount, product=product)

    return discount


def _get_verified_program_course_run_product_and_discount(user, courserun, program):
    """
    Validate an upgraded-program course run enrollment and return what's needed
    to make its zero-value order.

    Args:
    - user: The learner.
    - courserun: The course run to purchase.
    - program: The program the learner has an upgraded enrollment in.
    Returns:
    - tuple of (Product, Discount): the run's active product and the program's
      internal discount
    Raises:
    - VerifiedProgramNoEnrollmentError if the learner doesn't have a program
      enrollment
    - VerifiedProgramCourseNotInProgramError if the run's course is not in the
      program's requirements
    - VerifiedProgramNoProductError if the run has no active Product to purchase
    """

    if not program.enrollments.filter(
        user=user, enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE, active=True
    ).exists():
        msg = f"No upgraded enrollment for {user} for program {program}"
        raise VerifiedProgramNoEnrollmentError(msg)

    # The program's internal discount prices whatever it is attached to, so
    # membership is decided here, against the current requirements tree.
    if not program.courses_qset.filter(courseruns=courserun).exists():
        msg = f"Course run {courserun} is not in program {program}"
        raise VerifiedProgramCourseNotInProgramError(msg)

    cr_ctype = ContentType.objects.get_for_model(courserun)
    try:
        product = Product.objects.filter(
            content_type=cr_ctype, object_id=courserun.id, is_active=True
        ).get()
    except Product.DoesNotExist as exc:
        msg = f"No active product for course run {courserun}"
        raise VerifiedProgramNoProductError(msg) from exc

    try:
        discount = create_verified_program_discount(program)
    except Product.DoesNotExist as exc:
        msg = f"No active product for program {program}"
        raise VerifiedProgramNoProductError(msg) from exc

    return product, discount


def create_verified_program_course_run_order(
    user, courserun, program, *, order_only=False
):
    """
    Create a verified course run enrollment, backed by a zero-value order, for
    a learner with an upgraded enrollment in the program.

    This is the same order create_verified_program_course_run_enrollment makes,
    but built straight from the run's product rather than through the user's
    basket and checkout, so it needs no request and leaves the basket alone.
    That makes it safe to call while another order is being fulfilled (e.g.
    from the process_transaction_line hook when the program is purchased).

    Fulfilling the order runs the usual line hooks, which create the verified
    enrollment and the PaidCourseRun.

    With order_only, the line hooks are skipped and the learner's existing
    enrollment is left untouched: no edX call, no enrollment email, and none of
    the country-block or export-compliance checks. The order is fulfilled and
    the PaidCourseRun recorded directly. This is for giving an enrollment that
    is already verified the order it should have had.

    Args:
    - user: The learner.
    - courserun: The course run to purchase.
    - program: The program to use.
    - order_only: Only create the order and PaidCourseRun; the learner must
      already have an enrollment in the run.
    Returns:
    - CourseRunEnrollment
    Raises:
    - VerifiedProgramNoEnrollmentError if the learner doesn't have a program
      enrollment
    - VerifiedProgramCourseNotInProgramError if the run's course is not in the
      program's requirements
    - VerifiedProgramNoProductError if the run has no active Product to purchase
    - VerifiedProgramInvalidOrderError if the order isn't zero value, or doesn't
      get fulfilled
    """

    product, discount = _get_verified_program_course_run_product_and_discount(
        user, courserun, program
    )

    with transaction.atomic():
        try:
            order = PendingOrder.create_from_product(product, user, discount)
        except ValueError as exc:
            msg = f"Product {product} selected to upgrade enrollment for {user} is invalid"
            raise VerifiedProgramInvalidOrderError(msg) from exc

        if order.total_price_paid > 0:
            msg = f"Order {order.reference_number} for {user} is not zero-value"
            raise VerifiedProgramInvalidOrderError(msg)

        fulfill_completed_order(
            order,
            payment_data=ZERO_PAYMENT_DATA,
            skip_receipt=True,
            skip_fulfillment=order_only,
        )

        order.refresh_from_db()
        if order.state != OrderStatus.FULFILLED:
            msg = f"Order {order.reference_number} for {user} was not fulfilled"
            raise VerifiedProgramInvalidOrderError(msg)

        if order_only:
            PaidCourseRun.objects.get_or_create(
                user=user, course_run=courserun, order=order
            )

    return courserun.enrollments.filter(user=user).get()


def _is_course_run_paid_for(user, courserun, *, program_entitled):
    """
    Whether the learner holds a fulfilled order for the run that still counts.

    An order counts unless it was made free by a program's internal discount
    (a program entitlement). That one counts only if program_entitled is set or
    the learner still holds a fulfilled program purchase that includes the
    run's course, since refunding a program leaves those orders fulfilled.
    """
    paid_runs = PaidCourseRun.fulfilled_for(user, courserun)
    if paid_runs.exclude(
        order__discounts__redeemed_discount__redemption_type=REDEMPTION_TYPE_INTERNAL
    ).exists():
        return True
    if not paid_runs.exists():
        return False
    if program_entitled:
        return True
    return any(
        paid_program.program.courses_qset_recursive.filter(
            id=courserun.course_id
        ).exists()
        for paid_program in PaidProgram.objects.filter(
            user=user, order__state=OrderStatus.FULFILLED
        ).select_related("program")
    )


def restore_paid_course_run_enrollment(user, courserun, *, program_entitled=False):
    """
    Restore the verified enrollment a learner already paid for.

    A learner can hold a fulfilled order for a run while their enrollment in it
    is no longer verified (e.g. it was set to audit). Checkout refuses a second
    order for the run as a duplicate, so an upgrade would fail; this re-enrolls
    them as verified against the existing order instead.

    Nothing is restored when:
    - the run can't be upgraded (e.g. its upgrade deadline has passed)
    - the existing enrollment is inactive or deferred: a deferral keeps the
      payment for a later run, and an inactive enrollment should go through
      the normal enrollment checks
    - the only order for the run came free with a program the learner no
      longer holds: refunding a program leaves those orders fulfilled, so they
      don't prove the run is still paid for

    Args:
    - user: The learner.
    - courserun: The course run.
    Kwargs:
    - program_entitled: the caller has checked that the learner holds a
      verified enrollment in a program that includes the run, so an order that
      came free with a program counts as paid
    Returns:
    - CourseRunEnrollment, or None if there's nothing to restore
    Raises:
    - CountryBlockedError or ExportComplianceError if the enrollment is blocked
    """
    if (
        not _is_course_run_paid_for(user, courserun, program_entitled=program_entitled)
        or not courserun.is_upgradable
    ):
        return None

    existing = CourseRunEnrollment.all_objects.filter(user=user, run=courserun).first()
    if existing is not None and (
        not existing.active or existing.change_status == ENROLL_CHANGE_STATUS_DEFERRED
    ):
        return None
    if (
        existing is not None
        and existing.enrollment_mode == EDX_ENROLLMENT_VERIFIED_MODE
    ):
        # Nothing to restore; don't re-run the enrollment (edX call, email).
        return existing

    log.info(
        "User %s already paid for %s; restoring the verified enrollment",
        user.id,
        courserun.courseware_id,
    )
    enrollments, _ = create_run_enrollments(
        user,
        [courserun],
        mode=EDX_ENROLLMENT_VERIFIED_MODE,
        keep_failed_enrollments=True,
    )
    if not enrollments:
        return None
    restored = enrollments[0]
    if not restored.edx_enrolled and restored.edx_enrollment_retry_count:
        # The edX call failed. The enrollment may have used up its repair
        # retries while it was on audit, so give the verified sync a fresh start.
        restored.edx_enrollment_retry_count = 0
        restored.save(update_fields=["edx_enrollment_retry_count"])
    return restored


def create_verified_program_course_run_enrollment(request, courserun, program):
    """
    Create a verified course run enrollment in a course that is associated with
    a program for the specified learner.

    If the learner has an upgraded enrollment in the program, and they're enrolling
    in a course run that's for a course within the program, they'll need a
    matching verified enrollment in the course run too. We want verified
    enrollments to have corresponding orders within the system. So, this takes
    the user, run, and program and creates an order and fulfills it.

    Because the learner has already paid for the program, though, we need to make
    sure they're not paying for the run again. So, the order should be a
    zero-value one. This will use a discount code for this - if we don't have one
    already, then we will make one on the fly for the program, and then apply it
    to the order.

    Courses can belong to multiple programs, so the program must be specified
    so the function can verify the user's program enrollment.

    Args:
    - request: The incoming HTTP request.
    - courserun: The course run to purchase.
    - program: The program to use.
    Returns:
    - CourseRunEnrollment
    Raises:
    - VerifiedProgramNoEnrollmentError if the learner doesn't have a program
      enrollment
    - VerifiedProgramCourseNotInProgramError if the run's course is not in the
      program's requirements
    - VerifiedProgramNoProductError if the run has no active Product to purchase
    - VerifiedProgramInvalidBasketError if the basket isn't zero value
    - VerifiedProgramInvalidOrderError if the order doesn't get processed through
    """

    product, discount = _get_verified_program_course_run_product_and_discount(
        request.user, courserun, program
    )

    restored = restore_paid_course_run_enrollment(
        request.user, courserun, program_entitled=True
    )
    if restored is not None:
        return restored

    basket = establish_basket(request)

    # Clearing the basket and adding the product is one change: if a hook
    # refuses the product, the basket keeps what it had. Do it under the
    # basket's lock, so a concurrent change to the basket can't land in between.
    with transaction.atomic():
        lock_basket(basket)

        if basket.basket_items.count() > 0:
            # Stuff in the basket - clear it out first.
            basket.basket_items.all().delete()
            basket.discounts.all().delete()

        add_product_to_basket(request, basket, product)
        BasketDiscount.objects.create(
            redemption_date=now_in_utc(),
            redeemed_by=request.user,
            redeemed_discount=discount,
            redeemed_basket=basket,
        )

    # Sync with HubSpot for CourseRun and Program products
    sync_hubspot_cart_add(
        request.user,
        product,
        is_uai=is_uai_course_run(product.purchasable_object),
        is_xpro=is_xpro_course_run(product.purchasable_object),
    )

    if Decimal(
        sum([basket_item.discounted_price for basket_item in basket.basket_items.all()])
    ) > Decimal(0):
        # For some reason the basket's not zero-value.
        msg = f"Basket for {request.user} is not zero-value"
        raise VerifiedProgramInvalidBasketError(msg)

    processed_order = generate_checkout_payload(
        request,
        basket=basket,
        skip_discount_check=True,
        skip_receipt=True,
        raise_compliance_data_errors=True,
    )

    if "no_checkout" not in processed_order:
        # It didn't just clear the order so something went wrong
        raise VerifiedProgramInvalidOrderError

    return courserun.enrollments.filter(user=request.user).get()


def log_stripe_event(event, *, order: Order | None = None):
    """Log a Stripe event."""

    return StripeEventLog.objects.create(
        event_id=event.id, event_data=event.to_dict(for_json=True), related_order=order
    )


def process_stripe_checkout_session_event(event: stripe.Event):
    """
    Process the Stripe event passed.

    This validates that the event is a CheckoutSession event and strips the
    CheckoutSession object out of the event.
    """

    valid_types = STRIPE_EVENTS_CHECKOUT_SESSION

    ev_type = event.type
    if ev_type not in valid_types:
        msg = f"Event passed to process_stripe_checkout_session_event is type {ev_type} - not a checkout session event"
        raise ValueError(msg)

    return event.data.object


def _get_stripe_checkout_session_v1():
    """Return the checkout session v1 client (mostly to make testing easier)."""

    stripe_gateway = PaymentGateway.get_gateway_class(MITOL_PAYMENT_GATEWAY_STRIPE)
    return stripe_gateway.stripe_client.v1.checkout.sessions


def get_stripe_checkout_session_id(order) -> str | None:
    """Return the ID of the CheckoutSession recorded for the order, if any."""

    session_transaction = order.transactions.filter(
        reason=STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
        data__object=STRIPE_OBJECT_CHECKOUT_SESSION,
    ).first()

    return session_transaction.data.get("id") if session_transaction else None


def expire_stripe_checkout_session(order) -> bool:
    """
    Expire the order's CheckoutSession, so its payment page can't be used.

    Stripe only expires open sessions, so if the expire call is refused the
    session's payment is checked instead. The order of an expired session is
    cancelled here: Stripe also sends the checkout.session.expired webhook,
    which cancels it too, but that can arrive late or not at all.

    Args:
    - order (Order): the Stripe order
    Returns:
    - bool: False if the session's payment succeeded or may still succeed,
      True if the session can no longer be paid
    """

    session_id = get_stripe_checkout_session_id(order)

    if not session_id:
        return True

    try:
        _get_stripe_checkout_session_v1().expire(session_id)
    except stripe.InvalidRequestError:
        try:
            session = process_stripe_checkout_session_status(session_id)
        except stripe.InvalidRequestError as error:
            if error.code != STRIPE_ERROR_CODE_RESOURCE_MISSING:
                raise

            # Stripe has no such session (e.g. it was made with other keys),
            # so there's no page left to pay on, and no webhook will cancel
            # the order.
            log.warning(
                "CheckoutSession %s for order %s doesn't exist in Stripe",
                session_id,
                order.reference_number,
            )
            _cancel_order_of_expired_session(order)
            return True

        # A failed payment needs a new payment method, which a completed
        # session won't take, so the learner has to check out again.
        unpayable = session["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED or (
            session["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION
            and session["action_reason"]
            == STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD
        )

        # Stripe only refuses to expire a session that's no longer open, so
        # one that can't be paid is finished, and so is its order.
        if unpayable:
            _cancel_order_of_expired_session(order)

        return unpayable

    log.info(
        "Expired CheckoutSession %s for order %s",
        session_id,
        order.reference_number,
    )
    _cancel_order_of_expired_session(order)

    return True


def _cancel_order_of_expired_session(order):
    """
    Cancel the order if it's still pending, now its CheckoutSession is expired.

    The order is locked, so this doesn't overwrite a state a webhook or staff
    moved it to meanwhile.
    """

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.state == OrderStatus.PENDING:
            locked_order.get_object_flow().cancel()


def _cancel_if_no_stripe_session(order) -> str | None:
    """
    Cancel a pending Stripe order that has no CheckoutSession logged yet.

    Another checkout may still be opening the session. The order is locked
    the same way that checkout logs the session, so either the session is
    logged first and is left for expiring, or the order is cancelled first
    and that checkout refuses the page.

    Returns:
    - str|None: None if the order has a session to expire, otherwise the
      order's state now: canceled, or whatever it moved to meanwhile (e.g.
      fulfilled by a webhook)
    """

    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)

        if locked_order.state != OrderStatus.PENDING:
            return locked_order.state

        if get_stripe_checkout_session_id(locked_order):
            return None

        locked_order.get_object_flow().cancel()

    log.info(
        "Cancelled order %s, superseded before its CheckoutSession was logged",
        order.reference_number,
    )
    return OrderStatus.CANCELED


def supersede_open_stripe_checkouts(order, *, since=None) -> dict | None:
    """
    Expire the CheckoutSessions of the purchaser's earlier Stripe orders.

    Checking out again (e.g. from another tab) replaces any checkout that's
    still in flight, so only the newest payment page can be used.

    Args:
    - order (Order): the new order, which is left alone
    - since (datetime): when this checkout started. An order fulfilled since
      then (e.g. by a webhook racing this checkout) for something in this one
      refuses checkout, as the checkout's duplicate checks ran before it.
    Returns:
    - None if the learner can check out, otherwise the error payload: either
      an earlier order for something in this one has been paid (or is being
      paid), or Stripe couldn't confirm an earlier session can't be paid
    """

    earlier_orders = (
        Order.objects.filter(
            purchaser=order.purchaser,
            state=OrderStatus.PENDING,
            gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
            # A free order never opens a payment page, and is only pending
            # while it's being fulfilled.
            total_price_paid__gt=0,
        )
        # Only older orders, so two checkouts at once don't cancel each other.
        .filter(pk__lt=order.pk)
        .prefetch_related("lines")
        .order_by("created_on")
    )

    recently_fulfilled_orders = (
        Order.objects.filter(
            purchaser=order.purchaser,
            state=OrderStatus.FULFILLED,
            updated_on__gte=since,
        ).prefetch_related("lines")
        if since
        else Order.objects.none()
    )

    if not earlier_orders and not recently_fulfilled_orders:
        return None

    products = {
        (line.purchased_content_type_id, line.purchased_object_id)
        for line in order.lines.all()
    }

    def _overlaps(other_order):
        return any(
            (line.purchased_content_type_id, line.purchased_object_id) in products
            for line in other_order.lines.all()
        )

    paid_order = next(
        (
            fulfilled_order
            for fulfilled_order in recently_fulfilled_orders
            if _overlaps(fulfilled_order)
        ),
        None,
    )
    unavailable = False

    for earlier_order in earlier_orders:
        state_without_session = _cancel_if_no_stripe_session(earlier_order)

        if state_without_session is not None:
            # A webhook may have fulfilled it since it was read above.
            if (
                state_without_session == OrderStatus.FULFILLED
                and not paid_order
                and _overlaps(earlier_order)
            ):
                paid_order = earlier_order
            continue

        try:
            expired = expire_stripe_checkout_session(earlier_order)
        except stripe.StripeError:
            log.exception(
                "Couldn't expire the CheckoutSession for order %s",
                earlier_order.reference_number,
            )
            unavailable = True
            continue

        if not expired and not paid_order and _overlaps(earlier_order):
            log.info(
                "Not checking out user %s again: order %s is already being paid",
                order.purchaser_id,
                earlier_order.reference_number,
            )
            paid_order = earlier_order

    # Telling the learner a payment is going through beats a retryable error.
    if paid_order:
        # It may have been fulfilled since it was read, e.g. during the check.
        paid_order.refresh_from_db(fields=["state"])
        return {
            "payment_in_progress": True,
            "error": USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
            "order": paid_order,
            "order_id": paid_order.id,
        }

    if unavailable:
        return {
            "checkout_unavailable": True,
            "error": USER_MSG_TYPE_PAYMENT_ERROR,
        }

    return None


def _retrieve_stripe_checkout_session(session_id: str):
    """
    Retrieve a CheckoutSession with its PaymentIntent expanded.

    Custom payment methods (e.g. PayPal) don't create a PaymentIntent; the
    session links to a PaymentRecord instead, but only on a preview API
    version. Refund events for those payments only carry the PaymentRecord, so
    we need it to find the order later.
    """

    retrieve_kwargs = {}
    if settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES:
        retrieve_kwargs["options"] = {
            "stripe_version": StripePaymentGateway._get_preview_api_version()  # noqa: SLF001
        }

    return _get_stripe_checkout_session_v1().retrieve(
        session_id,
        {
            "expand": [
                "payment_intent",
            ],
        },
        **retrieve_kwargs,
    )


def process_stripe_checkout_session_status(checkout_session: dict | str):
    """
    Process the provided Stripe CheckoutSession and provide its status.

    The CheckoutSession has some status fields in it, but we also need to look
    at the PaymentIntent to get the status of the payment itself. This will
    re-pull the session from the API with expand turned on for PaymentIntent so
    we get that data. (As is the PaymentGateway calls don't use expand, so there
    would have needed to be an additional API call to get the PaymentIntent
    anyway.)

    Args:
    - checkout_session (dict|str): either a CheckoutSession (as a dict), or the
      ID of the checkout session to pull
    Returns:
    - something, dunno yet
    """

    if isinstance(checkout_session, dict):
        session_id = checkout_session.get("id")
    else:
        session_id = checkout_session

    if not session_id:
        msg = "checkout session ID not found"
        raise ValueError(msg)

    cs = _retrieve_stripe_checkout_session(session_id)

    # The session itself has two status fields: status and payment_status
    # status is the session status - open, complete, expired
    # payment_status is payment with relation to the session - no_payment_required, paid, unpaid
    # The PaymentIntent (if it exists) has the status of whatever actual payment
    # was received. If cancelled, it also has a cancellation reason.

    session_status = {
        "status": STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        "cancel_reason": "",
        "action_reason": "",
        "checkout_session_id": cs.id,
        "payment_intent_id": "",
        "payment_record_id": getattr(cs, "payment_record", None) or "",
        "transaction": cs.to_dict(for_json=True),
    }

    if not cs.payment_intent:
        if cs.status == STRIPE_CHECKOUT_SESSION_STATUS_OPEN or (
            cs.status == STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE
            and cs.payment_status == STRIPE_PAYMENT_STATUS_UNPAID
        ):
            session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PENDING
        elif cs.status == STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE and (
            cs.payment_status in STRIPE_PAYMENT_STATUSES_GOOD
        ):
            # "complete" and "paid" is a weird state - we should have a PaymentIntent
            session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PAID
        elif (
            cs.status == "expired" and cs.payment_status == STRIPE_PAYMENT_STATUS_UNPAID
        ):
            session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED
            session_status["cancel_reason"] = STRIPE_CANCEL_REASON_EXPIRED_UNPAID
        else:
            # weird state again - expired and paid or expired and no-payment-required

            log.warning(
                "Checkout session %s in weird state: state %s and payment_state %s",
                cs.id,
                cs.status,
                cs.payment_status,
            )
            session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PENDING

        return session_status

    pi = cs.payment_intent
    session_status["payment_intent_id"] = pi.id

    if pi.status == STRIPE_PAYMENT_INTENT_STATUS_PROCESSING:
        session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PENDING
    elif pi.status == STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED:
        session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PAID
    elif pi.status == STRIPE_PAYMENT_INTENT_STATUS_CANCELLED:
        session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED
        session_status["cancel_reason"] = pi.cancellation_reason
    else:
        session_status["status"] = STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION
        session_status["action_reason"] = pi.status

    return session_status


def process_stripe_checkout_completed(event):
    """Process the checkout completed event."""

    checkout_session = process_stripe_checkout_session_event(event)

    order_reference_number = checkout_session.client_reference_id
    session_id = checkout_session.id
    status_obj = process_stripe_checkout_session_status(checkout_session.id)

    log.debug(
        "process_stripe_checkout_completed: processing event %s for checkout session %s (order %s)in overall state %s",
        event.id,
        session_id,
        order_reference_number,
        status_obj["status"],
    )

    order = Order.objects.filter(reference_number=order_reference_number).first()

    StripeEventLog.objects.filter(event_id=event.id).update(related_order=order)

    if not order:
        log.error(
            "process_stripe_checkout_completed: session %s for order %s has no matching order",
            session_id,
            order_reference_number,
        )

        return False

    if status_obj["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED:
        order.get_object_flow().cancel(api_response_data=event.to_dict(for_json=True))
        order.refresh_from_db()
    elif status_obj["status"] == STRIPE_OVERALL_CHECKOUT_STATUS_ERROR:
        log.info(
            "process_stripe_checkout_completed: session %s for order %s ended unsuccessfully: %s - %s",
            session_id,
            order_reference_number,
            status_obj["status"],
            status_obj["cancel_reason"],
        )

        order.get_object_flow().errored(api_response_data=event.to_dict(for_json=True))
        order.refresh_from_db()
    elif status_obj["status"] in [
        STRIPE_OVERALL_CHECKOUT_STATUS_PENDING,
        STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION,
    ]:
        log.info(
            "process_stripe_checkout_completed: session %s for order %s is still in pending state: %s - %s",
            session_id,
            order_reference_number,
            status_obj["status"],
            status_obj["action_reason"],
        )
    elif order.state in [
        OrderStatus.FULFILLED,
        OrderStatus.REFUNDED,
        OrderStatus.PARTIALLY_REFUNDED,
    ]:
        # completed and async_payment_succeeded can both see a paid session,
        # so whichever arrives second has nothing to do.
        log.info(
            "process_stripe_checkout_completed: session %s for order %s is paid, but the order is already %s",
            session_id,
            order_reference_number,
            order.state,
        )
    elif order.state != OrderStatus.PENDING:
        # The learner paid, but the order was canceled (e.g. by staff in the
        # admin), declined or errored first, so it can't be fulfilled. Stripe
        # won't retry a 200, so this has to be loud enough for someone to
        # refund the payment.
        log.error(
            "process_stripe_checkout_completed: session %s for order %s is paid, but the order is %s, so it can't be fulfilled; the payment needs refunding",
            session_id,
            order_reference_number,
            order.state,
        )
    else:
        basket = Basket.objects.filter(user=order.purchaser).first()
        payment_data = event.to_dict(for_json=True)

        # Webhook events use the account's API version, which doesn't include
        # the session's PaymentRecord, so copy it over from the session we
        # just retrieved. Refunds for custom payment methods are matched on it.
        if status_obj["payment_record_id"]:
            payment_data["data"]["object"]["payment_record"] = status_obj[
                "payment_record_id"
            ]

        fulfill_completed_order(order, payment_data, basket)

        order.refresh_from_db()

    return order


def process_stripe_checkout_async_payment_failed(event):
    """
    Process the checkout async payment failed event.

    Delayed payment methods complete the checkout session before the payment
    clears. If the payment then fails, the session won't expire, so the
    pending order is marked as errored here.
    """

    checkout_session = process_stripe_checkout_session_event(event)

    order_reference_number = checkout_session.client_reference_id
    session_id = checkout_session.id

    order = Order.objects.filter(reference_number=order_reference_number).first()
    StripeEventLog.objects.filter(event_id=event.id).update(related_order=order)

    if not order:
        log.error(
            "process_stripe_checkout_async_payment_failed: session %s for order %s has no matching order",
            session_id,
            order_reference_number,
        )
        return False

    if order.state != OrderStatus.PENDING:
        log.warning(
            "process_stripe_checkout_async_payment_failed: session %s for order %s failed, but the order is already %s",
            session_id,
            order_reference_number,
            order.state,
        )
        return order

    log.info(
        "process_stripe_checkout_async_payment_failed: delayed payment for session %s (order %s) failed",
        session_id,
        order_reference_number,
    )
    order.get_object_flow().errored(api_response_data=event.to_dict(for_json=True))
    order.refresh_from_db()

    return order


def process_stripe_checkout_expired(event):
    """
    Process the checkout expired event.

    Checkout sessions last for a finite amount of time; if the user doesn't
    complete checkout in enough time, it will expire and we'll need to cancel
    the order. This does less procesing than the completed webhook; we can use
    the event type as the order state.
    """

    checkout_session = process_stripe_checkout_session_event(event)

    order_reference_number = checkout_session.client_reference_id
    session_id = checkout_session.id

    log.debug(
        "process_stripe_checkout_expired: processing event %s for checkout session %s (order %s)",
        event.id,
        session_id,
        order_reference_number,
    )
    order = Order.objects.filter(reference_number=order_reference_number).first()

    if not order:
        # Not every session belongs to an order: the payment method type admin
        # creates one to check the defaults with Stripe, then expires it.
        log.warning(
            "process_stripe_checkout_expired: session %s for order %s has no matching order, ignoring",
            session_id,
            order_reference_number,
        )
        return False

    log.warning(
        "process_stripe_checkout_expired: checkout session %s for order %s expired - cancelling the in-flight order",
        session_id,
        order_reference_number,
    )
    StripeEventLog.objects.filter(event_id=event.id).update(related_order=order)

    order.get_object_flow().cancel(api_response_data=event.to_dict(for_json=True))

    order.refresh_from_db()
    return order


def find_order_for_stripe_payment_intent(payment_intent_id: str) -> Order | None:
    """
    Find the order that was paid for with the given Stripe PaymentIntent.

    The PaymentIntent ID isn't stored separately, so this looks through the
    payment transaction data. Depending on how the order got fulfilled, the
    transaction data is either the checkout.session.completed Event (so the ID
    is in data.object.payment_intent) or a CheckoutSession (so the ID is in
    payment_intent, or payment_intent.id if the PaymentIntent was expanded).

    Args:
    - payment_intent_id (str): the Stripe PaymentIntent ID
    Returns:
    - Order, or None if no order has a transaction for the PaymentIntent
    """

    return _find_stripe_order_for_payment(
        Q(data__data__object__payment_intent=payment_intent_id)
        | Q(data__payment_intent=payment_intent_id)
        | Q(data__payment_intent__id=payment_intent_id)
    )


def find_order_for_stripe_payment_record(payment_record_id: str) -> Order | None:
    """
    Find the order that was paid for with the given Stripe PaymentRecord.

    Payments made with a custom payment method (e.g. PayPal) don't have a
    PaymentIntent; Stripe links the CheckoutSession to a PaymentRecord instead.
    The ID is in data.object.payment_record when the transaction data is the
    checkout.session.completed Event, or payment_record for a CheckoutSession.

    Args:
    - payment_record_id (str): the Stripe PaymentRecord ID
    Returns:
    - Order, or None if no order has a transaction for the PaymentRecord
    """

    return _find_stripe_order_for_payment(
        Q(data__data__object__payment_record=payment_record_id)
        | Q(data__payment_record=payment_record_id)
    )


def _find_stripe_order_for_payment(match: Q) -> Order | None:
    """Return the order for the newest Stripe payment transaction that matches."""

    payment_transaction = (
        Transaction.objects.filter(
            transaction_type=TRANSACTION_TYPE_PAYMENT,
            order__gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        )
        .filter(match)
        .select_related("order")
        .order_by("-created_on")
        .first()
    )

    return payment_transaction.order if payment_transaction else None


def process_stripe_refund_updated(event: stripe.Event):  # noqa: PLR0911
    """
    Process a refund.updated or charge.refund.updated event.

    Refunds for Stripe orders are issued in Stripe, so this records them in
    MITx Online once they've succeeded: the order is moved to the refunded
    state, the refund is logged as a transaction, and the learner's enrollments
    are downgraded. Stripe may send both event types for the same refund, so
    the order is locked and skipped if it's already been refunded.

    Args:
    - event (stripe.Event): the refund event
    Returns:
    - Order: the order, if it was refunded
    - True: if there was nothing to do
    - False: if the refund couldn't be recorded
    """

    if event.type not in STRIPE_EVENTS_REFUND:
        msg = (
            "Event "
            f"{event.id} passed to process_stripe_refund_updated is type "
            f"{event.type} - expected one of {STRIPE_EVENTS_REFUND}"
        )
        raise ValueError(msg)

    refund = event.data.object.to_dict(for_json=True)
    refund_id = refund.get("id")

    if refund.get("object") != STRIPE_OBJECT_REFUND:
        log.error(
            "process_stripe_refund_updated: event %s has a %s object, not a refund",
            event.id,
            refund.get("object"),
        )
        return False

    if refund.get("status") != STRIPE_REFUND_STATUS_SUCCEEDED:
        log.info(
            "process_stripe_refund_updated: refund %s (event %s) is %s, not %s - skipping",
            refund_id,
            event.id,
            refund.get("status"),
            STRIPE_REFUND_STATUS_SUCCEEDED,
        )
        return True

    # Refunds for custom payment methods (e.g. PayPal) have a PaymentRecord
    # instead of a PaymentIntent.
    if payment_id := refund.get("payment_intent"):
        order = find_order_for_stripe_payment_intent(payment_id)
    elif payment_id := refund.get("payment_record"):
        order = find_order_for_stripe_payment_record(payment_id)
    else:
        log.error(
            "process_stripe_refund_updated: refund %s (event %s) has no PaymentIntent or PaymentRecord",
            refund_id,
            event.id,
        )
        return False

    if not order:
        log.error(
            "process_stripe_refund_updated: refund %s (event %s) is for payment %s, which doesn't match any order",
            refund_id,
            event.id,
            payment_id,
        )
        return False

    StripeEventLog.objects.filter(event_id=event.id).update(related_order=order)

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.id)

        if order.state == OrderStatus.REFUNDED:
            log.info(
                "process_stripe_refund_updated: order %s is already refunded - skipping refund %s (event %s)",
                order.reference_number,
                refund_id,
                event.id,
            )
            return True

        if order.state != OrderStatus.FULFILLED:
            log.error(
                "process_stripe_refund_updated: can't refund order %s for refund %s (event %s): order is %s, not %s",
                order.reference_number,
                refund_id,
                event.id,
                order.state,
                OrderStatus.FULFILLED,
            )
            return False

        # Stripe amounts are in cents.
        refund_amount = Decimal(refund.get("amount") or 0) / 100

        if refund_amount != order.total_price_paid:
            log.warning(
                "process_stripe_refund_updated: refund %s for order %s is for %s but the order total is %s",
                refund_id,
                order.reference_number,
                refund_amount,
                order.total_price_paid,
            )

        record_order_refund(
            order,
            api_response_data=refund,
            amount=refund_amount,
            reason=refund.get("reason") or "",
            unenroll=True,
        )

    log.info(
        "process_stripe_refund_updated: refunded order %s for refund %s (event %s)",
        order.reference_number,
        refund_id,
        event.id,
    )

    order.refresh_from_db()
    return order
