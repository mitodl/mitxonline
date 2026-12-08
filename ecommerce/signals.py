"""Signals for ecommerce models"""

from django.contrib.auth import get_user_model
from django.db.models import QuerySet
from django.db.models.signals import post_delete, post_save
from django.db.transaction import on_commit
from django.dispatch import receiver

from ecommerce.models import Basket, BasketDiscount, Product
from hubspot_sync.task_helpers import sync_hubspot_product


@receiver(post_save, sender=Product, dispatch_uid="product_post_save")
def sync_product(sender, instance, created, **kwargs):  # pylint:disable=unused-argument  # noqa: ARG001
    """
    Sync product to hubspot
    """
    on_commit(lambda: sync_hubspot_product(instance))


@receiver(post_save, sender=BasketDiscount, dispatch_uid="basket_discount_post_save")
@receiver(
    post_delete, sender=BasketDiscount, dispatch_uid="basket_discount_post_delete"
)
def recalculate_tax_for_discount_change(sender, instance, **kwargs):  # noqa: ARG001
    """
    Recalculate the basket's tax when a discount is added, changed or removed.

    Tax is charged on the discounted price, and discounts are attached to
    baskets in many places (coupon redemption, financial assistance, B2B,
    verified program purchases), so this catches all of them.
    """
    # A delete that cascades from the basket or its user takes the basket's
    # items with it, so there's nothing to re-tax - and re-taxing would write
    # tax rows for items about to be deleted. Other deletes (the Discount
    # itself, or a BasketDiscount on its own) leave the basket in place, so it
    # is re-taxed.
    origin = kwargs.get("origin")
    origin_model = origin.model if isinstance(origin, QuerySet) else type(origin)
    if origin is not None and issubclass(origin_model, (Basket, get_user_model())):
        return

    # Django has deleted the BasketDiscount row by the time this receiver runs,
    # and the delete's transaction holds its lock. Taking the basket lock now
    # would reverse the order apply_discount_to_basket uses (basket, then the
    # BasketDiscount row) and could deadlock, so wait for the delete to commit
    # and release its row locks. This holds for any delete, whether it came
    # from deleting the Discount or the BasketDiscount (the admin does either).
    basket_id = instance.redeemed_basket_id
    if kwargs.get("signal") is post_delete:
        on_commit(lambda: _recalculate_tax_for_basket_id(basket_id))
    else:
        _recalculate_tax_for_basket_id(basket_id)


def _recalculate_tax_for_basket_id(basket_id):
    """Re-tax the basket with this ID, if it still exists."""
    from ecommerce.api import recalculate_basket_tax  # noqa: PLC0415

    basket = Basket.objects.filter(pk=basket_id).first()
    if basket is not None:
        recalculate_basket_tax(basket)
