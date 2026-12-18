"""Tests for ecommerce dataclasses."""

import pytest

from ecommerce.constants import BASKET_UPDATE_OPERATIONS
from ecommerce.dataclasses import BasketUpdate


@pytest.mark.parametrize("operation", BASKET_UPDATE_OPERATIONS)
def test_basket_update_known_operation(operation):
    """A BasketUpdate takes any of the known operations."""

    assert BasketUpdate(operation=operation).operation == operation


def test_basket_update_unknown_operation():
    """A BasketUpdate refuses an operation the hooks don't know about."""

    with pytest.raises(ValueError, match="Unknown basket update operation 'remove'"):
        BasketUpdate(operation="remove")
