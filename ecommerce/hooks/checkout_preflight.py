"""
Checkout pre-flight hooks.

These are the checks generate_checkout_payload runs before it creates an
order. Each check that fails returns the error payload that checkout hands
back to the caller.

ecommerce.api is imported inside the hooks: it imports ecommerce.models, which
imports the plugin manager, which imports this module.
"""

import logging
from decimal import Decimal

import pluggy

from compliance.exceptions import ExportComplianceDataError, ExportComplianceError
from main.constants import (
    USER_MSG_TYPE_BASKET_EMPTY,
    USER_MSG_TYPE_COURSE_NON_UPGRADABLE,
    USER_MSG_TYPE_DISCOUNT_INVALID,
    USER_MSG_TYPE_ENROLL_BLOCKED,
    USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
    USER_MSG_TYPE_ENROLL_DUPLICATED,
    USER_MSG_TYPE_PROFILE_INCOMPLETE,
)

hookimpl = pluggy.HookimplMarker("mitxonline")
log = logging.getLogger(__name__)


def _check_basket_purchasable(basket, options) -> dict | None:
    """Check that the user is allowed to buy what's in the basket."""

    raise_compliance_data_errors = options.get("raise_compliance_data_errors", False)
    raise_compliance_declines = options.get("raise_compliance_declines", False)

    try:
        has_blocked_products = basket.has_user_blocked_products(basket.user)
    except ExportComplianceError as exc:
        if raise_compliance_declines:
            raise
        # Not a country block: support recognizes the code and does a manual
        # review. The decision itself is logged where it's detected.
        return {
            "compliance_declined": True,
            "error": USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
            "reason_code": exc.error_code,
        }
    except ExportComplianceDataError as exc:
        if raise_compliance_data_errors:
            raise
        # The learner can fix this themselves, unlike a compliance denial.
        log.info(
            "Checkout blocked on incomplete profile for user=%s: missing %s",
            basket.user.id,
            exc.missing_fields,
        )
        return {
            "profile_incomplete": True,
            "error": USER_MSG_TYPE_PROFILE_INCOMPLETE,
            "missing_fields": exc.profile_fields,
            "reason_code": exc.error_code,
        }

    if has_blocked_products:
        return {
            "country_blocked": True,
            "error": USER_MSG_TYPE_ENROLL_BLOCKED,
        }

    if basket.has_user_purchased_same_courserun(basket.user):
        return {
            "purchased_same_courserun": True,
            "error": USER_MSG_TYPE_ENROLL_DUPLICATED,
        }

    if basket.has_user_purchased_non_upgradable_courserun():
        return {
            "purchased_non_upgradeable_courserun": True,
            "error": USER_MSG_TYPE_COURSE_NON_UPGRADABLE,
        }

    return None


def _basket_total(basket) -> Decimal:
    """What the basket's items cost with the discount it carries right now."""

    # BasketItem.discounted_price is cached per instance, so this reads fresh
    # items rather than any the caller already priced.
    return sum(
        (
            item.discounted_price
            for item in basket.basket_items.select_related("product")
        ),
        Decimal(0),
    )


def _check_basket_discounts(request, basket) -> dict | None:  # noqa: ARG001
    """
    Give the basket the discounts the learner should get now, and stop
    checkout if that raised the price.

    A newly available better discount just applies. When the refresh raises
    the basket's total, checkout stops with invalid_discounts, so the learner
    sees the new price before paying it. For the single-item baskets checkout
    builds, that happens only when the discount the basket carried no longer
    holds: it expired, ran out of redemptions, is a financial assistance tier
    the learner no longer has, and so on (see refresh_basket_discounts).
    """

    from ecommerce.api import refresh_basket_discounts  # noqa: PLC0415

    total_before = _basket_total(basket)
    refresh_basket_discounts(basket)

    if _basket_total(basket) > total_before:
        return {
            "invalid_discounts": True,
            "error": USER_MSG_TYPE_DISCOUNT_INVALID,
        }

    return None


def _check_basket_finalized(request, basket) -> dict | None:  # noqa: ARG001
    """Check the basket against its contracts, and that it isn't empty."""

    from ecommerce.api import validate_basket_steps_for_b2b  # noqa: PLC0415

    b2b_validation_result = validate_basket_steps_for_b2b(basket)

    if b2b_validation_result:
        return b2b_validation_result

    if not basket.basket_items.count():
        return {
            "basket_empty": True,
            "error": USER_MSG_TYPE_BASKET_EMPTY,
        }

    return None


class CheckoutPreflight:
    """The core checkout pre-flight checks."""

    @hookimpl(specname="checkout_validate_basket")
    def check_basket_purchasable(self, request, basket, options) -> dict | None:  # noqa: ARG002
        """Call the internal function (so we can test it)"""

        return _check_basket_purchasable(basket, options)

    @hookimpl(specname="checkout_validate_discounts")
    def check_basket_discounts(self, request, basket) -> dict | None:
        """Call the internal function (so we can test it)"""

        return _check_basket_discounts(request, basket)

    @hookimpl(specname="checkout_finalize_basket")
    def check_basket_finalized(self, request, basket) -> dict | None:
        """Call the internal function (so we can test it)"""

        return _check_basket_finalized(request, basket)
