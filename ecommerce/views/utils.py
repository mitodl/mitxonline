"""View code shared by the legacy and v0 ecommerce API stacks."""

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response

from ecommerce.api import add_product_to_basket, generate_discount_code
from ecommerce.models import Discount, DiscountProduct, Product
from ecommerce.serializers import BulkDiscountSerializer


def create_discount_batch(data) -> list[Discount]:
    """Validate a bulk discount request and create its codes, or none of them."""
    serializer = BulkDiscountSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    try:
        return generate_discount_code(**serializer.validated_data)
    except DjangoValidationError as exc:
        # The expiration passed after the serializer checked it.
        raise serializers.ValidationError({"non_field_errors": exc.messages}) from exc


class AddBasketItemMixin:
    """
    perform_create for a basket item viewset: check the basket is the
    caller's, then add the item through the basket API, so the basket hooks
    run.
    """

    def perform_create(self, serializer):
        """Add the validated product to the validated basket, if it's ours."""

        basket = serializer.validated_data["basket"]
        if basket.user_id != self.request.user.id:
            raise NotFound

        item, _ = add_product_to_basket(
            self.request,
            basket,
            serializer.validated_data["product"],
        )
        serializer.instance = item


class AttachDiscountProductMixin:
    """
    partial_update for a viewset nested under a discount: link the product
    named by `product_id` to that discount and answer with the discount's full
    product list, serialized by the viewset's own serializer_class.

    The method docstring is the operation's description in the OpenAPI spec.
    """

    def partial_update(self, request, **kwargs):
        """Partial update for a discount product."""
        discount = get_object_or_404(Discount, pk=kwargs["parent_lookup_discount"])

        product = get_object_or_404(Product.objects, pk=request.data["product_id"])

        try:
            (_, created) = DiscountProduct.objects.get_or_create(
                discount=discount, product=product
            )
        except DjangoValidationError as exc:
            return Response(
                {"error": exc.messages[0]}, status=status.HTTP_400_BAD_REQUEST
            )

        return Response(
            self.get_serializer(
                DiscountProduct.objects.filter(discount=discount).all(), many=True
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
