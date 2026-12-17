"""
Basket hook that records where the user is.

Runs before each basket change so the location is in place for anything
that needs it later in the change (blocked-country checks, say). Tax isn't
worked out here: the cart endpoints and checkout do that (see
assess_basket_tax), which also look the user up again.
"""

import pluggy

hookimpl = pluggy.HookimplMarker("mitxonline")


class BasketLocation:
    """Geolocate the user and store the result on their basket."""

    @hookimpl
    def basket_pre_update(self, request, basket, update):  # noqa: ARG002
        """Determine the user's location and record it on the basket."""

        # ecommerce.api imports this module's plugin manager; import here to
        # avoid the cycle.
        from ecommerce.api import locate_basket  # noqa: PLC0415

        locate_basket(request, basket)
