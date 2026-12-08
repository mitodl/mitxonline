"""
MITxOnline ecommerce serializers
"""

from decimal import Decimal

import stripe
from django.contrib.auth import get_user_model
from django.db import transaction
from drf_spectacular.extensions import OpenApiSerializerFieldExtension
from drf_spectacular.utils import (
    PolymorphicProxySerializer,
    extend_schema_field,
    extend_schema_serializer,
)
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError

from cms.serializers import CoursePageSerializer, ProgramPageSerializer
from courses.constants import (
    CONTENT_TYPE_MODEL_COURSE,
    CONTENT_TYPE_MODEL_COURSERUN,
    CONTENT_TYPE_MODEL_PROGRAM,
    CONTENT_TYPE_MODEL_PROGRAMRUN,
)
from courses.models import Course, CourseRun, Program, ProgramRun
from ecommerce import models
from ecommerce.api import establish_basket_for_request
from ecommerce.constants import (
    CYBERSOURCE_CARD_TYPES,
    DISCOUNT_SOURCE_TYPES,
    DISCOUNT_TYPES,
    PAYMENT_TYPES,
    TRANSACTION_TYPE_REFUND,
    DiscountApplication,
)
from ecommerce.discount_sources import credited_courseware
from ecommerce.models import (
    BasketItem,
    Order,
    OrderRefundStatus,
    OrderStatus,
    RefundReasonChoices,
    RefundRequest,
    RefundRequestStatus,
)
from ecommerce.serializers import (
    BasketTaxFieldsMixin,
    DiscountShapeMixin,
    NestedBasketSerializer,
    OrderTaxFieldsMixin,
    TaxRecordSerializer,
    UserLocationFieldsMixin,
    discount_is_price_neutral,
)
from flexiblepricing.api import determine_courseware_flexible_price_discount
from main.constants import (
    USER_MSG_TYPE_B2B_ERROR_MISSING_ENROLLMENT_CODE,
    USER_MSG_TYPE_B2B_INVALID_BASKET,
    USER_MSG_TYPE_BASKET_EMPTY,
    USER_MSG_TYPE_COURSE_NON_UPGRADABLE,
    USER_MSG_TYPE_DISCOUNT_INVALID,
    USER_MSG_TYPE_ENROLL_BLOCKED,
    USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
    USER_MSG_TYPE_ENROLL_DUPLICATED,
    USER_MSG_TYPE_PAYMENT_ERROR,
    USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
    USER_MSG_TYPE_LOCATION_CHANGED,
    USER_MSG_TYPE_PROFILE_INCOMPLETE,
)
from main.serializers import DecimalMethodField
from users.serializers import (
    ExtendedLegalAddressSerializer,
    PublicUserSerializer,
    UserSerializer,
)

User = get_user_model()


class V0DiscountSerializer(DiscountShapeMixin, serializers.ModelSerializer):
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


class TransactionLineSerializer(serializers.Serializer):
    """Serializes a line item from a transaction."""

    quantity = serializers.IntegerField()
    CEUs = serializers.CharField()
    content_title = serializers.CharField()
    content_type = serializers.CharField()
    readable_id = serializers.CharField()
    start_date = serializers.DateTimeField()
    end_date = serializers.DateTimeField()
    # These pricing fields get cast to str in to_representation.
    total_paid = serializers.CharField()
    tax_paid = serializers.CharField()
    discount = serializers.CharField()
    price = serializers.CharField()
    has_free_audit = serializers.BooleanField()

    def to_representation(self, instance):
        """Returns the representation of the object."""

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
            content_type=content_type,
            readable_id=readable_id,
            price=str(instance.product.price),
            # `purchasable_object` is a generic FK and dangles if the courseware
            # object was deleted; the receipt still has to serialize.
            start_date=content_object.start_date if content_object else None,
            end_date=content_object.end_date if content_object else None,
            # Refunding drops the learner to the audit track, unless there is
            # no audit track, in which case they lose access altogether. The
            # refund modal warns about whichever applies.
            has_free_audit=(content_object.has_free_audit if content_object else False),
        )

        return line  # noqa: RET504


class PurchasableObjectTypeField(serializers.Field):
    """
    A purchasable object's `type`, which says which purchasable_object variant
    a client has. Always `value`, the variant model's ContentType name.
    """

    def __init__(self, value, **kwargs):
        self.value = value
        super().__init__(source="*", read_only=True, **kwargs)

    def to_representation(self, _instance):
        return self.value


class PurchasableObjectTypeFieldExtension(OpenApiSerializerFieldExtension):
    """
    Documents `type` as an enum of its one value. JSON Schema validators ignore
    the purchasable_object oneOf's `discriminator`, and the variants share
    fields, so the single value is what lets a validator match exactly one.
    """

    target_class = PurchasableObjectTypeField

    def map_serializer_field(self, auto_schema, direction):  # noqa: ARG002
        return {"type": "string", "enum": [self.target.value]}


class ProgramRunProductPurchasableObjectSerializer(serializers.ModelSerializer):
    type = PurchasableObjectTypeField(CONTENT_TYPE_MODEL_PROGRAMRUN)

    class Meta:
        model = ProgramRun
        fields = [
            "id",
            "type",
            "run_tag",
            "start_date",
            "end_date",
        ]


class CourseProductPurchasableObjectSerializer(serializers.ModelSerializer):
    page = CoursePageSerializer(read_only=True, allow_null=True)

    class Meta:
        model = Course
        fields = ["id", "title", "page"]


class CourseRunProductPurchasableObjectSerializer(serializers.ModelSerializer):
    type = PurchasableObjectTypeField(CONTENT_TYPE_MODEL_COURSERUN)
    course = CourseProductPurchasableObjectSerializer(read_only=True)
    readable_id = serializers.CharField(source="text_id")

    class Meta:
        model = CourseRun
        fields = [
            "id",
            "type",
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


class ProgramProductPurchasableObjectSerializer(serializers.ModelSerializer):
    type = PurchasableObjectTypeField(CONTENT_TYPE_MODEL_PROGRAM)
    page = ProgramPageSerializer(read_only=True, allow_null=True)

    class Meta:
        model = Program
        fields = ["id", "type", "title", "readable_id", "page"]


class InvalidPurchasableObjectTypeError(Exception):
    """Exception raised for invalid purchasable object types."""


class ProductPurchasableObjectField(serializers.RelatedField):
    """Field for serializing purchasable objects (CourseRun, ProgramRun, or Program)"""

    schema_component_name = "ProductPurchasableObject"
    serializer_classes = {
        ProgramRun: ProgramRunProductPurchasableObjectSerializer,
        CourseRun: CourseRunProductPurchasableObjectSerializer,
        Program: ProgramProductPurchasableObjectSerializer,
    }

    def to_representation(self, value):
        """Serialize the purchasable object using appropriate serializer"""
        for model, serializer_class in self.serializer_classes.items():
            if isinstance(value, model):
                return serializer_class(instance=value).data

        error_message = (
            f"Unexpected type for Product.purchasable_object: {value.__class__}"
        )
        raise InvalidPurchasableObjectTypeError(error_message)


class PurchasableObjectFieldExtension(OpenApiSerializerFieldExtension):
    """
    Documents a purchasable-object field as a oneOf of its serializers, told
    apart by `type`.

    The field is read-only, so it has no request schema. Resolving the variant
    serializers for the request direction anyway (as @extend_schema_field does)
    publishes a set of *Request components that nothing references.
    """

    target_class = ProductPurchasableObjectField
    match_subclasses = True

    def map_serializer_field(self, auto_schema, direction):
        if direction == "request":
            return None
        field = self.target
        proxy = PolymorphicProxySerializer(
            component_name=field.schema_component_name,
            serializers={
                serializer_class().fields["type"].value: serializer_class
                for serializer_class in field.serializer_classes.values()
            },
            resource_type_field_name="type",
        )
        return auto_schema.resolve_serializer(proxy, direction).ref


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
    """Serializes a product, including the purchasable object."""

    # Deleting a run or program leaves its product in place and active: the
    # `delete_protect` rule on `ecommerce_product` discards the cascade's
    # DELETE. Such a product has no `purchasable_object`.
    purchasable_object = ProductPurchasableObjectField(read_only=True, allow_null=True)

    class Meta:
        fields = [
            *BaseProductSerializer.Meta.fields,
            "purchasable_object",
        ]
        model = models.Product


class BasketItemSerializer(serializers.ModelSerializer):
    """BasketItem model serializer"""

    def create(self, validated_data):
        """Always add the item to the requester's own basket."""

        request = self.context["request"]
        product = validated_data.get("product")

        # Lock the basket row so concurrent identical POSTs can't both insert.
        with transaction.atomic():
            basket = establish_basket_for_request(request, for_update=True)
            item = BasketItem.objects.filter(basket=basket, product=product).first()
            if item is None:
                item = BasketItem.objects.create(basket=basket, product=product)

        return item

    def update(self, instance, validated_data):
        """Change the item's product, under the basket lock to avoid duplicates."""

        product = validated_data.get("product")

        # Hold the same basket row lock as create() so concurrent PATCHes can't
        # both pass the duplicate check and leave duplicate products in the basket.
        with transaction.atomic():
            try:
                models.Basket.objects.select_for_update().get(pk=instance.basket_id)

                # The view loaded the item before we held the lock; a concurrent
                # cart replacement may have deleted it (or its basket) since.
                # Re-fetch under the lock so we never save a deleted instance.
                instance = BasketItem.objects.select_for_update().get(
                    pk=instance.pk, basket_id=instance.basket_id
                )
            except (models.Basket.DoesNotExist, BasketItem.DoesNotExist):
                raise NotFound from None

            if (
                product is not None
                and BasketItem.objects.filter(
                    basket_id=instance.basket_id, product=product
                )
                .exclude(pk=instance.pk)
                .exists()
            ):
                raise ValidationError({"product": "Product is already in the basket."})

            return super().update(instance, validated_data)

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
        read_only_fields = [
            "basket",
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

    redeemed_discount = V0DiscountSerializer()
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
    # No max_digits: a total grows with each item's quantity, so it has no
    # ceiling to document.
    total_price = DecimalMethodField(
        max_digits=None,
        decimal_places=2,
        help_text="Get total price of all items in basket before discounts",
    )
    discounted_price = DecimalMethodField(
        max_digits=None,
        decimal_places=2,
        help_text="Get total price after any discounts are applied",
    )
    discounts = serializers.SerializerMethodField()

    @extend_schema_field(BasketItemWithProductSerializer(many=True))
    def get_basket_items(self, instance):
        """
        Get items in the basket with their associated product details

        Args:
            instance: Basket model instance

        Returns:
            List of serialized basket items with product details
        """
        return [
            BasketItemWithProductSerializer(instance=basket, context=self.context).data
            for basket in instance.basket_items.select_related(
                "product"
            ).prefetch_related("taxes")
        ]

    def get_total_price(self, instance) -> Decimal:
        """Get total price of all items in basket before discounts"""
        return Decimal(
            sum(
                basket_item.base_price
                for basket_item in instance.basket_items.select_related("product")
            )
        )

    def get_discounted_price(self, instance) -> Decimal:
        """Get total price after any discounts are applied"""
        discounts = instance.discounts.all()
        if discounts.count() == 0:
            return self.get_total_price(instance)
        return Decimal(
            sum(
                basket_item.discounted_price
                for basket_item in instance.basket_items.select_related("product")
            )
        )

    @extend_schema_field(BasketDiscountSerializer(many=True))
    def get_discounts(self, instance) -> list[BasketDiscountSerializer]:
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


class AddDiscountResponseSerializer(BasketWithProductSerializer):
    """
    The basket after a discount code was submitted, plus what happened to the
    code. A code that isn't valid for the basket gets the same 404 as an
    unknown code, so "not_valid" never appears here.
    """

    # The view passes the outcome in the serializer context as
    # "discount_result" (a DiscountApplication).
    discount_result = serializers.SerializerMethodField()

    @extend_schema_field(
        serializers.ChoiceField(
            choices=[
                DiscountApplication.APPLIED,
                DiscountApplication.NOT_BETTER,
                DiscountApplication.CONTRACT_CODE_KEPT,
            ]
        )
    )
    def get_discount_result(self, _instance) -> str:
        """Return the outcome the view put in the serializer context."""
        return self.context["discount_result"]

    class Meta(BasketWithProductSerializer.Meta):
        fields = [*BasketWithProductSerializer.Meta.fields, "discount_result"]


class LineCourseSerializer(serializers.ModelSerializer):
    """
    The course of a purchased run, without its CMS page. `readable_id` matches
    what a program line carries, and is what a client needs to build the
    course's product page URL.
    """

    class Meta:
        model = Course
        fields = ["id", "title", "readable_id"]


class LineCourseRunSerializer(CourseRunProductPurchasableObjectSerializer):
    """A purchased course run, with its course but not the course's CMS page."""

    course = LineCourseSerializer(read_only=True)


class LineProgramSerializer(serializers.ModelSerializer):
    """A purchased program, without its CMS page."""

    type = PurchasableObjectTypeField(CONTENT_TYPE_MODEL_PROGRAM)

    class Meta:
        model = Program
        fields = ["id", "type", "title", "readable_id"]


class LinePurchasableObjectField(ProductPurchasableObjectField):
    """
    The courseware a line bought: a CourseRun, ProgramRun or Program.

    Unlike ProductPurchasableObjectField this leaves out the course or program
    CMS page. The page is catalog content (feature image, instructors,
    financial-assistance form, current price) that no reader of an order's
    lines uses, and serving it from a list of orders without a query per line
    would mean carrying the course API's page prefetches into the order views.
    """

    schema_component_name = "LineProductPurchasableObject"
    serializer_classes = {
        ProgramRun: ProgramRunProductPurchasableObjectSerializer,
        CourseRun: LineCourseRunSerializer,
        Program: LineProgramSerializer,
    }


class LineProductSerializer(BaseProductSerializer):
    """A line's product and the courseware it bought, without the CMS page."""

    # Deleting a run or program leaves the lines that bought it in place, so
    # the product of such a line has no `purchasable_object`.
    purchasable_object = LinePurchasableObjectField(read_only=True, allow_null=True)

    class Meta:
        fields = [
            *BaseProductSerializer.Meta.fields,
            "purchasable_object",
        ]
        model = models.Product


class LineSerializer(serializers.ModelSerializer):
    """Serializes order lines."""

    product = LineProductSerializer(read_only=True)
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
    refund_deadline = serializers.SerializerMethodField()
    refund_status = serializers.SerializerMethodField()
    refund_requested_on = serializers.SerializerMethodField()
    refund_reviewed_on = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_refund_eligible(self, instance):
        return instance.is_refund_eligible

    @extend_schema_field(serializers.DateTimeField())
    def get_refund_deadline(self, instance):
        return instance.refund_deadline

    @extend_schema_field(serializers.ChoiceField(choices=OrderRefundStatus.choices))
    def get_refund_status(self, instance):
        return instance.refund_status

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_refund_requested_on(self, instance):
        request = instance.latest_refund_request
        return request.created_on if request else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_refund_reviewed_on(self, instance):
        return instance.refund_reviewed_on

    @extend_schema_field(TransactionLineSerializer(many=True))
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
        for refund_txn in (
            models.Transaction.objects.filter(order=instance)
            .filter(transaction_type=TRANSACTION_TYPE_REFUND)
            .all()
        ):
            refunds.append(  # noqa: PERF401
                {"amount": refund_txn.amount, "date": refund_txn.created_on}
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

    @extend_schema_field(ExtendedLegalAddressSerializer)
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
            "refund_deadline",
            "refund_status",
            "refund_requested_on",
            "refund_reviewed_on",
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
    purchaser = PublicUserSerializer()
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
            if content_type.model == "courserun" and product.purchasable_object:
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


class ProductFlexiblePriceSerializer(BaseProductSerializer):
    product_flexible_price = serializers.SerializerMethodField()

    @extend_schema_field(V0DiscountSerializer(allow_null=True))
    def get_product_flexible_price(self, instance):
        if "request" not in self.context:
            return None

        discount_record = determine_courseware_flexible_price_discount(
            instance, self.context["request"].user
        )

        if not discount_record:
            return None

        return V0DiscountSerializer(discount_record, context=self.context).data

    class Meta:
        fields = BaseProductSerializer.Meta.fields + [  # noqa: RUF005
            "product_flexible_price",
        ]
        model = models.Product


class DiscountSourceSerializer(serializers.Serializer):
    """The prior purchase a discount credits."""

    type = serializers.ChoiceField(choices=DISCOUNT_SOURCE_TYPES)
    readable_id = serializers.CharField()
    title = serializers.CharField()


class UserPricingDiscountSerializer(serializers.Serializer):
    """The discount checkout would apply to a product for this user."""

    id = serializers.IntegerField()
    discount_code = serializers.CharField()
    discount_type = serializers.ChoiceField(choices=DISCOUNT_TYPES)
    # required=False matches V0Discount's derivation from the nullable model
    # column; openapi-generator types a required nullable enum as non-null.
    payment_type = serializers.ChoiceField(
        choices=PAYMENT_TYPES,
        allow_null=True,
        required=False,
        help_text=(
            "What kind of discount won: `financial-assistance` is the learner's "
            "approved aid tier; the other values say how a discount was funded. "
            "Null on discounts created without one."
        ),
    )
    amount_off = serializers.DecimalField(
        max_digits=7,
        decimal_places=2,
        help_text=(
            "Dollars taken off `price` for this user. For paid-amount-off "
            "discounts this is the prior purchase's paid price, capped at "
            "`price`, never the stored amount."
        ),
    )
    source = DiscountSourceSerializer(
        allow_null=True,
        help_text=(
            "Set only for paid-amount-off discounts (`discount_type` is the "
            "discriminator): the prior purchase being credited."
        ),
    )

    def get_attribute(self, instance):
        """
        Shape the winning discount out of the request's quote. The quote is the
        only place the resolved amount and the credited purchase exist; neither
        is stored on the Discount row.
        """
        quote = self.context["quote"]
        if quote.discount is None:
            return None
        return {
            "id": quote.discount.id,
            "discount_code": quote.discount.discount_code,
            "discount_type": quote.discount.discount_type,
            "payment_type": quote.discount.payment_type,
            "amount_off": instance.price - quote.price,
            "source": self._source(quote.source_line),
        }

    @staticmethod
    def _source(source_line):
        if source_line is None:
            return None
        courseware = credited_courseware(source_line)
        return {
            "type": CONTENT_TYPE_MODEL_PROGRAM
            if isinstance(courseware, Program)
            else CONTENT_TYPE_MODEL_COURSE,
            "readable_id": courseware.readable_id,
            "title": courseware.title,
        }


class _QuotedPriceField(serializers.DecimalField):
    """
    The quoted price, which belongs to the request rather than to the product,
    so it is read from serializer context. Declaring it as a real DecimalField
    rather than a method field is what keeps it a decimal string on the wire,
    like every other price the API publishes.
    """

    def get_attribute(self, instance):  # noqa: ARG002
        return self.context["quote"].price


# Subclassing the deprecated endpoint's serializer is what makes this payload a
# strict superset of that one rather than a copy of it: every field a caller
# reads from user_flexible_price is inherited here, so moving off it
# (https://github.com/mitodl/hq/issues/12799) cannot lose one. The docstring is
# the public schema description, so the rationale lives here instead.
class UserPricingProductSerializer(ProductFlexiblePriceSerializer):
    """A product priced for one user."""

    # The quote already determined the learner's aid while gathering its
    # candidates, so this reads it from context instead of repeating the
    # lookup the inherited method makes.
    @extend_schema_field(
        V0DiscountSerializer(
            allow_null=True,
            help_text=(
                "The learner's approved financial-assistance tier discount, or "
                "null: whether they are approved and at which tier, even when "
                "that tier is 0% or another discount wins. Read `user_price` "
                "for the price, not this field's `amount`."
            ),
        )
    )
    def get_product_flexible_price(self, instance):  # noqa: ARG002
        finaid = self.context["quote"].flexible_price_discount
        if finaid is None:
            return None
        return V0DiscountSerializer(finaid, context=self.context).data

    user_price = _QuotedPriceField(
        max_digits=7,
        decimal_places=2,
        help_text="What this user pays at checkout today.",
    )
    discount = UserPricingDiscountSerializer(
        allow_null=True,
        help_text=(
            "The discount checkout applies to this product for this user, or "
            "null at list price."
        ),
    )

    class Meta:
        fields = [
            *ProductFlexiblePriceSerializer.Meta.fields,
            "user_price",
            "discount",
        ]
        model = models.Product


class DiscountRedemptionSerializer(serializers.ModelSerializer):
    """Serializes a discount redemption."""

    redeemed_by = UserSerializer()
    redeemed_discount = V0DiscountSerializer()
    redeemed_order = OrderSerializer()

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
    discount = V0DiscountSerializer()

    class Meta:
        model = models.DiscountProduct
        fields = [
            "id",
            "discount",
            "product",
        ]


class UserDiscountSerializer(serializers.ModelSerializer):
    """Serializes UserDiscount (many-to-many FK for users and discounts)"""

    discount = V0DiscountSerializer()
    user = UserSerializer()

    class Meta:
        model = models.UserDiscount
        fields = [
            "id",
            "discount",
            "user",
        ]


class UserDiscountMetaSerializer(serializers.ModelSerializer):
    """Serializes UserDiscount but only allows depth = 1"""

    discount = V0DiscountSerializer()
    user = UserSerializer()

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


class _GatewayPayloadField(serializers.JSONField):
    """A payment gateway's checkout payload, as JSON."""

    def to_representation(self, value):
        # Stripe's payload is its Checkout Session. A redirect has no form data
        # (the client goes to the top-level url), so the session isn't sent,
        # and clients can't come to depend on Stripe's object shape.
        if isinstance(value, stripe.StripeObject):
            return {}
        return super().to_representation(value)


class CheckoutPayloadSerializer(serializers.Serializer):
    """Serializes the payload for the checkout data."""

    no_checkout = serializers.BooleanField(
        read_only=True,
        required=False,
        default=False,
        help_text="Set if the order was automatically completed and no checkout process is required.",
    )
    url = serializers.CharField(
        read_only=True,
        required=False,
        default="",
        help_text="The URL to POST the form to, or to redirect the user to.",
    )
    method = serializers.CharField(
        read_only=True,
        required=False,
        default="POST",
        help_text="The method to use for the data - POST for form data, GET for redirect.",
    )
    payload = _GatewayPayloadField(
        read_only=True,
        required=False,
        default={},
        help_text="The data for the form. Empty for a redirect.",
    )
    order_id = serializers.IntegerField(
        read_only=True,
        help_text=(
            "The ID of the order: already fulfilled if no_checkout is set, "
            "otherwise pending until the payment goes through."
        ),
    )

    class Meta:
        fields = [
            "no_checkout",
            "url",
            "method",
            "payload",
            "order_id",
        ]


class CheckoutErrorSerializer(serializers.Serializer):
    """Why a checkout was refused. Only error is always there."""

    error = serializers.ChoiceField(
        help_text="Why the checkout was refused.",
        choices=(
            USER_MSG_TYPE_ENROLL_BLOCKED,
            USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
            USER_MSG_TYPE_ENROLL_DUPLICATED,
            USER_MSG_TYPE_COURSE_NON_UPGRADABLE,
            USER_MSG_TYPE_DISCOUNT_INVALID,
            USER_MSG_TYPE_B2B_ERROR_MISSING_ENROLLMENT_CODE,
            USER_MSG_TYPE_B2B_INVALID_BASKET,
            USER_MSG_TYPE_BASKET_EMPTY,
            USER_MSG_TYPE_PROFILE_INCOMPLETE,
            USER_MSG_TYPE_PAYMENT_PENDING_PROCESSING,
            USER_MSG_TYPE_PAYMENT_ERROR,
            USER_MSG_TYPE_LOCATION_CHANGED,
        ),
    )
    location_changed = serializers.BooleanField(
        read_only=True,
        required=False,
        default=False,
        help_text="Set if the tax changed at checkout (e.g. the user was found somewhere else), so they need to review the cart.",
    )
    missing_fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="With a profile-incomplete error, the profile fields to fix.",
    )
    reason_code = serializers.CharField(
        required=False,
        help_text=(
            "The support code: CS_700 with an enroll-compliance-declined error, "
            "CS_701 with a profile-incomplete error."
        ),
    )

    class Meta:
        fields = [
            "no_checkout",
            "url",
            "method",
            "payload",
            "order_id",
            "error",
            "location_changed",
            "missing_fields",
            "reason_code",
        ]


class OrderStatusSerializer(serializers.ModelSerializer):
    """Very simple serializer for order information."""

    class Meta:
        """Meta opts for the class"""

        model = Order
        fields = [
            "id",
            "reference_number",
            "total_price_paid",
            "state",
        ]
        read_only_fields = [
            "id",
            "reference_number",
            "total_price_paid",
            "state",
        ]


class RefundRequestSerializer(serializers.ModelSerializer):
    """Serializer for creating learner-submitted refund requests."""

    class Meta:
        model = RefundRequest
        fields = ["order", "refund_reason", "refund_reason_text", "consent_given"]

    def validate_order(self, order):
        user = self.context["request"].user
        if order.purchaser != user:
            msg = "You can only request a refund for your own orders."
            raise serializers.ValidationError(msg)
        if order.state != OrderStatus.FULFILLED:
            msg = "Refund requests can only be submitted for fulfilled orders."
            raise serializers.ValidationError(msg)
        # Same property `refund_status` reports on, so what the receipt advertises
        # and what this endpoint accepts cannot drift apart.
        if order.is_b2b_order:
            msg = (
                "B2B contract orders are not eligible for self-service refund requests."
            )
            raise serializers.ValidationError(msg)
        if order.refund_requests.filter(status=RefundRequestStatus.PENDING).exists():
            msg = "A refund request for this order is already awaiting review."
            raise serializers.ValidationError(msg)
        return order

    def validate_consent_given(self, value):
        if not value:
            msg = "You must acknowledge the consequences of requesting a refund."
            raise serializers.ValidationError(msg)
        return value

    def validate(self, attrs):
        """
        Require free text when no preset reason identifies the request.

        Requests made after the refund window offer no preset reasons at all, and
        "Other" says nothing on its own, so both cases need the learner's own
        words for customer service to act on.
        """
        reason = attrs.get("refund_reason", "")
        if (
            reason in ("", RefundReasonChoices.OTHER)
            and not attrs.get("refund_reason_text", "").strip()
        ):
            msg = {
                "refund_reason_text": "Please tell us why you are requesting a refund."
            }
            raise serializers.ValidationError(msg)
        return attrs

    def create(self, validated_data):
        validated_data["user"] = self.context["request"].user
        return super().create(validated_data)
