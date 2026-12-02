"""Dataclasses for the ecommerce app."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ecommerce.constants import BASKET_UPDATE_OPERATIONS

if TYPE_CHECKING:
    from ecommerce.models import BasketItem, Product


@dataclass
class BasketUpdate:
    """
    Describes a change to a basket, for the basket update hooks.

    Attributes:
    - operation (str): one of BASKET_UPDATE_OPERATIONS
    - product (Product|None): the product being added, for item changes
    - basket_item (BasketItem|None): the item that changed; set only once the
      change is made, so it's None in basket_pre_update
    """

    operation: str
    product: Product | None = None
    basket_item: BasketItem | None = None

    def __post_init__(self):
        """Refuse an operation the hooks don't know about."""

        if self.operation not in BASKET_UPDATE_OPERATIONS:
            msg = f"Unknown basket update operation {self.operation!r}"
            raise ValueError(msg)
