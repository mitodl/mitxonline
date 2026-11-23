"""Constants for ecommerce."""

from enum import StrEnum

from mitol.payment_gateway.api import ProcessorResponse
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    MITOL_PAYMENT_GATEWAY_STRIPE,
)

from courses.constants import (
    CONTENT_TYPE_MODEL_COURSE,
    CONTENT_TYPE_MODEL_COURSERUN,
    CONTENT_TYPE_MODEL_PROGRAM,
    CONTENT_TYPE_MODEL_PROGRAMRUN,
)

REFERENCE_NUMBER_PREFIX = "mitxonline-"

# Standard self-service refund window, per the terms of service: learners may
# request a refund within this many days of purchase, or of the course start
# when they purchased before the course began.
REFUND_WINDOW_DAYS = 7

DISCOUNT_TYPE_PERCENT_OFF = "percent-off"
DISCOUNT_TYPE_DOLLARS_OFF = "dollars-off"
DISCOUNT_TYPE_FIXED_PRICE = "fixed-price"
DISCOUNT_TYPE_PAID_AMOUNT_OFF = "paid-amount-off"

ALL_DISCOUNT_TYPES = [
    DISCOUNT_TYPE_PERCENT_OFF,
    DISCOUNT_TYPE_DOLLARS_OFF,
    DISCOUNT_TYPE_FIXED_PRICE,
    DISCOUNT_TYPE_PAID_AMOUNT_OFF,
]
DISCOUNT_TYPES = list(zip(ALL_DISCOUNT_TYPES, ALL_DISCOUNT_TYPES))


class DiscountApplication(StrEnum):
    """What apply_discount_to_basket did with the discount it was given."""

    APPLIED = "applied"
    # Valid for the basket, but it would charge more for every item than the
    # basket's current discount does.
    NOT_BETTER = "not_better"
    # Used when a basket item is tied to a contract (BasketItem.b2b_contract)
    # and the basket holds that contract's code: any other discount isn't
    # applied, even if it would be cheaper, because checkout rejects an item
    # tied to a paid contract without its contract's code. Contract codes are
    # free in practice, so nothing undercuts one. This rule defines concrete
    # behavior in case the scenario ever arises unintentionally; if that flow
    # is ever intended, this behavior is subject to change.
    CONTRACT_CODE_KEPT = "contract_code_kept"
    NOT_VALID = "not_valid"


# paid-amount-off implies the program-child-purchase redemption type and a
# stored amount of 0, so the randomized test factories and bulk code
# generation draw from this subset instead.
STANDARD_DISCOUNT_TYPES = [
    discount_type
    for discount_type in ALL_DISCOUNT_TYPES
    if discount_type != DISCOUNT_TYPE_PAID_AMOUNT_OFF
]
BULK_GENERATION_DISCOUNT_TYPES = list(
    zip(STANDARD_DISCOUNT_TYPES, STANDARD_DISCOUNT_TYPES)
)

# The courseware a paid-amount-off discount credits a prior purchase of. A run
# purchase is credited to its course, so a run never appears here. These are
# the same two tokens the course and program serializers publish as `type`,
# which is what lets a client key both off one vocabulary.
ALL_DISCOUNT_SOURCE_TYPES = [
    CONTENT_TYPE_MODEL_COURSE,
    CONTENT_TYPE_MODEL_PROGRAM,
]
DISCOUNT_SOURCE_TYPES = list(zip(ALL_DISCOUNT_SOURCE_TYPES, ALL_DISCOUNT_SOURCE_TYPES))

# The `type` each purchasable_object variant publishes, as one-value choice
# sets so the OpenAPI enum component for each can be named (ENUM_NAME_OVERRIDES).
COURSERUN_PURCHASABLE_OBJECT_TYPES = [(CONTENT_TYPE_MODEL_COURSERUN,) * 2]
PROGRAMRUN_PURCHASABLE_OBJECT_TYPES = [(CONTENT_TYPE_MODEL_PROGRAMRUN,) * 2]
PROGRAM_PURCHASABLE_OBJECT_TYPES = [(CONTENT_TYPE_MODEL_PROGRAM,) * 2]

REDEMPTION_TYPE_ONE_TIME = "one-time"
REDEMPTION_TYPE_ONE_TIME_PER_USER = "one-time-per-user"
REDEMPTION_TYPE_UNLIMITED = "unlimited"
REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE = "program-child-purchase"
# An internal discount reaches a basket only through application code that has
# already decided the learner is entitled to it — the one such caller is
# ecommerce.api.create_verified_program_course_run_enrollment. Every
# learner-facing route refuses it (Discount.eligibility_for), and
# pricing does not re-check eligibility: its product links say what it is for,
# not where it applies.
REDEMPTION_TYPE_INTERNAL = "internal"

ALL_REDEMPTION_TYPES = [
    REDEMPTION_TYPE_ONE_TIME,
    REDEMPTION_TYPE_ONE_TIME_PER_USER,
    REDEMPTION_TYPE_UNLIMITED,
    REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE,
    REDEMPTION_TYPE_INTERNAL,
]

REDEMPTION_TYPES = list(zip(ALL_REDEMPTION_TYPES, ALL_REDEMPTION_TYPES))

# program-child-purchase forces automatic=True and program-only product
# links even when paired with a standard calculation, and internal is never
# learner-redeemable, so the random draw and bulk generation skip both.
STANDARD_REDEMPTION_TYPES = [
    redemption_type
    for redemption_type in ALL_REDEMPTION_TYPES
    if redemption_type
    not in (REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE, REDEMPTION_TYPE_INTERNAL)
]
BULK_GENERATION_REDEMPTION_TYPES = list(
    zip(STANDARD_REDEMPTION_TYPES, STANDARD_REDEMPTION_TYPES)
)

PAYMENT_TYPE_MARKETING = "marketing"
PAYMENT_TYPE_SALES = "sales"
PAYMENT_TYPE_FINANCIAL_ASSISTANCE = "financial-assistance"
PAYMENT_TYPE_CUSTOMER_SUPPORT = "customer-support"
PAYMENT_TYPE_STAFF = "staff"
PAYMENT_TYPE_LEGACY = "legacy"

ALL_PAYMENT_TYPES = [
    PAYMENT_TYPE_MARKETING,
    PAYMENT_TYPE_SALES,
    PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
    PAYMENT_TYPE_CUSTOMER_SUPPORT,
    PAYMENT_TYPE_STAFF,
    PAYMENT_TYPE_LEGACY,
]

PAYMENT_TYPES = list(zip(ALL_PAYMENT_TYPES, ALL_PAYMENT_TYPES))

TRANSACTION_TYPE_REFUND = "refund"
TRANSACTION_TYPE_PAYMENT = "payment"

ALL_TRANSACTION_TYPES = [TRANSACTION_TYPE_PAYMENT, TRANSACTION_TYPE_REFUND]

TRANSACTION_TYPES = list(zip(ALL_TRANSACTION_TYPES, ALL_TRANSACTION_TYPES))

CYBERSOURCE_CARD_TYPES = {
    "001": "Visa",
    "002": "Mastercard",
    "003": "American Express",
    "004": "Discover",
    "005": "Diners Club",
    "006": "Carte Blanche",
    "007": "JCB",
    "014": "Enroute",
    "021": "JAL",
    "024": "Maestro (UK)",
    "031": "Delta",
    "033": "Visa Electron",
    "034": "Dankort",
    "036": "Carte Bancaires",
    "037": "Carta Si",
    "039": "EAN",
    "040": "UATP",
    "042": "Maestro (Intl)",
    "050": "Hipercard",
    "051": "Aura",
    "054": "Elo",
    "061": "RuPay",
    "062": "China UnionPay",
}

STRIPE_REFUND_PENDING_MESSAGE = (
    "Refund submitted to Stripe; the order is updated when Stripe confirms it"
)

REFUND_SUCCESS_STATES = [
    ProcessorResponse.STATE_ACCEPTED,
    ProcessorResponse.STATE_PENDING,
]

ZERO_PAYMENT_DATA = {
    "amount": 0,
    "transaction_id": "zero-payment-transaction",
    "data": {"reason": "No payment required"},
    "is_administrative": True,
}
ADMIN_FULFILLED_PAYMENT_DATA = {
    "amount": 0,
    "transaction_id": "administratively-fulfilled",
    "data": {"reason": "Order fulfilled administratively."},
    "is_administrative": True,
}

PAYMENT_HOOK_ACTION_PRE_SALE = "presale"
PAYMENT_HOOK_ACTION_POST_SALE = "postsale"
PAYMENT_HOOK_ACTION_POST_REFUND = "postrefund"
PAYMENT_HOOK_ACTION_TEST = "test"

PAYMENT_HOOK_ACTIONS = [
    PAYMENT_HOOK_ACTION_PRE_SALE,
    PAYMENT_HOOK_ACTION_POST_SALE,
    PAYMENT_HOOK_ACTION_POST_REFUND,
    PAYMENT_HOOK_ACTION_TEST,
]

GEOLOCATION_TYPE_PROFILE = "profile"
GEOLOCATION_TYPE_GEOIP = "geoip"
GEOLOCATION_TYPE_NONE = "none"
GEOLOCATION_TYPES = [
    GEOLOCATION_TYPE_PROFILE,
    GEOLOCATION_TYPE_GEOIP,
    GEOLOCATION_TYPE_NONE,
]
GEOLOCATION_CHOICES = zip(GEOLOCATION_TYPES, GEOLOCATION_TYPES)

CHECKOUT_RESULT_CALLBACK_ROUTE = "checkout-result-callback"
CHECKOUT_RESULT_SUCCESS_ROUTE = "checkout-result-success"
CHECKOUT_RESULT_CANCEL_ROUTE = "checkout-result-cancel"
# Routes that take the order reference number as a URL parameter.
CHECKOUT_RESULT_ROUTES_WITH_REFERENCE = {
    CHECKOUT_RESULT_SUCCESS_ROUTE,
    CHECKOUT_RESULT_CANCEL_ROUTE,
}

# CyberSource POSTs a signed payload (which includes our reference number) back
# to the callback route, so it keeps using that. Stripe only redirects the
# user back with a GET, so it gets separate success and cancel routes.
CHECKOUT_SUCCESS_ROUTE_MAP = {
    "None": CHECKOUT_RESULT_CALLBACK_ROUTE,
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE: CHECKOUT_RESULT_CALLBACK_ROUTE,
    MITOL_PAYMENT_GATEWAY_STRIPE: CHECKOUT_RESULT_SUCCESS_ROUTE,
}
CHECKOUT_CANCEL_ROUTE_MAP = {
    "None": CHECKOUT_RESULT_CALLBACK_ROUTE,
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE: CHECKOUT_RESULT_CALLBACK_ROUTE,
    MITOL_PAYMENT_GATEWAY_STRIPE: CHECKOUT_RESULT_CANCEL_ROUTE,
}

# Signs the order reference number in the Stripe cancel URL.
CHECKOUT_CANCEL_SIGNING_SALT = "ecommerce.stripe-checkout-cancel"

# MIT Learn's API host serves this app under this path, and its gateway strips
# the prefix before the request reaches Django, so reverse() doesn't include it.
# The same path as LEARN_API_MITXONLINE_PATH_PREFIX in ol-infrastructure, which
# leaves off the leading slash.
LEARN_API_MITXONLINE_PATH_PREFIX = "/mitxonline"

# Query parameter on the Stripe return URLs of a checkout started from Learn's
# cart, which go through Learn's API host. It sends the learner back to Learn's
# cart on cancel, and a logged-out learner to log in on Learn rather than on
# this app.
CHECKOUT_RETURN_PARAM = "return"
CHECKOUT_RETURN_LEARN = "learn"

STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION = "Initial CheckoutSession"

STRIPE_OBJECT_CHECKOUT_SESSION = "checkout.session"

# Our cancel reason for a session that expired without being paid.
STRIPE_CANCEL_REASON_EXPIRED_UNPAID = "expired-unpaid"

# Stripe's error code for an object it has no record of.
STRIPE_ERROR_CODE_RESOURCE_MISSING = "resource_missing"

STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED = "checkout.session.completed"
STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED = "checkout.session.expired"
STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_FAILED = (
    "checkout.session.async_payment_failed"
)
STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED = (
    "checkout.session.async_payment_succeeded"
)

STRIPE_EVENTS_CHECKOUT_SESSION = [
    STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
    STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED,
    STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_FAILED,
    STRIPE_EVENT_CHECKOUT_SESSION_ASYNC_PAYMENT_SUCCEEDED,
]

STRIPE_OBJECT_REFUND = "refund"

STRIPE_EVENT_REFUND_UPDATED = "refund.updated"
STRIPE_EVENT_CHARGE_REFUND_UPDATED = "charge.refund.updated"

STRIPE_EVENTS_REFUND = [
    STRIPE_EVENT_REFUND_UPDATED,
    STRIPE_EVENT_CHARGE_REFUND_UPDATED,
]

STRIPE_REFUND_STATUS_SUCCEEDED = "succeeded"

STRIPE_PAYMENT_STATUS_PAID = "paid"
STRIPE_PAYMENT_STATUS_NPR = "no_payment_required"
STRIPE_PAYMENT_STATUS_UNPAID = "unpaid"

STRIPE_PAYMENT_STATUSES_GOOD = [STRIPE_PAYMENT_STATUS_NPR, STRIPE_PAYMENT_STATUS_PAID]

STRIPE_CHECKOUT_SESSION_STATUS_COMPLETE = "complete"
STRIPE_CHECKOUT_SESSION_STATUS_EXPIRED = "expired"
STRIPE_CHECKOUT_SESSION_STATUS_OPEN = "open"

STRIPE_PAYMENT_INTENT_STATUS_PROCESSING = "processing"
STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED = "succeeded"
# Stripe spells this "canceled".
STRIPE_PAYMENT_INTENT_STATUS_CANCELLED = "canceled"
STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_ACTION = "requires_action"
STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CAPTURE = "requires_capture"
STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CONFIRMATION = "requires_confirmation"
STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD = "requires_payment_method"

STRIPE_PAYMENT_INTENT_STATUSES_COMPLETE = [
    STRIPE_PAYMENT_INTENT_STATUS_SUCCEEDED,
    STRIPE_PAYMENT_INTENT_STATUS_CANCELLED,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_ACTION,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CAPTURE,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_CONFIRMATION,
    STRIPE_PAYMENT_INTENT_STATUS_REQUIRES_PAYMENT_METHOD,
]

STRIPE_OVERALL_CHECKOUT_STATUS_PENDING = "pending"
STRIPE_OVERALL_CHECKOUT_STATUS_PENDING_ACTION = "pending-action"
STRIPE_OVERALL_CHECKOUT_STATUS_PAID = "paid"
STRIPE_OVERALL_CHECKOUT_STATUS_CANCELLED = "cancelled"
STRIPE_OVERALL_CHECKOUT_STATUS_ERROR = "error"

# Basket update operations, passed to the basket_pre_update and
# basket_post_update hooks.
# "checkout" changes nothing; it's run just before an order is made from the
# basket, so the hooks can bring the basket up to date (location, tax).
BASKET_UPDATE_ADD_ITEM = "add_item"
BASKET_UPDATE_CHECKOUT = "checkout"
BASKET_UPDATE_CLAIM = "claim"
BASKET_UPDATE_OPERATIONS = [
    BASKET_UPDATE_ADD_ITEM,
    BASKET_UPDATE_CHECKOUT,
    BASKET_UPDATE_CLAIM,
]
