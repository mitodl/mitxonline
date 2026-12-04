from decimal import Decimal
from types import SimpleNamespace

import faker
import reversion
from django.test import RequestFactory
from factory import LazyAttribute, SubFactory, fuzzy, post_generation
from factory.django import DjangoModelFactory
from reversion.models import Version

from courses.factories import CourseRunFactory, ProgramFactory
from courses.models import CourseRun
from ecommerce import models
from ecommerce.constants import (
    DISCOUNT_TYPE_PAID_AMOUNT_OFF,
    DISCOUNT_TYPE_PERCENT_OFF,
    REDEMPTION_TYPE_INTERNAL,
    REDEMPTION_TYPE_ONE_TIME,
    REDEMPTION_TYPE_ONE_TIME_PER_USER,
    REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE,
    REDEMPTION_TYPE_UNLIMITED,
    STANDARD_DISCOUNT_TYPES,
    STANDARD_REDEMPTION_TYPES,
    ZERO_PAYMENT_DATA,
)
from main.utils import now_datetime_with_tz
from users.factories import UserFactory

FAKE = faker.Factory.create()


class TaxRateFactory(DjangoModelFactory):
    country_code = fuzzy.FuzzyChoice(["IN", "GB", "DE", "FR", "AU", "JP"])
    tax_rate = fuzzy.FuzzyDecimal(1, 25, precision=4)
    tax_rate_name = fuzzy.FuzzyChoice(["VAT", "GST"])

    class Meta:
        model = models.TaxRate


class ProductFactory(DjangoModelFactory):
    purchasable_object = SubFactory(CourseRunFactory)
    price = fuzzy.FuzzyDecimal(2, 2000, precision=2)
    description = FAKE.sentence(nb_words=4)
    is_active = True

    class Meta:
        model = models.Product


class ProgramProductFactory(DjangoModelFactory):
    purchasable_object = SubFactory(ProgramFactory)
    price = fuzzy.FuzzyDecimal(2, 2000, precision=2)
    description = FAKE.sentence(nb_words=4)
    is_active = True

    class Meta:
        model = models.Product


class DiscountFactory(DjangoModelFactory):
    amount = fuzzy.FuzzyInteger(1, 49)
    discount_type = fuzzy.FuzzyChoice(STANDARD_DISCOUNT_TYPES)
    discount_code = fuzzy.FuzzyText(length=20)
    redemption_type = fuzzy.FuzzyChoice(STANDARD_REDEMPTION_TYPES)
    payment_type = None

    class Meta:
        model = models.Discount


# One factory per redemption type, so tests can name the ruleset they exercise.


class OneTimeDiscountFactory(DiscountFactory):
    redemption_type = REDEMPTION_TYPE_ONE_TIME


class OneTimePerUserDiscountFactory(DiscountFactory):
    redemption_type = REDEMPTION_TYPE_ONE_TIME_PER_USER


class UnlimitedUseDiscountFactory(DiscountFactory):
    redemption_type = REDEMPTION_TYPE_UNLIMITED


class SetLimitDiscountFactory(DiscountFactory):
    redemption_type = REDEMPTION_TYPE_UNLIMITED
    max_redemptions = fuzzy.FuzzyInteger(1, 4)


class PaidAmountOffDiscountFactory(DiscountFactory):
    amount = 0
    discount_type = DISCOUNT_TYPE_PAID_AMOUNT_OFF
    redemption_type = REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE
    automatic = True


class InternalDiscountFactory(DiscountFactory):
    amount = 100
    discount_type = DISCOUNT_TYPE_PERCENT_OFF
    redemption_type = REDEMPTION_TYPE_INTERNAL


def locate_test_basket(basket):
    """
    Give a test basket the location checkout will find for its user.

    The app locates a basket when an item goes into it, and checkout sends a
    basket whose location has changed back to the cart. A test that builds a
    basket directly skips the first, so it needs this to get past the second.
    Test requests don't geolocate, so this is usually the profile country.
    """

    # location.api imports users.models, which pulls in ecommerce models.
    from location.api import determine_user_location  # noqa: PLC0415

    request = RequestFactory().get("/")
    request.user = basket.user
    basket.set_location(determine_user_location(request))
    basket.save(update_fields=[*basket.LOCATION_FIELDS])


class BasketFactory(DjangoModelFactory):
    """Factory for Basket"""

    user = SubFactory(UserFactory)

    class Meta:
        model = models.Basket
        skip_postgeneration_save = True

    @post_generation
    def located(self, create, extracted, **kwargs):  # noqa: ARG002
        """Locate the basket as the app would; pass located=False to skip."""

        if create and extracted is not False and self.user_id:
            locate_test_basket(self)


class BasketItemFactory(DjangoModelFactory):
    """Factory for BasketItem"""

    product = SubFactory(ProductFactory)

    basket = SubFactory(BasketFactory)

    class Meta:
        model = models.BasketItem


class OrderFactory(DjangoModelFactory):
    total_price_paid = fuzzy.FuzzyDecimal(10.00, 10.00)
    purchaser = SubFactory(UserFactory)
    state = models.OrderStatus.PENDING

    class Meta:
        model = models.Order


class TransactionFactory(DjangoModelFactory):
    order = SubFactory(OrderFactory)
    amount = fuzzy.FuzzyDecimal(10.00, 10.00)
    data = ZERO_PAYMENT_DATA

    class Meta:
        model = models.Transaction


class LineFactory(DjangoModelFactory):
    quantity = 1
    order = SubFactory(OrderFactory)
    # The app writes a Line with `purchased_object` copied off the product it
    # snapshots; Line.product shares the line's object with the product it
    # rebuilds only when the two agree. Read it off the snapshot, not
    # `product_version.object`: that is the live Product row, which a test may
    # have repointed or deleted after recording the version.
    purchased_object = LazyAttribute(
        lambda line: (
            models._product_from_version(  # noqa: SLF001
                line.product_version
            ).purchasable_object
        )
    )
    # discounted_unit_price is non-null, so price the line the way the app does:
    # under whatever discounts the order carries when the line is built.
    discounted_unit_price = LazyAttribute(
        lambda line: models.Line.compute_discounted_unit_price_for(
            line.order, line.product_version
        )
    )

    class Meta:
        model = models.Line


class DiscountRedemptionFactory(DjangoModelFactory):
    redeemed_by = SubFactory(UserFactory)
    redeemed_discount = SubFactory(DiscountFactory)
    redeemed_order = SubFactory(OrderFactory)
    redemption_date = now_datetime_with_tz()

    class Meta:
        model = models.DiscountRedemption


def make_purchase(
    user,
    purchasable,
    price,
    *,
    paid=None,
    state=models.OrderStatus.FULFILLED,
):
    """
    An order for ``purchasable`` with one line listed at ``price`` and charged
    ``paid`` (defaults to ``price``). Returns the Line.

    The Product is created inside a revision because Line.product_version is
    non-null and reversion only records a Version for objects saved under one.
    """
    with reversion.create_revision():
        product = ProductFactory.create(purchasable_object=purchasable, price=price)
    charged = price if paid is None else paid
    order = OrderFactory.create(purchaser=user, state=state, total_price_paid=charged)
    return models.Line.objects.create(
        order=order,
        purchased_object_id=product.object_id,
        purchased_content_type_id=product.content_type_id,
        product_version=Version.objects.get_for_object(product).first(),
        quantity=1,
        discounted_unit_price=charged,
    )


def make_paid_amount_off_offer(user, purchased):
    """
    One learner holding exactly one qualifying source for a paid-amount-off
    discount: a $999 program product whose requirement tree contains
    ``purchased`` -- a course run or a sub-program -- and a $100 fulfilled
    purchase of it. Resolving the discount returns a 100.00 credit, so the
    program prices at 899.00.
    """
    program = ProgramFactory.create()
    program.add_requirement(
        purchased.course if isinstance(purchased, CourseRun) else purchased
    )
    source_line = make_purchase(user, purchased, Decimal("100.00"))
    with reversion.create_revision():
        program_product = ProgramProductFactory.create(
            purchasable_object=program, price=Decimal("999.00")
        )
    discount = PaidAmountOffDiscountFactory.create()
    models.DiscountProduct.objects.create(discount=discount, product=program_product)
    return SimpleNamespace(
        user=user,
        program_product=program_product,
        program_product_version=Version.objects.get_for_object(program_product).first(),
        source_line=source_line,
        discount=discount,
    )
