from decimal import Decimal

import pytest
import reversion
from dateutil.parser import parse
from django.test import RequestFactory
from django.urls import reverse
from mitol.common.utils import now_in_utc
from reversion.models import Version

from courses.factories import CourseRunFactory, ProgramFactory, ProgramRunFactory
from courses.models import CourseRun, ProgramRun
from ecommerce import serializers as ecommerce_serializers
from ecommerce.constants import (
    CYBERSOURCE_CARD_TYPES,
    DISCOUNT_TYPE_DOLLARS_OFF,
    DISCOUNT_TYPE_FIXED_PRICE,
    DISCOUNT_TYPE_PAID_AMOUNT_OFF,
    DISCOUNT_TYPE_PERCENT_OFF,
    REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE,
)
from ecommerce.discounts import DiscountType
from ecommerce.factories import (
    BasketFactory,
    BasketItemFactory,
    OrderFactory,
    ProductFactory,
    ProgramProductFactory,
    TransactionFactory,
    UnlimitedUseDiscountFactory,
)
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    Line,
    Order,
    OrderStatus,
    PendingOrder,
)
from ecommerce.serializers import (
    BaseProductSerializer,
    BasketItemSerializer,
    BasketSerializer,
    BasketWithProductSerializer,
    CourseRunProductPurchasableObjectSerializer,
    DiscountSerializer,
    ProductFlexibilePriceSerializer,
    ProductSerializer,
    ProgramProductPurchasableObjectSerializer,
    ProgramRunProductPurchasableObjectSerializer,
    TransactionLineSerializer,
    TransactionOrderSerializer,
    TransactionPurchaserSerializer,
    TransactionPurchaseSerializer,
)
from ecommerce.views.legacy.views_test import create_basket
from flexiblepricing.constants import FlexiblePriceStatus
from flexiblepricing.factories import FlexiblePriceFactory
from main.test_utils import assert_drf_json_equal
from users.factories import UserFactory

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def products():
    with reversion.create_revision():
        return ProductFactory.create_batch(5)


def test_product_course_serializer(mock_context):
    """
    Tests serialization of a product that has an associated course.
    """
    program = ProgramFactory.create()
    run = CourseRunFactory.create()
    program.add_requirement(run.course)
    product = ProductFactory.create(purchasable_object=run)
    product_serialized = ProductSerializer(instance=product).data
    run_serialized = CourseRunProductPurchasableObjectSerializer(instance=run).data

    assert_drf_json_equal(
        product_serialized,
        {
            "description": product.description,
            "id": product.id,
            "is_active": product.is_active,
            "price": str(product.price),
            "purchasable_object": run_serialized,
        },
    )

    product_serialized = BaseProductSerializer(instance=product).data
    assert_drf_json_equal(
        product_serialized,
        {
            "description": product.description,
            "id": product.id,
            "is_active": product.is_active,
            "price": str(product.price),
        },
    )


def test_product_program_serializer(mock_context):
    """
    Tests serialization of a product that has an associated program.
    """
    run = ProgramRunFactory.create()
    product = ProductFactory.create(purchasable_object=run)
    product_serialized = ProductSerializer(instance=product).data
    run_serialized = ProgramRunProductPurchasableObjectSerializer(instance=run).data

    assert_drf_json_equal(
        product_serialized,
        {
            "description": product.description,
            "id": product.id,
            "is_active": product.is_active,
            "price": str(product.price),
            "purchasable_object": run_serialized,
        },
    )


def test_product_program_object_serializer(mock_context):
    """
    Tests serialization of a product that has an associated program (not program run).
    """
    program = ProgramFactory.create()
    product = ProductFactory.create(purchasable_object=program)
    product_serialized = ProductSerializer(instance=product).data
    program_serialized = ProgramProductPurchasableObjectSerializer(
        instance=program
    ).data

    assert_drf_json_equal(
        product_serialized,
        {
            "description": product.description,
            "id": product.id,
            "is_active": product.is_active,
            "price": str(product.price),
            "purchasable_object": program_serialized,
        },
    )


def test_product_flexible_price_serializer(mock_context):
    """
    Tests serialization of a product that has an associated flexible price for the user.
    """
    program = ProgramFactory.create()
    run = CourseRunFactory.create()
    program.add_requirement(run.course)
    product = ProductFactory.create(purchasable_object=run)
    flexible_price = FlexiblePriceFactory.create(
        courseware_object=run.course,
        user=mock_context["request"].user,
        status=FlexiblePriceStatus.APPROVED,
    )
    product_serialized = ProductFlexibilePriceSerializer(
        context={**mock_context}, instance=product
    ).data
    product_serialized["product_flexible_price"]["amount"] = float(
        product_serialized["product_flexible_price"]["amount"]
    )
    assert_drf_json_equal(
        product_serialized,
        {
            "description": product.description,
            "id": product.id,
            "is_active": product.is_active,
            "price": str(product.price),
            "product_flexible_price": {
                "amount": float(flexible_price.tier.discount.amount),
                "automatic": flexible_price.tier.discount.automatic,
                "discount_code": flexible_price.tier.discount.discount_code,
                "discount_type": flexible_price.tier.discount.discount_type,
                "payment_type": flexible_price.tier.discount.payment_type,
                "id": flexible_price.tier.discount.id,
                "max_redemptions": flexible_price.tier.discount.max_redemptions,
                "redemption_type": flexible_price.tier.discount.redemption_type,
                "activation_date": flexible_price.tier.discount.activation_date,
                "expiration_date": flexible_price.tier.discount.expiration_date,
                "is_redeemed": flexible_price.tier.discount.is_redeemed,
                "created_on": flexible_price.tier.discount.created_on,
            },
        },
    )


def test_basket_serializer(mock_context):
    """
    Tests serialization of a Basket with products for a user.
    """
    basket_item = BasketItemFactory.create(basket__located=False)
    basket = basket_item.basket
    basket_serialized = BasketSerializer(instance=basket).data
    basket_item_serialized = BasketItemSerializer(basket_item).data

    assert_drf_json_equal(
        basket_serialized,
        {
            "user": basket.user.id,
            "id": basket.id,
            "basket_items": [basket_item_serialized],
            "location_country_code": "",
            "location_source": "none",
        },
    )


def test_basket_item_serializer(mock_context):
    """
    Tests serialization of a BasketItem with products for a user.
    """
    basket_item = BasketItemFactory.create()
    basket_item_serialized = BasketItemSerializer(basket_item).data

    assert_drf_json_equal(
        basket_item_serialized,
        {
            "basket": basket_item.basket.id,
            "id": basket_item.id,
            "product": basket_item.product.id,
        },
    )


def test_basket_with_product_serializer():
    """
    Tests serialization of a basket with the attached products (and any
    discounts applied).

    Uses deterministic test values and consistent rounding to prevent
    flaky behavior caused by floating-point precision differences.
    """

    # Create product with deterministic price that avoids precision edge cases
    product = ProductFactory.create(price=Decimal("100.00"))

    # Create discount with deterministic percentage that results in clean calculation
    # 20% discount on $100.00 = $20.00 discount, final price $80.00
    discount = UnlimitedUseDiscountFactory.create(
        discount_type=DISCOUNT_TYPE_PERCENT_OFF, amount=20
    )

    basket_item = BasketItemFactory.create(product=product)
    user = UserFactory.create()

    basket_discount = BasketDiscount(
        redeemed_by=user,
        redeemed_discount=discount,
        redeemed_basket=basket_item.basket,
        redemption_date=now_in_utc(),
    )
    basket_discount.save()

    serialized_basket = BasketWithProductSerializer(basket_item.basket).data

    # Use the same rounding method that the serializer uses for consistent comparison
    logic = DiscountType.for_discount(discount)
    raw_discount_price = logic.get_discounted_price([discount], basket_item.product)
    # Apply quantize to match the serializer's rounding method
    expected_discount_price = raw_discount_price.quantize(Decimal("0.01"))

    assert serialized_basket["total_price"] == basket_item.product.price
    assert serialized_basket["discounted_price"] == expected_discount_price
    assert len(serialized_basket["discounts"]) == 1

    # Additional verification: ensure the discount calculation is correct
    # 20% discount on $100.00 should result in $80.00
    assert expected_discount_price == Decimal("80.00")


def test_basket_with_program_product_serializer():
    """
    Tests serialization of a basket with a program product.
    """
    program = ProgramFactory.create()
    product = ProductFactory.create(purchasable_object=program)
    basket_item = BasketItemFactory.create(product=product)

    serialized_basket = BasketWithProductSerializer(basket_item.basket).data

    assert serialized_basket["total_price"] == product.price
    assert len(serialized_basket["basket_items"]) == 1

    basket_item_data = serialized_basket["basket_items"][0]
    purchasable_object = basket_item_data["product"]["purchasable_object"]
    assert purchasable_object["id"] == program.id
    assert purchasable_object["title"] == program.title
    assert purchasable_object["readable_id"] == program.readable_id


@pytest.mark.parametrize(
    "discount_amount, discount_type",  # noqa: PT006
    [
        (0, DISCOUNT_TYPE_PERCENT_OFF),
        (50, DISCOUNT_TYPE_PERCENT_OFF),
        (0, DISCOUNT_TYPE_DOLLARS_OFF),
        (50, DISCOUNT_TYPE_DOLLARS_OFF),
        (0, DISCOUNT_TYPE_FIXED_PRICE),
        (50, DISCOUNT_TYPE_FIXED_PRICE),
    ],
)
def test_basket_product_serializer_with_zero_value_discount(
    discount_amount, discount_type
):
    """
    Tests serialization of a basket with the attached products and different discount values and types.
    """
    basket_item = BasketItemFactory.create()
    discount = UnlimitedUseDiscountFactory.create(
        amount=discount_amount, discount_type=discount_type
    )
    user = UserFactory.create()

    basket_discount = BasketDiscount(
        redeemed_by=user,
        redeemed_discount=discount,
        redeemed_basket=basket_item.basket,
        redemption_date=now_in_utc(),
    )
    basket_discount.save()

    serialized_basket = BasketWithProductSerializer(basket_item.basket).data

    logic = DiscountType.for_discount(discount)
    discount_price = logic.get_discounted_price([discount], basket_item.product)

    assert serialized_basket["total_price"] == basket_item.product.price

    if discount_amount == 0 and discount_type in [
        DISCOUNT_TYPE_DOLLARS_OFF,
        DISCOUNT_TYPE_PERCENT_OFF,
    ]:
        assert serialized_basket["discounted_price"] == basket_item.product.price
        assert len(serialized_basket["discounts"]) == 0
    else:
        assert serialized_basket["discounted_price"] == discount_price
        assert len(serialized_basket["discounts"]) == 1


def create_order_receipt(mocker, user, products, user_client):
    """
    Sets up an order for use with the receipt serializer tests.
    """
    from ecommerce.api import (  # noqa: PLC0415
        assess_basket_tax,
        generate_checkout_payload,
    )

    mocker.patch(
        "mitol.payment_gateway.api.PaymentGateway.validate_processor_response",
        return_value=True,
    )
    create_basket(user, products)
    # The cart has been taxed by the time the user checks out.
    rf = RequestFactory()
    request = rf.get("/")
    request.user = user
    assess_basket_tax(request, Basket.objects.get(user=user))
    request.session = {}
    checkout_payload = generate_checkout_payload(request)

    payload = checkout_payload["payload"]
    payload = {
        **{f"req_{key}": value for key, value in payload.items()},
        "decision": "ACCEPT",
        "message": "payment processor message",
        "transaction_id": "12345",
    }

    order = Order.objects.get(state=OrderStatus.PENDING, purchaser=user)

    user_client.post(reverse("checkout-result-callback"), payload)

    order.refresh_from_db()
    return order


def get_test_order_data(order, receipt_data):
    return {
        "coupon": None,
        "lines": [],
        "order": {
            "id": order.id,
            "created_on": order.created_on,
            "reference_number": order.reference_number,
        },
        "purchaser": {
            "name": order.purchaser.name,
            "email": order.purchaser.email,
            "country": order.purchaser.legal_address.country,
            "state_or_territory": "",
            "city": "",
            "postal_code": "",
            "company": "",
            "street_address_1": None,
            "street_address_2": None,
            "street_address_3": None,
            "street_address_4": None,
            "street_address_5": None,
            "street_address": [],
        },
        "receipt": {
            "card_number": (
                receipt_data["req_card_number"]  # noqa: SIM401
                if "req_card_number" in receipt_data
                else None
            ),
            "card_type": (
                CYBERSOURCE_CARD_TYPES[receipt_data["req_card_type"]]
                if "req_card_type" in receipt_data
                else None
            ),
            "payment_method": (
                receipt_data["req_payment_method"]  # noqa: SIM401
                if "req_payment_method" in receipt_data
                else None
            ),
            "bill_to_email": (
                receipt_data["req_bill_to_email"]  # noqa: SIM401
                if "req_bill_to_email" in receipt_data
                else None
            ),
            "name": (
                f"{receipt_data['req_bill_to_forename']} {receipt_data['req_bill_to_surname']}"
                if "req_bill_to_forename" in receipt_data
                or "req_bill_to_surname" in receipt_data
                else None
            ),
        },
    }


def get_receipt_serializer_test_data(mocker, user, products, user_client):
    order = create_order_receipt(mocker, user, products, user_client)
    receipt_data = order.transactions.order_by("-created_on").first().data
    test_data = get_test_order_data(order, receipt_data)

    return (order, test_data)


@pytest.mark.skip_nplusone_check
def test_order_receipt_purchase_serializer(
    settings, mocker, user, products, user_client
):
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    (order, test_data) = get_receipt_serializer_test_data(
        mocker, user, products, user_client
    )

    serialized_data = TransactionPurchaseSerializer(instance=order).data

    assert serialized_data == test_data["receipt"]


@pytest.mark.skip_nplusone_check
def test_order_receipt_purchaser_serializer(
    settings, mocker, user, products, user_client
):
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    (order, test_data) = get_receipt_serializer_test_data(
        mocker, user, products, user_client
    )

    serialized_data = TransactionPurchaserSerializer(instance=order).data

    assert serialized_data == test_data["purchaser"]


@pytest.mark.skip_nplusone_check
def test_order_receipt_order_serializer(settings, mocker, user, products, user_client):
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    (order, test_data) = get_receipt_serializer_test_data(
        mocker, user, products, user_client
    )

    serialized_data = TransactionOrderSerializer(instance=order).data
    serialized_data["created_on"] = parse(serialized_data["created_on"])

    assert serialized_data == test_data["order"]


@pytest.mark.skip_nplusone_check
def test_order_receipt_lines_serializer(settings, mocker, user, products, user_client):
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105
    (order, test_data) = get_receipt_serializer_test_data(
        mocker, user, products, user_client
    )

    for instance in order.lines.all():
        total_paid = instance.get_discounted_unit_price() * instance.quantity
        discount = instance.product.price * instance.quantity - total_paid

        content_object = instance.product.purchasable_object
        (content_title, readable_id) = (None, None)

        if isinstance(content_object, ProgramRun):
            content_title = content_object.program.title
            readable_id = content_object.program.readable_id
        elif isinstance(content_object, CourseRun):
            readable_id = content_object.course.readable_id
            content_title = f"{content_object.course_number} {content_object.title}"
        line = dict(  # noqa: C408
            quantity=instance.quantity,
            total_paid=str(total_paid),
            tax_paid=str(instance.tax_amount),
            discount=str(discount),
            CEUs=None,
            content_title=content_title,
            content_type=instance.product.content_type.model,
            readable_id=readable_id,
            price=str(instance.product.price),
            start_date=content_object.start_date,
            end_date=content_object.end_date,
        )
        test_data["lines"].append(line)

    serialized_data = TransactionLineSerializer(instance=order.lines, many=True).data

    assert serialized_data == test_data["lines"]


@pytest.mark.skip_nplusone_check
def test_program_order_receipt_lines_serializer(settings, mocker, user, user_client):
    settings.OPENEDX_SERVICE_WORKER_API_TOKEN = "mock_api_token"  # noqa: S105

    with reversion.create_revision():
        products = ProgramProductFactory.create_batch(5)
    (order, test_data) = get_receipt_serializer_test_data(
        mocker, user, products, user_client
    )

    for instance in order.lines.all():
        total_paid = instance.get_discounted_unit_price() * instance.quantity
        discount = instance.product.price * instance.quantity - total_paid

        content_object = instance.product.purchasable_object

        content_title = content_object.title
        readable_id = content_object.readable_id

        line = dict(  # noqa: C408
            quantity=instance.quantity,
            total_paid=str(total_paid),
            tax_paid=str(instance.tax_amount),
            discount=str(discount),
            CEUs=None,
            content_title=content_title,
            content_type=instance.product.content_type.model,
            readable_id=readable_id,
            price=str(instance.product.price),
            start_date=content_object.start_date,
            end_date=content_object.end_date,
        )
        test_data["lines"].append(line)

    serialized_data = TransactionLineSerializer(instance=order.lines, many=True).data
    assert serialized_data == test_data["lines"]


def _fulfilled_line(price, *, discounted_unit_price=None):
    """
    A fulfilled order carrying one line, priced independently of any discount row.

    discounted_unit_price defaults to the undiscounted price.
    """
    with reversion.create_revision():
        product = ProductFactory.create(price=price)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)
    line = Line.objects.create(
        order=order,
        purchased_object_id=product.object_id,
        purchased_content_type_id=product.content_type_id,
        product_version=Version.objects.get_for_object(product).first(),
        quantity=1,
        discounted_unit_price=(
            price if discounted_unit_price is None else discounted_unit_price
        ),
    )
    return Line.objects.get(pk=line.pk)


@pytest.mark.django_db
def test_legacy_receipt_line_reports_the_recorded_price():
    """
    The emailed receipt reads the recorded price, not a recompute from whatever
    discounts are on the order now.
    """
    line = _fulfilled_line(Decimal("300.00"), discounted_unit_price=Decimal("200.00"))

    data = TransactionLineSerializer(instance=line).data

    assert data["price"] == "300.00"
    assert data["discount"] == "100.00"
    assert data["total_paid"] == "200.00"


def test_discount_serializer_runs_the_program_child_purchase_shape_rules():
    """
    The rules themselves are covered against V0DiscountSerializer; this pins
    that DiscountShapeMixin is wired into this surface too.
    """
    serializer = DiscountSerializer(
        data={
            "amount": "10",
            "automatic": True,
            "discount_type": DISCOUNT_TYPE_PAID_AMOUNT_OFF,
            "redemption_type": REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE,
            "discount_code": "linked-serializer-test",
        }
    )

    assert not serializer.is_valid()
    assert "store 0" in str(serializer.errors)


@pytest.mark.skip_nplusone_check
def test_order_serializers_include_tax(user, taxed_locale):
    """The order, line, and receipt serializers return the tax charged."""

    from ecommerce.api import assess_basket_tax  # noqa: PLC0415
    from ecommerce.serializers import v0 as v0_serializers  # noqa: PLC0415
    from location.constants import GEOLOCATION_TYPE_GEOIP  # noqa: PLC0415
    from location.dataclasses import UserCalculatedLocation  # noqa: PLC0415

    with reversion.create_revision():
        product = ProductFactory.create(price=Decimal("100.00"))
    basket = BasketFactory.create(user=user)
    BasketItem.objects.create(basket=basket, product=product)
    basket.set_location(
        [UserCalculatedLocation("IN", GEOLOCATION_TYPE_GEOIP, "1.2.3.4")]
    )
    basket.save()
    request = RequestFactory().get("/")
    request.user = user
    assess_basket_tax(request, basket)
    order = PendingOrder.create_from_basket(basket)
    # The receipt reads the payment transaction.
    TransactionFactory.create(order=order, amount=order.total_price_paid)

    expected_taxes = [
        {"tax_rate_name": "VAT", "rate": "18.0000", "tax_amount": "18.00"}
    ]
    order_data = v0_serializers.OrderSerializer(order).data
    # Totals are decimal strings, as the schema says, not JSON numbers.
    assert order_data["subtotal"] == "100.00"
    assert order_data["tax_amount"] == "18.00"
    assert Decimal(order_data["total_price_paid"]) == Decimal("118.00")
    assert [dict(tax) for tax in order_data["taxes"]] == expected_taxes
    # The order serializer's lines are receipt lines.
    assert order_data["lines"][0]["tax_paid"] == "18.00"

    # Order history uses LineSerializer.
    line = v0_serializers.LineSerializer(order.lines.get()).data
    assert Decimal(line["taxes"][0]["tax_amount"]) == Decimal("18.00")
    assert line["taxes"][0]["tax_rate_name"] == "VAT"

    # The emailed receipt uses the unversioned OrderReceiptSerializer.
    for module in (v0_serializers, ecommerce_serializers):
        receipt = module.OrderReceiptSerializer(order).data
        assert receipt["subtotal"] == "100.00"
        assert receipt["tax_amount"] == "18.00"
        assert [dict(tax) for tax in receipt["taxes"]] == expected_taxes
        assert receipt["lines"][0]["tax_paid"] == "18.00"
