"""
Basket hook that records where the user is.

Runs before each basket change so the location is in place for anything
that needs it later in the change (tax, blocked-country checks). At checkout
it keeps a location that's still fresh (see basket_location_is_stale).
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
        from ecommerce.api import (  # noqa: PLC0415
            basket_location_is_stale,
            locate_basket,
        )

        # Checkout uses the location the basket already has unless it's stale,
        # so the user is taxed where they were when they filled the basket.
        if update.operation == BASKET_UPDATE_CHECKOUT and not basket_location_is_stale(
            basket
        ):
            return

        # The location can't change within a request, so a request that adds
        # several products locates the basket once. Keyed by user too, since
        # claiming a basket gives it one (and so a profile to look at).
        located = request.__dict__.setdefault("_located_baskets", set())
        key = (basket.pk, request.user.pk)
        if key in located:
            return

        locate_basket(request, basket)
        located.add(key)
