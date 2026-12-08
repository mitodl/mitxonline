"""
MITxOnline ecommerce serializers
"""

from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import prefetch_related_objects
from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers

from cms.serializers import CoursePageSerializer, ProgramPageSerializer
from courses.models import Course, CourseRun, Program, ProgramRun
from ecommerce import models
from ecommerce.constants import (
    BULK_GENERATION_DISCOUNT_TYPES,
    BULK_GENERATION_REDEMPTION_TYPES,
    CYBERSOURCE_CARD_TYPES,
    DISCOUNT_TYPE_DOLLARS_OFF,
    DISCOUNT_TYPE_PERCENT_OFF,
    PAYMENT_TYPES,
    REDEMPTION_TYPE_INTERNAL,
    TRANSACTION_TYPE_REFUND,
)
from ecommerce.models import (
    Order,
    validate_discount_shape,
)
from ecommerce.tax import summarize_taxes
from flexiblepricing.api import determine_courseware_flexible_price_discount
from location.constants import GEOLOCATION_TYPE_CHOICES
from main.settings import TIME_ZONE
from users.serializers import ExtendedLegalAddressSerializer


class TaxLineSerializer(serializers.Serializer):
    """One tax charged, with its total."""

    tax_rate_name = serializers.CharField(read_only=True)
    rate = serializers.DecimalField(max_digits=7, decimal_places=4, read_only=True)
    tax_amount = serializers.DecimalField(
        max_digits=20, decimal_places=2, read_only=True
    )


class TaxRecordSerializer(TaxLineSerializer):
    """A tax charged on one basket item or order line."""

    taxable_amount = serializers.DecimalField(
        max_digits=20, decimal_places=5, read_only=True
    )
    calculated_on = serializers.DateTimeField(read_only=True)


# A money total, for the schema and to render one as the API's decimal string
# ("18.00"). Method fields return what they're given as is, and a bare Decimal
# would go out as a JSON number.
MONEY_FIELD = serializers.DecimalField(max_digits=20, decimal_places=2)


def _tax_total(tax_records) -> Decimal:
    return sum((tax.tax_amount for tax in tax_records), Decimal("0.00"))


# Tax totals for a basket. Expects the serializer to have get_discounted_price.
# Reads basket_items and their taxes through .all(), so a prefetch serves it.
class BasketTaxFieldsMixin(serializers.Serializer):
    tax_amount = serializers.SerializerMethodField()
    grand_total = serializers.SerializerMethodField()
    taxes = serializers.SerializerMethodField()

    def _tax_records(self, instance):
        return instance.get_tax_records()

    @extend_schema_field(MONEY_FIELD)
    def get_tax_amount(self, instance) -> str:
        """Get the total tax on the basket."""
        return MONEY_FIELD.to_representation(_tax_total(self._tax_records(instance)))

    @extend_schema_field(MONEY_FIELD)
    def get_grand_total(self, instance) -> str:
        """Get the price after discounts, plus tax."""
        return MONEY_FIELD.to_representation(
            Decimal(self.get_discounted_price(instance))
            + _tax_total(self._tax_records(instance))
        )

    @extend_schema_field(TaxLineSerializer(many=True))
    def get_taxes(self, instance) -> list[dict]:
        """Get the taxes on the basket, totalled by tax."""
        return TaxLineSerializer(
            summarize_taxes(self._tax_records(instance)), many=True
        ).data


# Tax totals for an order. total_price_paid already includes the tax.
class OrderTaxFieldsMixin(serializers.Serializer):
    subtotal = serializers.SerializerMethodField()
    tax_amount = serializers.SerializerMethodField()
    taxes = serializers.SerializerMethodField()

    def _tax_records(self, instance):
        return instance.get_tax_records()

    @extend_schema_field(MONEY_FIELD)
    def get_tax_amount(self, instance) -> str:
        """Get the total tax charged on the order."""
        return MONEY_FIELD.to_representation(_tax_total(self._tax_records(instance)))

    @extend_schema_field(MONEY_FIELD)
    def get_subtotal(self, instance) -> str:
        """Get the order's price before tax."""
        return MONEY_FIELD.to_representation(
            Decimal(instance.total_price_paid) - _tax_total(self._tax_records(instance))
        )

    @extend_schema_field(TaxLineSerializer(many=True))
    def get_taxes(self, instance) -> list[dict]:
        """Get the taxes charged on the order, totalled by tax."""
        return TaxLineSerializer(
            summarize_taxes(self._tax_records(instance)), many=True
        ).data


# The user's location, for baskets and orders. Declared as plain strings rather
# than left to the model's CountryField, so a record with no location ("") is
# valid in the API schema. (A comment, not a docstring: drf-spectacular would
# use a docstring as the description of serializers that lack their own.)
class UserLocationFieldsMixin(serializers.Serializer):
    location_country_code = serializers.CharField(read_only=True)
    location_source = serializers.ChoiceField(
        choices=GEOLOCATION_TYPE_CHOICES, read_only=True
    )


class ProgramRunProductPurchasableObjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProgramRun
        fields = [
            "id",
            "run_tag",
            "start_date",
            "end_date",
        ]


class CoursePageObjectField(serializers.RelatedField):
    def to_representation(self, value):
        return CoursePageSerializer(instance=value).data


class CourseProductPurchasableObjectSerializer(serializers.ModelSerializer):
    page = CoursePageObjectField(read_only=True)

    class Meta:
        model = Course
        fields = ["id", "title", "page"]


class CourseRunProductPurchasableObjectSerializer(serializers.ModelSerializer):
    course = CourseProductPurchasableObjectSerializer(read_only=True)
    readable_id = serializers.CharField(source="text_id")

    class Meta:
        model = CourseRun
        fields = [
            "id",
            "title",
            "run_tag",
            "start_date",
            "end_date",
            "course",
            "readable_id",
            "enrollment_start",
            "enrollment_end",
            "course_number",
        ]


class ProgramPageObjectField(serializers.RelatedField):
    def to_representation(self, value):
        return ProgramPageSerializer(instance=value).data


class ProgramProductPurchasableObjectSerializer(serializers.ModelSerializer):
    page = ProgramPageObjectField(read_only=True)

    class Meta:
        model = Program
        fields = ["id", "title", "readable_id", "page"]


class InvalidPurchasableObjectTypeError(Exception):
    """Exception raised for invalid purchasable object types."""


class ProductPurchasableObjectField(serializers.RelatedField):
    """Field for serializing purchasable objects (CourseRun, ProgramRun, or Program)"""

    @extend_schema_field(
        {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "run_tag": {"type": "string"},
                        "start_date": {"type": "string", "format": "date-time"},
                        "end_date": {"type": "string", "format": "date-time"},
                    },
                },
                {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "title": {"type": "string"},
                        "run_tag": {"type": "string"},
                        "start_date": {"type": "string", "format": "date-time"},
                        "end_date": {"type": "string", "format": "date-time"},
                        "course": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "title": {"type": "string"},
                                "page": {"type": "object"},
                            },
                        },
                        "readable_id": {"type": "string"},
                        "enrollment_start": {"type": "string", "format": "date-time"},
                        "enrollment_end": {"type": "string", "format": "date-time"},
                        "course_number": {"type": "string"},
                    },
                },
                {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "title": {"type": "string"},
                        "readable_id": {"type": "string"},
                        "page": {"type": "object"},
                    },
                },
            ]
        }
    )
    def to_representation(self, value):
        """Serialize the purchasable object using appropriate serializer"""
        if isinstance(value, ProgramRun):
            return ProgramRunProductPurchasableObjectSerializer(instance=value).data
        elif isinstance(value, CourseRun):
            return CourseRunProductPurchasableObjectSerializer(instance=value).data
        elif isinstance(value, Program):
            return ProgramProductPurchasableObjectSerializer(instance=value).data

        error_message = (
            f"Unexpected type for Product.purchasable_object: {value.__class__}"
        )
        raise InvalidPurchasableObjectTypeError(error_message)


class BaseProductSerializer(serializers.ModelSerializer):
    """Simple serializer for Product without related purchasable objects"""

    class Meta:
        fields = [
            "id",
            "price",
            "description",
            "is_active",
        ]
        model = models.Product


class ProductSerializer(BaseProductSerializer):
    purchasable_object = ProductPurchasableObjectField(read_only=True)

    class Meta:
        fields = BaseProductSerializer.Meta.fields + [  # noqa: RUF005
            "purchasable_object",
        ]
        model = models.Product


def discount_is_price_neutral(discount) -> bool:
    """
    Whether a discount is display noise in a cart: one of the shapes that can
    never move a price.

    A percent-off or dollars-off discount of 0 subtracts nothing. A
    paid-amount-off discount stores 0 too but is not in this set: its value is
    resolved per user, and it only attaches to a basket when a source resolves
    (Discount.is_redeemable_by), so an attached one always moves the price.

    A fixed-price discount is not in this set even at 0 — it sets the price
    rather than reducing it, and a fixed price equal to the product price is a
    real B2B-contract shape the shopper needs to see confirmed.
    """
    return discount.amount == 0 and discount.discount_type in (
        DISCOUNT_TYPE_PERCENT_OFF,
        DISCOUNT_TYPE_DOLLARS_OFF,
    )


class DiscountShapeMixin:
    """
    Runs the Discount shape rules over the merged field values, so a PATCH that
    would make the stored row invalid is a 400 rather than an unconverted
    ValidationError out of Model.save(). Also enforces the one rule those
    row-local checks cannot see: an internal discount may not be re-typed.

    Mix into any serializer that writes a Discount.
    """

    def validate(self, attrs):
        def _merged(name, default=None):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, default)

        # An internal discount's code is visible on receipts, so any other
        # redemption type would make that code live. The model cannot carry
        # this rule: by the time save() runs, the instance holds the new value
        # and the stored one is gone.
        if (
            self.instance is not None
            and self.instance.redemption_type == REDEMPTION_TYPE_INTERNAL
            and _merged("redemption_type") != REDEMPTION_TYPE_INTERNAL
        ):
            raise serializers.ValidationError(
                {"redemption_type": "An internal discount cannot change type."}
            )

        validate_discount_shape(
            discount_type=_merged("discount_type"),
            redemption_type=_merged("redemption_type"),
            amount=_merged("amount"),
            automatic=_merged("automatic", default=False),
            discount=self.instance,
        )

        return super().validate(attrs)


class DiscountSerializer(DiscountShapeMixin, serializers.ModelSerializer):
    """Serializes a discount."""

    class Meta:
        model = models.Discount
        fields = [
            "id",
            "amount",
            "automatic",
            "discount_type",
            "redemption_type",
            "max_redemptions",
            "discount_code",
            "payment_type",
            "is_redeemed",
            "activation_date",
            "expiration_date",
        ]
        depth = 2


class BasketItemSerializer(serializers.ModelSerializer):
    """BasketItem model serializer"""

    class Meta:
        model = models.BasketItem
        # Adding a product that's already in the basket is fine: the views add
        # through add_product_to_basket, which updates the existing item. So
        # drop the validator DRF builds from the (basket, product) constraint.
        validators = []
        fields = [
            "basket",
            "product",
            "id",
        ]


class BasketSerializer(UserLocationFieldsMixin, serializers.ModelSerializer):
    """Basket model serializer"""

    basket_items = serializers.SerializerMethodField()

    @extend_schema_field(BasketItemSerializer(many=True))
    def get_basket_items(self, instance):
        """Get items in the basket"""
        return [
            BasketItemSerializer(instance=basket, context=self.context).data
            for basket in instance.basket_items.select_related("product")
        ]

    class Meta:
        fields = [
            "id",
            "user",
            "basket_items",
            "location_country_code",
            "location_source",
        ]
        model = models.Basket


@extend_schema_serializer(component_name="BasketDiscountDetail")
class BasketDiscountSerializer(serializers.ModelSerializer):
    """BasketDiscount model serializer"""

    redeemed_discount = DiscountSerializer()
    redeemed_basket = BasketSerializer()

    class Meta:
        model = models.BasketDiscount
        fields = ["redeemed_discount", "redeemed_basket"]
        depth = 1


class RedeemedDiscountSerializer(serializers.ModelSerializer):
    """DiscountRedemption model serializer"""

    class Meta:
        model = models.DiscountRedemption
        fields = ["redeemed_discount"]
        depth = 1


class NestedBasketSerializer(serializers.ModelSerializer):
    """
    A basket nested in a basket item.

    Lists its fields, rather than nesting with depth, so fields added to Basket
    (such as the user's location and IP) aren't exposed here by accident.
    """

    class Meta:
        model = models.Basket
        fields = ["id", "created_on", "updated_on", "anonymous_id", "user"]


class BasketItemWithProductSerializer(serializers.ModelSerializer):
    basket = NestedBasketSerializer(read_only=True)
    taxes = TaxRecordSerializer(many=True, read_only=True)
    product = serializers.SerializerMethodField()

    def get_product(self, instance):
        return ProductSerializer(instance=instance.product, context=self.context).data

    class Meta:
        model = models.BasketItem
        fields = ["basket", "product", "id", "taxes"]
        depth = 1


class BasketWithProductSerializer(
    BasketTaxFieldsMixin, UserLocationFieldsMixin, serializers.ModelSerializer
):
    """Serializer for Basket model with product details"""

    basket_items = serializers.SerializerMethodField()
    total_price = serializers.SerializerMethodField()
    discounted_price = serializers.SerializerMethodField()
    discounts = serializers.SerializerMethodField()

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "basket": {"type": "integer"},
                    "product": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "price": {"type": "number"},
                            "description": {"type": "string"},
                            "is_active": {"type": "boolean"},
                            "purchasable_object": {"type": "object"},
                        },
                    },
                    "id": {"type": "integer"},
                },
            },
        }
    )
    def get_basket_items(self, instance) -> list[dict[str, any]]:
        """
        Get items in the basket with their associated product details

        Args:
            instance: Basket model instance

        Returns:
            List of serialized basket items with product details
        """
        # One prefetch shared with Basket.get_tax_records, so a cart read
        # loads the tax rows once.
        prefetch_related_objects(
            [instance], "basket_items__product", "basket_items__taxes"
        )
        return [
            BasketItemWithProductSerializer(instance=basket, context=self.context).data
            for basket in instance.basket_items.all()
        ]

    @extend_schema_field(Decimal)
    def get_total_price(self, instance) -> Decimal:
        """Get total price of all items in basket before discounts"""
        return sum(
            basket_item.base_price
            for basket_item in instance.basket_items.select_related("product")
        )

    @extend_schema_field(Decimal)
    def get_discounted_price(self, instance) -> Decimal:
        """Get total price after any discounts are applied"""
        discounts = instance.discounts.all()
        if discounts.count() == 0:
            return self.get_total_price(instance)
        return sum(
            basket_item.discounted_price
            for basket_item in instance.basket_items.select_related("product")
        )

    @extend_schema_field(BasketDiscountSerializer(many=True))
    def get_discounts(self, instance) -> list[dict[str, any]]:
        """
        Serialize the basket's discounts, skipping the price-neutral ones.

        Args:
            instance: Basket instance

        Returns:
            List of serialized basket discount records
        """
        return [
            BasketDiscountSerializer(discount_record, context=self.context).data
            for discount_record in instance.discounts.all()
            if not discount_is_price_neutral(discount_record.redeemed_discount)
        ]

    class Meta:
        model = models.Basket
        fields = [
            "id",
            "user",
            "anonymous_id",
            "basket_items",
            "total_price",
            "discounted_price",
            "discounts",
            "location_country_code",
            "location_source",
            "tax_amount",
            "grand_total",
            "taxes",
        ]


class LineSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)
    quantity = serializers.IntegerField()
    item_description = serializers.CharField()
    unit_price = serializers.DecimalField(max_digits=9, decimal_places=2)
    total_price = serializers.DecimalField(max_digits=9, decimal_places=2)
    id = serializers.IntegerField()

    taxes = TaxRecordSerializer(many=True, read_only=True)

    class Meta:
        fields = [
            "quantity",
            "item_description",
            "content_type",
            "unit_price",
            "total_price",
            "id",
            "product",
            "taxes",
        ]
        model = models.Line


class OrderSerializer(
    OrderTaxFieldsMixin, UserLocationFieldsMixin, serializers.ModelSerializer
):
    lines = serializers.SerializerMethodField()
    discounts = serializers.SerializerMethodField()
    refunds = serializers.SerializerMethodField()
    purchaser = serializers.SerializerMethodField()
    transactions = serializers.SerializerMethodField()
    street_address = serializers.SerializerMethodField()
    refund_eligible = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_refund_eligible(self, instance):
        return instance.is_refund_eligible

    @extend_schema_field(LineSerializer(many=True))
    def get_lines(self, instance):
        """Get product information along with applied discounts"""
        return TransactionLineSerializer(instance.lines, many=True).data

    @extend_schema_field(RedeemedDiscountSerializer(many=True))
    def get_discounts(self, instance):
        discounts = []
        for discount in instance.discounts.all():
            discounts.append(RedeemedDiscountSerializer(discount).data)  # noqa: PERF401
        return discounts

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "amount": {"type": "number"},
                    "date": {"type": "string", "format": "date-time"},
                },
            },
        }
    )
    def get_refunds(self, instance):
        refunds = []
        for transaction in (
            models.Transaction.objects.filter(order=instance)
            .filter(transaction_type=TRANSACTION_TYPE_REFUND)
            .all()
        ):
            refunds.append(  # noqa: PERF401
                {"amount": transaction.amount, "date": transaction.created_on}
            )

        return refunds

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "card_number": {"type": "string"},
                "card_type": {"type": "string"},
                "name": {"type": "string"},
                "bill_to_email": {"type": "string"},
                "payment_method": {"type": "string"},
            },
        }
    )
    def get_transactions(self, instance):
        """Get transaction information if it exists"""
        transaction = instance.transactions.order_by("-created_on").first()
        if transaction:
            data = {
                "card_number": None,
                "card_type": None,
                "name": None,
                "bill_to_email": None,
                "payment_method": None,
            }

            if "req_card_number" in transaction.data:
                data["card_number"] = transaction.data["req_card_number"]
            if (
                "req_card_type" in transaction.data
                and transaction.data["req_card_type"] in CYBERSOURCE_CARD_TYPES
            ):
                data["card_type"] = CYBERSOURCE_CARD_TYPES[
                    transaction.data["req_card_type"]
                ]
            if "req_payment_method" in transaction.data:
                data["payment_method"] = transaction.data["req_payment_method"]
            if "req_bill_to_email" in transaction.data:
                data["bill_to_email"] = transaction.data["req_bill_to_email"]
            if (
                "req_bill_to_forename" in transaction.data
                or "req_bill_to_surname" in transaction.data
            ):
                data["name"] = (
                    f"{transaction.data.get('req_bill_to_forename')} {transaction.data.get('req_bill_to_surname')}"
                )
            return data
        return None

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "line": {"type": "array", "items": {"type": "string"}},
                "postal_code": {"type": "string"},
                "state": {"type": "string"},
                "city": {"type": "string"},
                "country": {"type": "string"},
            },
        }
    )
    def get_street_address(self, instance):
        """Get the address information from the transaction"""
        transaction = instance.transactions.order_by("-created_on").first()
        if transaction:
            street_address = {
                "line": [],
                "postal_code": None,
                "state": None,
                "city": None,
                "country": None,
            }

            if "req_bill_to_address_line1" in transaction.data:
                street_address["line"].append(
                    transaction.data["req_bill_to_address_line1"]
                )
            if "req_bill_to_address_line2" in transaction.data:
                street_address["line"].append(
                    transaction.data["req_bill_to_address_line2"]
                )
            if "req_bill_to_address_postal_code" in transaction.data:
                street_address["postal_code"] = transaction.data[
                    "req_bill_to_address_postal_code"
                ]
            if "req_bill_to_address_state" in transaction.data:
                street_address["state"] = transaction.data["req_bill_to_address_state"]
            if "req_bill_to_address_city" in transaction.data:
                street_address["city"] = transaction.data["req_bill_to_address_city"]
            if "req_bill_to_address_country" in transaction.data:
                street_address["country"] = transaction.data[
                    "req_bill_to_address_country"
                ]

            return street_address
        return None

    @extend_schema_field(ExtendedLegalAddressSerializer(many=True))
    def get_purchaser(self, instance):
        """Get the purchaser infrmation"""
        return ExtendedLegalAddressSerializer(instance.purchaser.legal_address).data

    class Meta:
        fields = [
            "id",
            "state",
            "purchaser",
            "total_price_paid",
            "lines",
            "discounts",
            "refunds",
            "reference_number",
            "created_on",
            "transactions",
            "street_address",
            "refund_eligible",
            "location_country_code",
            "location_source",
            "subtotal",
            "tax_amount",
            "taxes",
        ]
        model = models.Order


class OrderHistorySerializer(serializers.ModelSerializer):
    titles = serializers.SerializerMethodField()
    lines = LineSerializer(many=True)
    refund_eligible = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_refund_eligible(self, instance):
        return instance.is_refund_eligible

    @extend_schema_field(serializers.ListField)
    def get_titles(self, instance):
        titles = []

        for line in instance.lines.all():
            product = line.product
            content_type = line.product_content_type
            if content_type.model == "courserun":
                titles.append(product.purchasable_object.course.title)
            elif content_type.model == "programrun":
                titles.append(product.description)
            else:
                titles.append(f"No Title - {product.id}")

        return titles

    class Meta:
        fields = [
            "id",
            "state",
            "reference_number",
            "purchaser",
            "total_price_paid",
            "lines",
            "created_on",
            "titles",
            "updated_on",
            "refund_eligible",
        ]
        model = models.Order
        depth = 1


class ProductFlexibilePriceSerializer(BaseProductSerializer):
    product_flexible_price = serializers.SerializerMethodField()

    @extend_schema_field(DiscountSerializer(allow_null=True))
    def get_product_flexible_price(self, instance):
        if "request" not in self.context:
            return None

        discount_record = determine_courseware_flexible_price_discount(
            instance, self.context["request"].user
        )
        if not discount_record:
            return None

        return DiscountSerializer(discount_record, context=self.context).data

    class Meta:
        fields = BaseProductSerializer.Meta.fields + [  # noqa: RUF005
            "product_flexible_price",
        ]
        model = models.Product


class NestedRedeemedOrderSerializer(serializers.ModelSerializer):
    """
    An order nested in a discount redemption.

    Lists its fields, rather than nesting with depth, so fields added to Order
    (such as the user's location and IP) aren't exposed here by accident.
    """

    class Meta:
        model = models.Order
        fields = [
            "id",
            "created_on",
            "updated_on",
            "state",
            "purchaser",
            "total_price_paid",
            "reference_number",
            "gateway_type",
        ]


class DiscountRedemptionSerializer(serializers.ModelSerializer):
    redeemed_order = NestedRedeemedOrderSerializer(read_only=True)

    class Meta:
        model = models.DiscountRedemption
        fields = [
            "id",
            "redemption_date",
            "redeemed_by",
            "redeemed_discount",
            "redeemed_order",
        ]
        read_only_fields = [
            "redemption_date",
            "redeemed_by",
            "redeemed_discount",
            "redeemed_order",
        ]
        depth = 1


class DiscountProductSerializer(serializers.ModelSerializer):
    product = ProductSerializer()
    discount = DiscountSerializer()

    class Meta:
        model = models.DiscountProduct
        fields = [
            "id",
            "discount",
            "product",
        ]


MAX_PERCENT_OFF = Decimal(100)


class BulkDiscountSerializer(serializers.Serializer):
    """For validating bulk discount requests."""

    # Every field generate_discount_code honors has to be declared here: the
    # views pass validated_data, so an undeclared key is dropped rather than
    # reaching the function. redemption_type in particular is load-bearing —
    # the staff dashboard's bulk form sends it.
    discount_type = serializers.ChoiceField(choices=BULK_GENERATION_DISCOUNT_TYPES)
    redemption_type = serializers.ChoiceField(
        choices=BULK_GENERATION_REDEMPTION_TYPES, required=False
    )
    payment_type = serializers.ChoiceField(choices=PAYMENT_TYPES)
    amount = serializers.DecimalField(max_digits=9, decimal_places=2)
    one_time = serializers.BooleanField(default=False)
    once_per_user = serializers.BooleanField(default=False)
    activates = serializers.DateTimeField(
        required=False, default_timezone=ZoneInfo(TIME_ZONE)
    )
    expires = serializers.DateTimeField(
        required=False, default_timezone=ZoneInfo(TIME_ZONE)
    )
    prefix = serializers.CharField(
        max_length=63,
        required=False,
        help_text="Generate codes from this prefix plus a UUID.",
    )
    count = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="How many codes to generate from prefix. Defaults to 1.",
    )
    codes = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        help_text="The exact codes to create, instead of generating from a prefix.",
    )

    def validate(self, attrs):
        """Reject the input shapes generate_discount_code raises a bare Exception on."""
        if (
            attrs["discount_type"] == DISCOUNT_TYPE_PERCENT_OFF
            and attrs["amount"] > MAX_PERCENT_OFF
        ):
            msg = f"A percent-off discount cannot exceed {MAX_PERCENT_OFF}%."
            raise serializers.ValidationError({"amount": msg})

        if bool(attrs.get("codes")) == bool(attrs.get("prefix")):
            msg = "Supply either codes, or a prefix to generate them from."
            raise serializers.ValidationError({"codes": msg})

        if attrs.get("codes") and "count" in attrs:
            msg = "count applies only when generating codes from a prefix."
            raise serializers.ValidationError({"count": msg})

        return attrs


class UserDiscountSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.UserDiscount
        fields = [
            "id",
            "discount",
            "user",
        ]


class UserDiscountMetaSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.UserDiscount
        fields = [
            "id",
            "discount",
            "user",
        ]
        depth = 1


class TransactionDataSerializer(serializers.BaseSerializer):
    """
    Base serializer for transaction data - pulls just the data from a supplied
    Order object.
    """

    def to_representation(self, instance):
        if not isinstance(instance, Order):
            raise AttributeError  # noqa: TRY004

        transaction = instance.transactions.order_by("-created_on").first()

        return transaction  # noqa: RET504


class TransactionPurchaseSerializer(TransactionDataSerializer):
    """
    Serializes the purchase data out of the transaction.
    """

    def to_representation(self, instance):
        transaction = super().to_representation(instance).data

        data = {
            "card_number": None,
            "card_type": None,
            "name": None,
            "bill_to_email": None,
            "payment_method": None,
        }

        if "req_card_number" in transaction:
            data["card_number"] = transaction["req_card_number"]
        if (
            "req_card_type" in transaction
            and transaction["req_card_type"] in CYBERSOURCE_CARD_TYPES
        ):
            data["card_type"] = CYBERSOURCE_CARD_TYPES[transaction["req_card_type"]]
        if "req_payment_method" in transaction:
            data["payment_method"] = transaction["req_payment_method"]
        if "req_bill_to_email" in transaction:
            data["bill_to_email"] = transaction["req_bill_to_email"]
        if (
            "req_bill_to_forename" in transaction
            or "req_bill_to_surname" in transaction
        ):
            data["name"] = (
                f"{transaction['req_bill_to_forename']} {transaction['req_bill_to_surname']}"
            )

        return data


class TransactionPurchaserSerializer(TransactionDataSerializer):
    def to_representation(self, instance):
        """
        Get the purchaser information. Per discussion on this, the extended
        address data comes from the CyberSource payload.
        See https://github.com/mitodl/mitxonline/issues/532
        """
        transaction = super().to_representation(instance).data

        fields = {
            "name": instance.purchaser.name,
            "country": instance.purchaser.legal_address.country,
            "email": instance.purchaser.email,
            "street_address": [],
            "street_address_1": None,
            "street_address_2": None,
            "street_address_3": None,
            "street_address_4": None,
            "street_address_5": None,
            "city": "",
            "state_or_territory": "",
            "postal_code": "",
            "company": "",
        }

        if "req_bill_to_email" in transaction:
            fields["email"] = transaction["req_bill_to_email"]

        if "req_bill_to_address_line1" in transaction:
            fields["street_address_1"] = transaction["req_bill_to_address_line1"]

        if "req_bill_to_address_line2" in transaction:
            fields["street_address_2"] = transaction["req_bill_to_address_line2"]

        if "req_bill_to_address_line3" in transaction:
            fields["street_address_3"] = transaction["req_bill_to_address_line3"]

        if "req_bill_to_address_city" in transaction:
            fields["city"] = transaction["req_bill_to_address_city"]

        if "req_bill_to_address_state" in transaction:
            fields["state_or_territory"] = transaction["req_bill_to_address_state"]

        if "req_bill_to_address_country" in transaction:
            fields["country"] = transaction["req_bill_to_address_country"]

        if "req_bill_to_address_postal_code" in transaction:
            fields["postal_code"] = transaction["req_bill_to_address_postal_code"]

        return fields

    def get_street_address(self, instance):  # noqa: ARG002
        street_address = [  # noqa: F841
            line
            for line in [
                self.street_address_1,
                self.street_address_2,
                self.street_address_3,
                self.street_address_4,
                self.street_address_5,
            ]
            if line
        ]


class TransactionOrderSerializer(serializers.ModelSerializer):
    class Meta:
        model = Order
        fields = ["id", "created_on", "reference_number"]
        read_only_fields = fields


class TransactionLineSerializer(serializers.BaseSerializer):
    def to_representation(self, instance):
        total_paid = instance.discounted_price
        discount = instance.product.price * instance.quantity - total_paid

        content_object = instance.product.purchasable_object
        (content_title, readable_id) = (None, None)

        if isinstance(content_object, Program):
            content_title = content_object.title
            readable_id = content_object.readable_id
        elif isinstance(content_object, CourseRun):
            readable_id = content_object.course.readable_id
            content_title = f"{content_object.course_number} {content_object.title}"

        # Add content_type from product's content_type model
        content_type = (
            instance.product.content_type.model
            if hasattr(instance.product, "content_type")
            else None
        )

        line = dict(  # noqa: C408
            quantity=instance.quantity,
            total_paid=str(total_paid),
            tax_paid=str(instance.tax_amount),
            discount=str(discount),
            CEUs=None,
            content_title=content_title,
            readable_id=readable_id,
            price=str(instance.product.price),
            start_date=content_object.start_date,
            end_date=content_object.end_date,
            content_type=content_type,
        )

        return line  # noqa: RET504


class OrderReceiptSerializer(OrderTaxFieldsMixin, serializers.ModelSerializer):
    """
    Serializer for extracting receipt info from an Order object
    This hews pretty closely to the data format in xPro but modified a bit
    for MITxOnline's data model.
    """

    lines = serializers.SerializerMethodField()
    purchaser = serializers.SerializerMethodField()
    coupon = serializers.SerializerMethodField()
    order = serializers.SerializerMethodField()
    receipt = serializers.SerializerMethodField()

    def get_receipt(self, instance):
        """
        Difference from xPRO: here we call it a transaction
        """
        return TransactionPurchaseSerializer(instance).data

    def get_lines(self, instance):
        """Get product information along with applied discounts"""
        return TransactionLineSerializer(instance.lines, many=True).data

    def get_order(self, instance):
        """Get order-specific information"""
        return TransactionOrderSerializer(instance).data

    def get_coupon(self, instance):
        """Get discount code from the discount redemption if available"""
        coupon_redemption = instance.discounts.first()
        if not coupon_redemption:
            return None
        return DiscountRedemptionSerializer(coupon_redemption).data

    def get_purchaser(self, instance):
        return TransactionPurchaserSerializer(instance).data

    class Meta:
        fields = [
            "purchaser",
            "lines",
            "coupon",
            "order",
            "receipt",
            "subtotal",
            "tax_amount",
            "taxes",
        ]
        model = models.Order
