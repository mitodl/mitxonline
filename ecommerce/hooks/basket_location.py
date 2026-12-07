"""
Basket hook that records where the user is.

Runs before each basket change so the location is in place for anything
that needs it later in the change (tax, blocked-country checks). Checkout
locates the basket itself (see generate_checkout_payload), so this skips it.
"""

import pluggy

from ecommerce.constants import BASKET_UPDATE_CHECKOUT

hookimpl = pluggy.HookimplMarker("mitxonline")


class BasketLocation:
    """Geolocate the user and store the result on their basket."""

    @hookimpl
    def basket_pre_update(self, request, basket, update):
        """Determine the user's location and record it on the basket."""

        # ecommerce.api imports this module's plugin manager; import here to
        # avoid the cycle.
        from ecommerce.api import locate_basket  # noqa: PLC0415

        # Checkout has already located the basket, before its pre-flight
        # checks, and compared it with the location the cart was taxed on.
        if update.operation == BASKET_UPDATE_CHECKOUT:
            return

        # The location can't change within a request, so a request that adds
        # several products locates the basket once. Keyed by user too, since
        # claiming a basket gives it one (and so a profile to look at).
        located = request.__dict__.setdefault("_located_baskets", set())
        key = (basket.pk, request.user.pk)
        if key in located:
            return

        if locate_basket(request, basket):
            # The BasketTax hook looks up the rate again for a basket that
            # has moved, instead of keeping the one it was taxed at.
            request.__dict__.setdefault("_relocated_baskets", set()).add(basket.pk)
        located.add(key)
