from __future__ import annotations

import re
import uuid
from collections.abc import Iterable  # noqa: TC003
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, List, Tuple  # noqa: UP035
from zoneinfo import ZoneInfo

import reversion
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Count, Exists, OuterRef, Q, TextChoices
from django.utils.functional import cached_property
from django_countries.fields import CountryField
from mitol.common.models import TimestampedModel
from mitol.common.utils.datetime import now_in_utc
from mitol.olposthog.features import is_enabled
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    MITOL_PAYMENT_GATEWAY_STRIPE,
)
from reversion.models import Version
from viewflow import this
from viewflow.fsm import State

from courses.models import CourseRun, PaidCourseRun, Program
from courses.utils import is_contract_order, is_uai_order, is_xpro_order
from ecommerce.constants import (
    DISCOUNT_TYPE_DOLLARS_OFF,
    DISCOUNT_TYPE_FIXED_PRICE,
    DISCOUNT_TYPE_PAID_AMOUNT_OFF,
    DISCOUNT_TYPE_PERCENT_OFF,
    DISCOUNT_TYPES,
    PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
    PAYMENT_TYPES,
    REDEMPTION_TYPE_INTERNAL,
    REDEMPTION_TYPE_ONE_TIME,
    REDEMPTION_TYPE_ONE_TIME_PER_USER,
    REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE,
    REDEMPTION_TYPES,
    REFERENCE_NUMBER_PREFIX,
    REFUND_WINDOW_DAYS,
    STRIPE_OBJECT_CHECKOUT_SESSION,
    STRIPE_PAYMENT_STATUS_PAID,
    STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION,
    TRANSACTION_TYPE_PAYMENT,
    TRANSACTION_TYPE_REFUND,
    TRANSACTION_TYPES,
)
from ecommerce.tasks import send_ecommerce_order_receipt, send_order_refund_email
from location.models import SoftDeleteTimestampedModel, UserLocationModel
from main import features
from main.models import ValidateOnSaveMixin
from main.plugin_manager import get_plugin_manager
from users.models import User

if TYPE_CHECKING:
    from b2b.models import ContractPage
    from ecommerce.discount_sources import SourceResolution
    from ecommerce.tax import CalculatedTax

User = get_user_model()  # noqa: F811


def valid_purchasable_objects_list():
    """Return a Q object of purchasable objects."""
    return models.Q(app_label="courses", model="courserun") | models.Q(
        app_label="courses", model="program"
    )


class ProductsQuerySet(models.QuerySet):
    """Queryset to block delete and instead mark the items in_active"""

    def delete(self):
        self.update(is_active=False)


class ActiveUndeleteManager(models.Manager):
    """Query manager for active objects"""

    # This can be used generally, for the models that have `is_active` field
    def get_queryset(self):
        """Getting the active queryset for manager"""
        return ProductsQuerySet(self.model, using=self._db).filter(is_active=True)


@reversion.register(exclude=("created_on", "updated_on"))
class Product(TimestampedModel):
    """
    Representation of a purchasable product. There is a GenericForeignKey to a
    Course Run or Program.
    """

    valid_purchasable_objects = valid_purchasable_objects_list()
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        limit_choices_to=valid_purchasable_objects,
    )
    object_id = models.PositiveIntegerField()
    purchasable_object = GenericForeignKey("content_type", "object_id")

    price = models.DecimalField(max_digits=7, decimal_places=2, help_text="")
    description = models.TextField()
    is_active = models.BooleanField(
        default=True,
        null=False,
        help_text="Controls visibility of the product in the app.",
    )

    objects = ActiveUndeleteManager()
    all_objects = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["object_id", "content_type"],
                name="unique_purchasable_object",
            )
        ]

    def delete(self):
        self.is_active = False
        self.save(update_fields=("is_active",))

    def __str__(self):
        return f"#{self.id} {self.description} {self.price}"

    def calculate_tax_for_locale(
        self, country_code: str | None, *, price: Decimal | None = None
    ) -> CalculatedTax:
        """
        Calculate the tax owed on this product for the given locale.

        Args:
        - country_code (str|None): the ISO 3166-1 alpha-2 country code
        - price (Decimal|None): the amount to tax; defaults to the product's
          price. Pass the discounted price to tax that instead.

        Returns:
        - CalculatedTax: the rate applied (if any), the tax, and the total

        Raises:
        - TaxRateVersionError: if the rate has no saved version matching it
        """
        from ecommerce.tax import calculate_tax_for_locale  # noqa: PLC0415

        return calculate_tax_for_locale(
            self.price if price is None else price, country_code
        )


# ignore_duplicates: saving a rate with no changes writes no version, so
# checkout only sees a new rate version when the rate really changed.
@reversion.register(exclude=("created_on", "updated_on"), ignore_duplicates=True)
class TaxRate(SoftDeleteTimestampedModel, ValidateOnSaveMixin):
    """
    The tax we charge for a locale.

    The locale is a country for now. The subdivision fields are there so a rate
    can be narrowed to a region later; nothing reads them yet.

    The rate is versioned with django-reversion so an order can point at the
    rate that was in force when it was placed, even after the rate changes.
    """

    country_code = CountryField()
    subdivision_1_code = models.CharField(
        help_text="ISO-3166-2 code for the first-level subdivision of the country, without the alpha-2 prefix. Not used yet.",
        max_length=3,
        blank=True,
        default="",
    )
    subdivision_2_code = models.CharField(
        help_text="ISO-3166-2 code for the second-level subdivision of the country, without the alpha-2 prefix. Not used yet.",
        max_length=3,
        blank=True,
        default="",
    )
    tax_rate = models.DecimalField(
        help_text="The tax rate, as a percentage (e.g. 18 for 18%).",
        max_digits=7,
        decimal_places=4,
    )
    tax_rate_name = models.CharField(
        help_text="The name of the tax, shown to learners (e.g. VAT, GST).",
        max_length=100,
        default="VAT",
    )

    class Meta:
        """Only allow one active rate per locale."""

        constraints = [
            models.UniqueConstraint(
                fields=(
                    "country_code",
                    "subdivision_1_code",
                    "subdivision_2_code",
                ),
                condition=models.Q(is_active=True),
                name="tax_rate_unique_active_locale",
            ),
        ]

    def __str__(self):
        return f"{self.tax_rate}% {self.tax_rate_name} for {self.country_code}"

    def save(self, *args, **kwargs):
        """
        Save the rate, always recording a version of it.

        Tax records will point at the version of the rate they used, so every
        change has to produce one - not just the ones made in the admin.

        Bulk queryset .update() and .delete() skip save(), so they record no
        version; change rates one at a time instead.
        """

        if reversion.is_active():
            self._save_and_version(*args, **kwargs)
            return

        with reversion.create_revision():
            self._save_and_version(*args, **kwargs)

    def _save_and_version(self, *args, **kwargs):
        """
        Save the rate and record the row as saved in the current revision.

        A partial save (update_fields, as delete() does) leaves the other fields
        of this instance as they were loaded, and reversion would version those.
        Refresh the instance from the row, so both it and the version match the
        database.
        """

        self.clean()
        super().save(*args, **kwargs)

        if kwargs.get("update_fields") is not None:
            self.refresh_from_db()
            reversion.add_to_revision(self)

    @property
    def current_version(self) -> Version | None:
        """
        Return the newest version of this rate.

        This matches the row as last saved, which is not necessarily this
        instance if the rate changed after it was loaded.
        """

        return Version.objects.get_for_object(self).first()

    @property
    def locale(self) -> str:
        """Return a formatted locality string for the rate."""

        return (
            (f"{self.subdivision_2_code}, " if self.subdivision_2_code else "")
            + (f"{self.subdivision_1_code}, " if self.subdivision_1_code else "")
            + str(self.country_code)
        )

    def clean(self):
        """Ensure the tax rate isn't negative, and keep deleted_on in sync."""

        # tax_rate is None if it failed field validation; that error is reported.
        if self.tax_rate is not None and self.tax_rate < Decimal(0):
            msg = f"Tax rate {self.tax_rate} must not be negative for {self.locale}"
            raise ValidationError(msg)

        super().clean()


class TaxedItemMixin:
    """
    The tax total for a basket item or order line, from its tax records
    (its "taxes" relation). Prefetch "taxes" when reading many of these.
    """

    @property
    def tax_amount(self) -> Decimal:
        """Return the total tax charged on this item or line."""

        return sum((tax.tax_amount for tax in self.taxes.all()), Decimal("0.00"))


class Basket(TimestampedModel, UserLocationModel):
    """Represents a User's basket, and where we placed the user when they filled it."""

    anonymous_id = models.UUIDField(null=True, blank=True, unique=True, db_index=True)
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="basket", null=True, blank=True
    )
    # What the user was last shown about their tax (see assess_basket_tax).
    # Kept here, not just on the items' tax records, so it outlasts the items.
    # Only tax_rate_version feeds the checkout comparison. tax_assessed_on and
    # tax_location_flag_version are kept as an audit trail of what was assessed.
    tax_assessed_on = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When we last assessed whether, and at what rate, to tax the user.",
    )
    tax_rate_version = models.ForeignKey(
        "reversion.Version",
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        help_text="The version of the TaxRate last assessed; empty if not taxed.",
    )
    tax_location_flag_version = models.ForeignKey(
        "reversion.Version",
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        help_text="The version of the LocationFlag whose rule decided the assessment.",
    )

    TAX_DECISION_FIELDS = (
        "tax_assessed_on",
        "tax_rate_version_id",
        "tax_location_flag_version_id",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, anonymous_id__isnull=True)
                    | models.Q(user__isnull=True, anonymous_id__isnull=False)
                ),
                name="basket_user_xor_anonymous_id",
            )
        ]

    @property
    def is_anonymous(self):
        """Return True if this basket belongs to an anonymous (unauthenticated) user."""
        return self.user_id is None

    def has_user_blocked_products(self, user):
        """
        Return true if any of the courses in the basket block user's country.

        The export compliance check runs first, and its failures are raised
        rather than reported as a country block, so callers can tell them apart.

        Raises:
            ExportComplianceError: if the user failed the export compliance check
            ExportComplianceDataError: if the user's profile can't be checked
        """
        basket_items = self.basket_items.prefetch_related("product")

        if basket_items.count() == 0:
            return False

        if is_enabled(
            features.EXPORT_COMPLIANCE_CHECK_ENABLED,
            default=False,
            opt_unique_id=user.global_id,
        ):
            from courses.api import (  # noqa: PLC0415
                _verify_exports_compliance_for_enrollment,
            )

            _verify_exports_compliance_for_enrollment(
                user, basket_items[0].product.purchasable_object
            )

        return any(
            [  # noqa: C419
                item.product.purchasable_object.course.is_country_blocked(user)
                for item in basket_items
                if isinstance(item.product.purchasable_object, CourseRun)
            ]
        )

    def has_user_purchased_same_courserun(self, user):
        """
        Return true if any of the courses in the basket has already purchased
        """
        basket_items = self.basket_items.prefetch_related("product")
        for item in basket_items:
            purchased_object = item.product.purchasable_object
            if isinstance(purchased_object, CourseRun):  # noqa: SIM102
                # PaidCourseRun should only contain fulfilled orders
                if PaidCourseRun.fulfilled_paid_course_run_exists(
                    user, purchased_object
                ):
                    return True

        return False

    def has_user_purchased_non_upgradable_courserun(self):
        """
        Return true if any of the courses in the basket can not be Upgraded/Purchased because of past upgrade_deadline
        """
        basket_items = self.basket_items.prefetch_related("product")
        for item in basket_items:
            purchased_object = item.product.purchasable_object
            # If the upgrade_deadline has passed for a course it should not be purchased if it was in basket
            return (
                isinstance(purchased_object, CourseRun)
                and not purchased_object.is_upgradable
            )

        return False

    def compare_to_order(self, order):  # noqa: C901
        """
        Compares this basket with the specified order. An order is considered
        equal to the basket if it meets these criteria:
        - Users match
        - Products match on each line
        - Discounts match
        """
        if self.user != order.purchaser:
            return False

        all_items_found = self.basket_items.count() == order.lines.count()
        all_discounts_found = self.discounts.count() == order.discounts.count()

        if all_items_found:
            for basket_item in self.basket_items.all():
                for order_item in order.lines.all():
                    if order_item.product != basket_item.product:
                        all_items_found = False

        if all_discounts_found:
            for basket_discount in self.discounts.all():
                for order_discount in order.discounts.all():
                    if (
                        basket_discount.redeemed_discount
                        != order_discount.redeemed_discount
                    ):
                        all_discounts_found = False

        if all_items_found is False or all_discounts_found is False:  # noqa: SIM103
            return False

        return True

    def get_tax_records(self) -> list[BasketItemTax]:
        """
        Return the tax records on all of the basket's items.

        Loads them once per basket instance (two queries: items, then taxes).
        """

        models.prefetch_related_objects([self], "basket_items__taxes")
        return [tax for item in self.basket_items.all() for tax in item.taxes.all()]

    def get_products(self):
        """
        Returns the products that have been added to the basket so far.
        """

        return [item.product for item in self.basket_items.select_related("product")]

    def get_products_contracts(self):
        """
        get_products, but adds in the contracts too.
        """

        return [
            (item.product, item.b2b_contract)
            for item in self.basket_items.select_related("product")
        ]


class BasketItem(TaxedItemMixin, TimestampedModel):
    """Represents one or more products in a user's basket."""

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="basket_item"
    )
    basket = models.ForeignKey(
        Basket, on_delete=models.CASCADE, related_name="basket_items"
    )
    quantity = models.PositiveIntegerField(default=1)
    b2b_contract = models.ForeignKey(
        "b2b.ContractPage", on_delete=models.DO_NOTHING, related_name="+", null=True
    )

    class Meta:
        constraints = [
            # add_product_to_basket finds an existing item by these; a second
            # row for the same product would make that lookup fail.
            models.UniqueConstraint(
                fields=["basket", "product"], name="unique_basket_product"
            ),
        ]

    @cached_property
    def discounted_price(self):
        """Return the price of the product with discounts"""
        from ecommerce.discount_sources import (  # noqa: PLC0415
            has_paid_amount_off,
            resolved_amounts_for_user,
        )
        from ecommerce.discounts import DiscountType  # noqa: PLC0415

        products = self.basket.get_products()
        discounts = [
            discount_redemption.redeemed_discount
            for discount_redemption in self.basket.discounts.prefetch_related(
                "redeemed_discount"
            ).all()
        ]

        return (
            DiscountType.get_discounted_price(
                discounts,
                self.product,
                # basket.user is a lazy FK: touch it only when a paid-amount-off
                # discount is on the basket, so an ordinary cart pays no
                # resolver cost at all.
                resolved_amounts=(
                    resolved_amounts_for_user(self.basket.user, discounts, products)
                    if has_paid_amount_off(discounts)
                    else {}
                ),
            ).quantize(Decimal("0.01"))
            * self.quantity
        )

    @cached_property
    def base_price(self):
        """Returns the total price of the basket item without discounts."""
        return self.product.price * self.quantity


PROGRAM_PRODUCTS_ONLY_ERROR = (
    "Program-child-purchase discounts can only be linked to program products."
)


def validate_discount_shape(
    *, discount_type, redemption_type, amount, automatic, discount=None
):
    """
    Enforce the row-local shape rules for a Discount on unsaved values.

    Raises django.core.exceptions.ValidationError. DRF's Serializer.run_validation
    turns that into a 400 when it comes from validate(), so serializers call this
    rather than restating the rules; the same error raised later, from save(), is
    not converted and 500s instead.

    Pass discount to also check the product links already stored against it —
    the clause a PATCH that converts an existing discount has to satisfy.
    """
    if discount_type == DISCOUNT_TYPE_PAID_AMOUNT_OFF:
        if redemption_type != REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE:
            raise ValidationError(
                "A paid-amount-off discount requires the program-child-purchase redemption type."  # noqa: EM101
            )
        if amount != 0:
            raise ValidationError(
                "A paid-amount-off discount's amount is resolved per learner; store 0."  # noqa: EM101
            )

    if redemption_type == REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE:
        if not automatic:
            raise ValidationError(
                "Program-child-purchase discounts must be automatic."  # noqa: EM101
            )
        # One query rather than a fetch of every link row; the per-row form of
        # the same rule is validate_program_child_purchase_product.
        if (
            discount is not None
            and discount.pk
            and discount.products.filter(product__isnull=False)
            .exclude(product__content_type__model="program")
            .exists()
        ):
            raise ValidationError(PROGRAM_PRODUCTS_ONLY_ERROR)

    if redemption_type == REDEMPTION_TYPE_INTERNAL and automatic:
        raise ValidationError(
            "An internal discount cannot be automatic; only application code that has checked eligibility may attach one."  # noqa: EM101
        )


def validate_discount_dates(
    *, activation_date, expiration_date, stored_expiration_date=None
):
    """
    Enforce the date rules for a Discount on unsaved values.

    Raises django.core.exceptions.ValidationError, which serializers turn into a
    400 (see validate_discount_shape).

    An expiration in the past is fine when it is the stored one, so an expired
    discount can still be edited.
    """
    if expiration_date is None:
        return

    if expiration_date != stored_expiration_date and expiration_date < now_in_utc():
        raise ValidationError("Expiration date must be in the future.")  # noqa: EM101

    if activation_date is not None and activation_date > expiration_date:
        raise ValidationError(
            "Expiration date must be after the activation date."  # noqa: EM101
        )


def validate_program_child_purchase_product(*, redemption_type, product):
    """Enforce the program-products clause for a single product link."""
    if (
        redemption_type == REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE
        and product is not None
        and product.content_type.model != "program"
    ):
        raise ValidationError(PROGRAM_PRODUCTS_ONLY_ERROR)


@dataclass(frozen=True)
class RedemptionEligibility:
    """
    A user may redeem a discount. ``source`` is the qualifying prior purchase a
    program-child-purchase discount resolved to, and None for any other type.
    """

    source: SourceResolution | None = None


class Discount(TimestampedModel):
    """Discount model"""

    amount = models.DecimalField(
        decimal_places=5,
        max_digits=20,
    )
    automatic = models.BooleanField(default=False)
    discount_type = models.CharField(choices=DISCOUNT_TYPES, max_length=30)
    redemption_type = models.CharField(
        choices=REDEMPTION_TYPES,
        max_length=30,
        help_text=(
            "'internal' discounts are attached by application code that has "
            "verified the learner's eligibility (e.g. verified program "
            "enrollment). Learners cannot redeem them and pricing does not "
            "re-check the product."
        ),
    )
    payment_type = models.CharField(null=True, choices=PAYMENT_TYPES, max_length=30)  # noqa: DJ001
    max_redemptions = models.PositiveIntegerField(null=True, default=0)
    discount_code = models.CharField(max_length=100)
    activation_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text="If set, this discount code will not be redeemable before this date.",
    )
    expiration_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text="If set, this discount code will not be redeemable after this date.",
    )
    is_bulk = models.BooleanField(default=False)
    is_program_discount = models.BooleanField(
        null=True,
        blank=True,
        default=False,
        help_text="Deprecated and unused; superseded by redemption_type 'internal'.",
    )
    # Only for B2B enrollment codes where the contract has a Google Sheet configured.
    # This is just to save time/energy when we want to update the sheet later.
    b2b_sheet_location = models.CharField(  # noqa: DJ001
        blank=True,
        null=True,
        default="",
        max_length=10,
        help_text="The location of this code in the B2B contract's code sheet.",
    )
    # A course run can belong to several contracts, so the run's product can't
    # say which contract an enrollment code is for.
    b2b_contract = models.ForeignKey(
        "b2b.ContractPage",
        on_delete=models.DO_NOTHING,
        related_name="discounts",
        null=True,
        blank=True,
        help_text="The B2B contract this enrollment code belongs to, if it is one.",
    )

    PROGRAM_DISCOUNT_CODE_PATTERN = re.compile(
        r"(?P<readable_id>.+)-"
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    )

    @staticmethod
    def make_program_discount_code(program_readable_id: str) -> str:
        """
        Make the code for a program's internal 100%-off discount (see
        ecommerce.api.create_verified_program_discount).

        The code is the program's readable_id, a dash and a UUID, so
        program_readable_id_from_code can tell which program it belongs to.
        """
        return f"{program_readable_id}-{uuid.uuid4()}"

    @classmethod
    def program_readable_id_from_code(cls, discount_code: str) -> str | None:
        """
        The readable_id in a code make_program_discount_code made, or None
        if the code doesn't have that form.

        The whole code has to match (the readable_id, then a dash and a UUID,
        and nothing else), so a hand-made "program-v1:MITx+DEDP-SPRING" code
        isn't read as belonging to "program-v1:MITx+DEDP". Callers still have
        to check the readable_id names a real program, and that the discount
        is internal.
        """
        match = cls.PROGRAM_DISCOUNT_CODE_PATTERN.fullmatch(discount_code)
        return match["readable_id"] if match else None

    class Meta:
        # A storage-layer backstop for the row-local clauses of
        # validate_discount_shape, because bulk_create and queryset update()
        # skip save(). The cross-table program-products clause can't be
        # expressed here.
        #
        # The type constraint is one-way on purpose: a program-child-purchase
        # redemption may pair with a standard calculation (e.g. a
        # fractional-purchase offer), but the paid-amount-off calculation needs
        # the redemption rules that go with it — and its stored amount is
        # meaningless, so anything nonzero is a lie some reader might believe.
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(discount_type=DISCOUNT_TYPE_PAID_AMOUNT_OFF)
                | (
                    models.Q(redemption_type=REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE)
                    & models.Q(amount=0)
                ),
                name="paid_amount_off_discount_shape",
            ),
            models.CheckConstraint(
                condition=~models.Q(
                    redemption_type=REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE
                )
                | models.Q(automatic=True),
                name="program_child_purchase_requires_automatic",
            ),
            models.CheckConstraint(
                condition=~models.Q(redemption_type=REDEMPTION_TYPE_INTERNAL)
                | models.Q(automatic=False),
                name="internal_discount_never_automatic",
            ),
        ]

    def __str__(self):
        return f"{self.amount} {self.discount_type} {self.redemption_type} - {self.discount_code}"

    def check_date_validity(self):
        stored_expiration_date = None
        # Only a past expiration depends on the stored one, so other saves
        # don't pay for the query.
        if (
            self.pk
            and self.expiration_date is not None
            and self.expiration_date < now_in_utc()
        ):
            stored_expiration_date = (
                Discount.objects.filter(pk=self.pk)
                .values_list("expiration_date", flat=True)
                .first()
            )

        validate_discount_dates(
            activation_date=self.activation_date,
            expiration_date=self.expiration_date,
            stored_expiration_date=stored_expiration_date,
        )

        return True

    def check_shape_validity(self, *, include_product_links=False):
        validate_discount_shape(
            discount_type=self.discount_type,
            redemption_type=self.redemption_type,
            amount=self.amount,
            automatic=self.automatic,
            discount=self if include_product_links else None,
        )

        return True

    def save(self, *args, **kwargs):
        self.check_date_validity()
        # Row-local rules only. The cross-table program-products clause is
        # deliberately not checked here: a stray non-program link (bulk_create,
        # a data migration) would otherwise make every unrelated save() of this
        # row fail with an error about products. clean() and the serializers
        # enforce that clause where the edit is actually being made, and
        # DiscountProduct.save() guards the attach direction.
        self.check_shape_validity()
        super().save(*args, **kwargs)

    def clean(self, *args, **kwargs):
        self.check_date_validity()
        self.check_shape_validity(include_product_links=True)
        super().clean(*args, **kwargs)

    @cached_property
    def is_redeemed(self) -> bool:
        """Returns True if the discount has been redeemed"""
        return DiscountRedemption.objects.filter(redeemed_discount=self).exists()

    def is_user_allowed(self, user: User | None) -> bool:
        """
        Whether ``user`` is on this discount's allow list.

        A discount with no UserDiscount rows is open to everyone. Once it has
        any, only the users named by them may redeem it, and an anonymous or
        missing user may not.
        """
        allowed = self.user_discount_discount.all()
        if not allowed.exists():
            return True
        return bool(
            user is not None
            and user.is_authenticated
            and allowed.filter(user=user).exists()
        )

    def is_redeemable_by(self, user: User, products: Iterable[Product] | None = None):
        """
        Whether ``user`` may redeem this discount. See eligibility_for.

        Independent of check_validity_with_products (product scope and
        liveness); is_valid_for_basket composes the two.

        Args:
            - user (User): The user requesting the discount.
            - products (Iterable[Product] or None): the products the discount is
              being checked against — the basket's, or the one being priced.
        Returns:
            - boolean
        """
        return self.eligibility_for(user, products) is not None

    def eligibility_for(  # noqa: PLR0911
        self, user: User, products: Iterable[Product] | None
    ) -> RedemptionEligibility | None:
        """
        Enforces the redemption rules for a given discount: whether its type is
        learner-redeemable at all, whether it is inside its date window, whether
        this user is in the contract the code belongs to (if it is one), how
        often it may be redeemed, whether this user is on the discount's allow
        list (UserDiscount rows, if it has any), and — for a program-child-purchase redemption
        — whether this user still holds an unconsumed qualifying purchase for
        one of the products in hand.

        Every redemption rule lives here, so that is_redeemable_by and
        discount_product (and so quote_user_price) can't disagree.

        ``products`` is context for the program-child-purchase arm alone.
        Omitting it means no product is in hand (a code redemption, the CMS
        finaid quote), and a program-child-purchase discount is never
        redeemable there.

        Args:
            - user (User): The user requesting the discount.
            - products (Iterable[Product] or None): the products the discount is
              being checked against — the basket's, or the one being priced.
        Returns:
            - RedemptionEligibility, carrying the program-child-purchase source it resolved;
              or None when ``user`` may not redeem this discount
        """
        from ecommerce.discount_sources import resolve_for_discount  # noqa: PLC0415

        # An internal discount is attached only by application code that has
        # already decided eligibility (see REDEMPTION_TYPE_INTERNAL).
        if self.redemption_type == REDEMPTION_TYPE_INTERNAL:
            return None

        if not self.valid_now():
            return None

        # A contract's codes are for its members. Holding one doesn't make
        # someone a member: learners join a code contract through the attach
        # endpoint, which the code-assignment email links to, and managed and
        # auto contracts take members from their organization.
        if self.b2b_contract_id and not (
            user is not None
            and user.is_authenticated
            and user.b2b_contracts.filter(pk=self.b2b_contract_id).exists()
        ):
            return None

        if not self.is_user_allowed(user):
            return None

        if (
            self.redemption_type == REDEMPTION_TYPE_ONE_TIME
            and DiscountRedemption.objects.filter(
                redeemed_discount=self,
                redeemed_order__state=OrderStatus.FULFILLED,
            ).count()
            > 0
        ):
            return None

        if (
            self.redemption_type == REDEMPTION_TYPE_ONE_TIME_PER_USER
            and DiscountRedemption.objects.filter(
                redeemed_discount=self,
                redeemed_order__state=OrderStatus.FULFILLED,
                redeemed_by=user,
            ).count()
            > 0
        ):
            return None

        if (self.max_redemptions or 0) > 0 and DiscountRedemption.objects.filter(
            redeemed_discount=self,
            redeemed_order__state=OrderStatus.FULFILLED,
        ).count() >= self.max_redemptions:
            return None

        if self.redemption_type != REDEMPTION_TYPE_PROGRAM_CHILD_PURCHASE:
            return RedemptionEligibility()

        if products is None:
            return None
        source = resolve_for_discount(self, user, products)
        return RedemptionEligibility(source=source) if source else None

    def applies_to_products(self, products) -> bool:
        """True when the discount has no product links, or one of ``products`` is linked."""
        scope = self.products.aggregate(
            linked=Count("id"),
            matching=Count("id", filter=Q(product_id__in=[p.id for p in products])),
        )
        return not scope["linked"] or bool(scope["matching"])

    def check_validity_with_products(self, products: list):
        """
        Checks if the discount is valid for product
        Returns True if there is no product attached to the discount or if all the products
        are attached with the discount else False.
        Args:
            products (list): List of products.
        Returns:
            Boolean
        """
        return self.applies_to_products(products) and self.valid_now()

    def valid_now(self):
        """Returns True if the discount is valid right now"""
        if self.activation_date is not None and self.activation_date > datetime.now(
            ZoneInfo(settings.TIME_ZONE)
        ):
            return False

        if self.expiration_date is not None and self.expiration_date <= datetime.now(  # noqa: SIM103
            ZoneInfo(settings.TIME_ZONE)
        ):
            return False

        return True

    def is_valid_for_basket(self, basket, *, allow_finaid=False) -> bool:
        """
        Check if the discount is valid for the basket.

        Performs the finaid gate, then delegates
        product scope to check_validity_with_products and the allow list,
        redemption-limit, date-window and program-child-purchase eligibility
        rules to is_redeemable_by.

        Financial assistance discounts are excluded by default, because this
        check is used for discount codes that are submitted by the user, and
        those discounts can't be applied manually. When this is used to check
        automatically applied discounts, "allow_finaid" should be set to True so
        the financial assistance discounts pass the checks.

        Args:
            basket (Basket): The basket to check the discount against.
        Keyword Args:
            allow_finaid (bool): Allow financial assistance discounts.
        Returns:
            bool: True if the discount is valid for the basket, False otherwise.

        """

        if not allow_finaid and self.payment_type == PAYMENT_TYPE_FINANCIAL_ASSISTANCE:
            return False
        products = basket.get_products()
        return self.check_validity_with_products(products) and self.is_redeemable_by(
            basket.user, products
        )

    def friendly_format(self):
        amount = f"{self.amount:.2f}"

        if self.discount_type == DISCOUNT_TYPE_PERCENT_OFF:
            return f"{amount}% off"
        elif self.discount_type == DISCOUNT_TYPE_DOLLARS_OFF:
            return f"${amount} off"
        elif self.discount_type == DISCOUNT_TYPE_FIXED_PRICE:
            return f"a fixed price of ${amount}"
        elif self.discount_type == DISCOUNT_TYPE_PAID_AMOUNT_OFF:
            # The real value is resolved per user; no amount is renderable here.
            return "the amount paid for a prior purchase"

        return "Indeterminate Discount"

    def discount_product(self, product, user=None):
        """
        Returns the price of ``product`` after this discount.

        Args:
            product (Product): the product to discount
            user (User or None): the current user
        Returns:
            Decimal; the discounted price, or None when ``user`` may not redeem
            this discount for ``product``
        """
        from ecommerce.discount_sources import spends_source  # noqa: PLC0415
        from ecommerce.discounts import DiscountType  # noqa: PLC0415

        resolved_amounts = {}
        if user is None:
            # No user bypasses the eligibility arm and resolves no amount, so a
            # program-child-purchase discount quotes full price here; only
            # callers that have already gated the discount on a real user may
            # pass None.
            if not self.valid_now():
                return None
        else:
            eligibility = self.eligibility_for(user, [product])
            if eligibility is None:
                return None
            # One resolve serves both the eligibility check and the amount.
            if eligibility.source and spends_source(self):
                resolved_amounts = {self.id: eligibility.source.amount}
        return DiscountType.get_discounted_price(
            [self], product, resolved_amounts=resolved_amounts
        ).quantize(Decimal("0.01"))

    def b2b_contracts(self):
        """Return the B2B contract this code belongs to, as a queryset."""
        from b2b.models import ContractPage  # noqa: PLC0415

        return ContractPage.objects.filter(pk=self.b2b_contract_id)


class DiscountProduct(TimestampedModel):
    discount = models.ForeignKey(
        Discount, on_delete=models.CASCADE, related_name="products"
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="discounts",
        blank=True,
        null=True,
    )

    def _check_program_child_purchase_validity(self):
        # A blank discount is the FK field's own validation error to report.
        if self.discount_id:
            validate_program_child_purchase_product(
                redemption_type=self.discount.redemption_type, product=self.product
            )

    def clean(self, *args, **kwargs):
        self._check_program_child_purchase_validity()
        super().clean(*args, **kwargs)

    def save(self, *args, **kwargs):
        self._check_program_child_purchase_validity()
        super().save(*args, **kwargs)

    def __str__(self):
        purchaseable_object = (
            str(self.product.purchasable_object)
            if self.product and self.product.purchasable_object
            else "No Product"
        )
        return (
            f"Discount {self.discount.discount_code} for product {purchaseable_object}"
        )


class UserDiscount(TimestampedModel):
    """
    Allow list entry: lets ``user`` redeem ``discount``.

    A discount with no UserDiscount rows can be redeemed by anyone who is
    otherwise eligible. Once it has any, only the users named by them can
    redeem it. Attaching a row never applies the discount to the user's cart;
    they still have to supply the code (or have an automatic or flexible
    pricing discount apply on its own merits).
    """

    discount = models.ForeignKey(
        Discount, on_delete=models.CASCADE, related_name="user_discount_discount"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="user_discount_user",
    )

    def __str__(self):
        return f"{self.discount} {self.user}"


class OrderStatus(TextChoices):
    PENDING = "pending"
    FULFILLED = "fulfilled"
    CANCELED = "canceled"
    DECLINED = "declined"
    ERRORED = "errored"
    REFUNDED = "refunded"
    REVIEW = "review"
    PARTIALLY_REFUNDED = "partially_refunded"


class OrderRefundStatus(TextChoices):
    """
    Where an order sits in the self-service refund flow.

    Derived state, not stored: it combines the order's own status, any refund
    request the learner has already made, and the refund window. Consumers get
    one value to branch on instead of reassembling those rules themselves.
    """

    COMPLETED = "completed"
    REQUESTED = "requested"
    DENIED = "denied"
    ELIGIBLE = "eligible"
    REVIEW_REQUIRED = "review_required"
    WINDOW_CLOSED = "window_closed"
    INELIGIBLE = "ineligible"


class OrderFlow:
    state = State(OrderStatus, default=OrderStatus.PENDING)

    def __init__(self, order, user):
        self.order = order
        self.user = user

    @state.setter()
    def _set_order_state(self, value):
        self.order.state = value

    @state.getter()
    def _get_order_state(self):
        return self.order.state

    @state.on_success()
    def _on_transition_success(self, descriptor, source, target, **kwargs):  # noqa: ARG002
        self.order.save()

    @state.transition(
        source=State.ANY,
        target=OrderStatus.CANCELED,
        permission=this.is_approver,
    )
    def cancel(self, *, api_response_data: dict | None = None):
        """Cancel this order. Create a transaction if we have data for that."""

        if isinstance(api_response_data, dict):
            self.create_transaction(api_response_data)

    def is_approver(self, user):
        return user.is_staff

    # No permission: decline is a payment-processor decision, so it shouldn't
    # be manually triggerable from the admin without a recorded transaction.
    @state.transition(
        source=OrderStatus.PENDING,
        target=OrderStatus.DECLINED,
    )
    def decline(self):
        """
        Decline this order. This additionally clears the discount redemptions
        for the order so the discounts can be reused.
        """
        for redemption in self.order.discounts.all():
            redemption.delete()

        return self

    @state.transition(source=State.ANY, target=OrderStatus.ERRORED)
    def errored(self, *, api_response_data: dict | None = None):
        """Error this order"""

        if isinstance(api_response_data, dict):
            self.create_transaction(api_response_data)

    @state.transition(
        source=OrderStatus.FULFILLED,
        target=OrderStatus.REFUNDED,
        permission=this.is_approver,
    )
    def refund(
        self,
        *,
        api_response_data: dict | None = None,
        send_email: bool = True,
        **kwargs,
    ):
        """
        Records the refund, and optionally attempts to unenroll the learner from
        the things they bought.

        Args:
            api_response_data (dict): In case of API response we will have the response data dictionary
            send_email (bool): email the learner about the refund. Off when the
                refund is a side effect of refunding another order, which sends
                its own email.
            kwargs: Ideally it should have named parameters such as
            1- amount: that was refunded
            2- reason: for refunding the order

            at hand with enough details, So when the dict is passed we would save it as is,
            otherwise fallback to default dict creation below
        Returns:
            Object (Transaction): return the refund transaction object for the refund.
        """
        amount = kwargs.get("amount")
        reason = kwargs.get("reason")

        transaction_id = api_response_data.get("id") if api_response_data else None
        if transaction_id is None:
            raise ValidationError(
                "Failed to record transaction: Missing transaction id from refund API response"  # noqa: EM101
            )

        refund_transaction, _ = self.order.transactions.get_or_create(
            transaction_id=transaction_id,
            data=api_response_data,
            amount=amount,
            transaction_type=TRANSACTION_TYPE_REFUND,
            reason=reason,
        )

        if send_email:
            # Queue after commit so the worker can see the refund transaction.
            transaction.on_commit(lambda: send_order_refund_email.delay(self.order.id))

        return refund_transaction

    def create_transaction(self, payment_data, *, reason: str | None = None):
        """Create a record of the payment processor transaction."""

        transaction_payload = {
            "transaction_id": "",
            "amount": Decimal(0),
            "data": payment_data,
        }

        if self.order.total_price_paid == 0 or payment_data.get("is_administrative"):
            # If the price paid was $0, then we don't necessarily have a payment
            # processor, so generate the transaction ID. Do this also if we've
            # generated the payload ("is_administrative" is set).
            transaction_payload["transaction_id"] = uuid.uuid4()
        elif self.order.gateway_type == MITOL_PAYMENT_GATEWAY_CYBERSOURCE:
            transaction_payload["transaction_id"] = payment_data.get("transaction_id")
            # SA responses use req_amount; REST API responses use amount
            raw_amount = payment_data.get("amount") or payment_data.get("req_amount", 0)
            transaction_payload["amount"] = Decimal(str(raw_amount))
        elif self.order.gateway_type == MITOL_PAYMENT_GATEWAY_STRIPE:
            # This expects the Event, which has a unique ID.
            transaction_payload["transaction_id"] = payment_data.get("id")
            if (
                payment_data.get("data")
                and payment_data["data"].get("object")
                and "amount_total" in payment_data["data"]["object"]
            ):
                # Also, Stripe stores amounts as strings and USD amounts specifically
                # in cents.

                transaction_payload["amount"] = (
                    Decimal(payment_data["data"]["object"]["amount_total"]) / 100
                )
        else:
            msg = "Failed to record transaction: unable to determine the origin of the passed data"
            raise ValidationError(msg)

        if not transaction_payload["transaction_id"]:
            msg = "Failed to record transaction: Missing transaction id from payment API response"
            raise ValidationError(msg)

        if reason:
            transaction_payload["reason"] = reason

        order_transaction, created = self.order.transactions.get_or_create(
            transaction_id=transaction_payload["transaction_id"],
            defaults=transaction_payload,
        )

        if (
            not created
            and order_transaction.reason
            == STRIPE_TRANSACTION_REASON_INITIAL_CHECKOUTSESSION
            and payment_data.get("object") == STRIPE_OBJECT_CHECKOUT_SESSION
        ):
            # The order is being fulfilled from its CheckoutSession (by the
            # pending or stale order checks) rather than the webhook event.
            # That's the session logged at checkout, so it has the same ID.
            # Keep the paid copy: it has the PaymentIntent or PaymentRecord
            # that refunds are matched on, and the one from checkout doesn't.
            order_transaction.data = payment_data
            update_fields = ["data", "updated_on"]
            # Only a paid session has an amount to record. The pending order
            # check also sends the session here when it cancels an order whose
            # session expired, and nothing was paid for that one. amount_total
            # is in cents, like the Event's.
            if (
                payment_data.get("payment_status") == STRIPE_PAYMENT_STATUS_PAID
                and payment_data.get("amount_total") is not None
            ):
                order_transaction.amount = Decimal(payment_data["amount_total"]) / 100
                update_fields.append("amount")
            order_transaction.save(update_fields=update_fields)

        return order_transaction, created

    def create_enrollments(self):
        """Create enrollments using the process_transaction_line hook."""

        if not self.order.is_fulfilled:
            return

        pm = get_plugin_manager()

        for line in self.order.lines.all():
            pm.hook.process_transaction_line(line=line)

    @state.transition(
        source=OrderStatus.PENDING,
        target=OrderStatus.FULFILLED,
    )
    def fulfill(
        self,
        payment_data,
        already_enrolled=False,  # noqa: FBT002
        skip_receipt=False,  # noqa: FBT002
        skip_fulfillment=False,  # noqa: FBT002
    ):
        """Fulfill the order - create a transaction, send email, trigger plugins."""
        from ecommerce.discount_sources import log_source_anomalies  # noqa: PLC0415

        # record the transaction
        self.create_transaction(payment_data)

        # Monitoring only: it logs and never raises, which is what keeps a
        # charged order from being stranded (viewflow restores the initial
        # state on any exception in a transition body, wherever it happens).
        # Running after the transaction just keeps the Transaction row on a
        # query failure.
        log_source_anomalies(self.order)

        # record all the courseruns in the order (unless we're told not to)
        if not skip_fulfillment:
            self.create_enrollments()

        # No email is required as this order is generated from management command
        # Skip receipt emails for UAI orders and program-derived course run orders
        if (
            not already_enrolled
            and not skip_receipt
            and not skip_fulfillment
            and not is_uai_order(self.order)
            and not is_xpro_order(self.order)
            and not is_contract_order(self.order)
        ):
            transaction.on_commit(self.order.send_ecommerce_order_receipt)


class Order(TimestampedModel, UserLocationModel):
    """An order containing information for a purchase."""

    state = models.CharField(max_length=150, choices=OrderStatus)
    purchaser = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="orders",
    )
    total_price_paid = models.DecimalField(
        decimal_places=5,
        max_digits=20,
    )
    reference_number = models.CharField(max_length=255, null=True, blank=True)  # noqa: DJ001
    gateway_type = models.CharField(
        max_length=32,
        blank=True,
        default=MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
        help_text="The payment gateway used for this order. Must match one of the supported payment gateways in ol-django.",
    )

    def get_tax_records(self) -> list[LineTax]:
        """
        Return the tax records on all of the order's lines.

        Loads them once per order instance (two queries: lines, then taxes).
        """

        models.prefetch_related_objects([self], "lines__taxes")
        return [tax for line in self.lines.all() for tax in line.taxes.all()]

    def get_object_flow(self):
        """Instantiate the flow without default constructor"""
        return OrderFlow(self, user=self.purchaser)

    # override save method to auto-fill generated_rerefence_number
    def save(self, *args, **kwargs):
        # initial save in order to get primary key for new order
        super().save(*args, **kwargs)

        # can't insert twice because it'll try to insert with a PK now
        kwargs.pop("force_insert", None)

        # if we don't have a generated reference number, we generate one and save again
        if self.reference_number is None:
            self.reference_number = self._generate_reference_number()
            super().save(*args, **kwargs)

    # Flag to determine if the order is in review status - if it is, then
    # we need to not step on the basket that may or may not exist when it is
    # accepted
    @property
    def is_review(self):
        return self.state == OrderStatus.REVIEW

    @property
    def is_fulfilled(self):
        return self.state == OrderStatus.FULFILLED

    @cached_property
    def refund_deadline(self):
        """
        Return the moment the standard refund window closes:
        - REFUND_WINDOW_DAYS after purchase, OR
        - REFUND_WINDOW_DAYS after the course start date, if the user purchased
          before the course started.

        Whichever is later, since either one on its own makes the order eligible.
        """
        window = timedelta(days=REFUND_WINDOW_DAYS)
        return max(
            [
                self.created_on + window,
                *[
                    run.start_date + window
                    for run in self.purchased_runs
                    if run.start_date and run.start_date > self.created_on
                ],
            ]
        )

    @property
    def is_within_refund_window(self):
        """Return True if the standard refund window has not closed yet."""
        return now_in_utc() <= self.refund_deadline

    @property
    def is_refund_eligible(self):
        """
        True when `refund_status` is `eligible`: the in-window self-service case.

        A `review_required` or `window_closed` order is still submittable
        through the free-text request path; see `refund_status`.
        """
        return self.refund_status == OrderRefundStatus.ELIGIBLE

    @cached_property
    def is_b2b_order(self):
        """
        Return True if any line item belongs to a B2B contract.

        Reads the line's denormalized `purchased_object` rather than resolving
        `product.purchasable_object` through reversion. The two identify the same
        object: `Line` rows are created with `purchased_object_id` and
        `purchased_content_type_id` copied straight off the product, and that
        triple is the line's uniqueness constraint.

        ``OrderHistoryViewSet`` annotates this same name with
        ``b2b_order_exists()`` so a page of orders doesn't query per row.
        """
        return any(line.b2b_contract for line in self.lines.all())

    @cached_property
    def funds_fulfilled_redemption(self):
        """
        True when a line of this order funds a paid-amount-off redemption on a
        fulfilled order (hq#11846).

        One query per order. Querysets that serialize many orders annotate
        this name with ``funds_fulfilled_redemption_exists()`` instead: the
        annotation lands in the instance dict, which is where a cached_property
        reads from, so the per-order query never runs.
        """
        from ecommerce.discount_sources import (  # noqa: PLC0415
            fulfilled_redemptions_funded_by,
        )

        return fulfilled_redemptions_funded_by(self).exists()

    @cached_property
    def latest_refund_request(self):
        """Return the learner's most recent refund request for this order, if any."""
        # Sorted in Python off `.all()` so that a caller's
        # `prefetch_related("refund_requests")` serves this: `order_by()` on a
        # related manager clones the queryset, which bypasses the prefetch cache
        # and costs one query per order on the history endpoint. RefundRequest
        # declares no Meta.ordering, so the ordering cannot be left to the
        # database either; pk breaks ties so the answer does not depend on the
        # order rows come back in.
        requests = sorted(
            self.refund_requests.all(),
            key=lambda request: (request.created_on, request.pk),
        )
        return requests[-1] if requests else None

    @property
    def refund_reviewed_on(self):
        """
        Return when the latest refund request was decided, or None if it is
        still pending.

        `RefundRequest` carries no dedicated review timestamp. A request only
        leaves `pending` when someone acts on it, so `updated_on` is that moment.
        """
        request = self.latest_refund_request
        if request and request.status != RefundRequestStatus.PENDING:
            return request.updated_on
        return None

    @property
    def refund_status(self):
        """
        Return where this order sits in the self-service refund flow.

        Precedence matters: a refund that already happened settles the question,
        then any request the learner has made, then whether the order is
        refundable at all, then whether a person has to review it, and only then
        the window.

        `eligible` means the in-window request form with preset reasons.
        `review_required` and `window_closed` are both still submittable through
        the free-text path — `RefundRequestSerializer` gates on ownership,
        fulfilled state, B2B and an existing pending request, never on the
        window — and land in the manual queue instead.
        """
        if self.state in (OrderStatus.REFUNDED, OrderStatus.PARTIALLY_REFUNDED):
            return OrderRefundStatus.COMPLETED

        latest_request = self.latest_refund_request
        if latest_request:
            # An approved request still reads as "requested" until the money moves,
            # since nothing marks the refund itself as done.
            return (
                OrderRefundStatus.DENIED
                if latest_request.status == RefundRequestStatus.DENIED
                else OrderRefundStatus.REQUESTED
            )

        if self.state != OrderStatus.FULFILLED or self.is_b2b_order:
            return OrderRefundStatus.INELIGIBLE

        # Refunding this order would leave the credit it funded in place —
        # clawback is out of scope — so the request is accepted but reviewed
        # by a person regardless of the window.
        if self.funds_fulfilled_redemption:
            return OrderRefundStatus.REVIEW_REQUIRED

        return (
            OrderRefundStatus.ELIGIBLE
            if self.is_within_refund_window
            else OrderRefundStatus.WINDOW_CLOSED
        )

    @property
    def is_auto_refund_eligible(self):
        """
        True when a refund request for this order can be approved and refunded
        without a person reviewing it: fulfilled, not B2B, inside the refund
        window, and none of the cases that need a decision.

        Those are an order that received a paid-amount-off ("complete your
        program") discount, and one that funded such a discount on another
        order. Whether the payment can be refunded through the gateway is
        checked separately, in `auto_refund_request`. Program orders are held back too: refunding
        them with unenrollment mishandles nested programs (hq#13818), so they
        stay manual until that is fixed.
        """
        return (
            self.state == OrderStatus.FULFILLED
            and not self.is_b2b_order
            and self.is_within_refund_window
            and not self.purchased_programs
            and not self.discounts.filter(
                redeemed_discount__discount_type=DISCOUNT_TYPE_PAID_AMOUNT_OFF
            ).exists()
            and not self.funds_fulfilled_redemption
        )

    def _generate_reference_number(self):
        return f"{REFERENCE_NUMBER_PREFIX}{settings.ENVIRONMENT}-{self.id}"

    @property
    def purchased_runs(self):
        """Return a list of purchased CourseRuns"""

        return [
            line.purchased_object
            for line in self.lines.all()
            if isinstance(line.purchased_object, CourseRun)
        ]

    @property
    def enrolled_paid_runs(self):
        """
        Return the CourseRuns whose enrollments this order's payment covers.

        The order line stays fixed to the run bought at checkout, but the
        PaidCourseRun moves to the new run on deferral, so both are included.
        Runs also paid for by another fulfilled order are excluded so a refund
        doesn't revoke a separately purchased seat.
        """
        runs = {run.id: run for run in self.purchased_runs}
        for paid_run in self.paid_course_runs.select_related("course_run"):
            runs.setdefault(paid_run.course_run_id, paid_run.course_run)
        still_paid_run_ids = set(
            PaidCourseRun.objects.filter(
                user_id=self.purchaser_id,
                course_run_id__in=runs,
                order__state=OrderStatus.FULFILLED,
            )
            .exclude(order_id=self.pk)
            .values_list("course_run_id", flat=True)
        )
        return [run for run_id, run in runs.items() if run_id not in still_paid_run_ids]

    @property
    def purchased_programs(self):
        """Return a list of purchased Programs"""

        return [
            line.purchased_object
            for line in self.lines.all()
            if isinstance(line.purchased_object, Program)
        ]

    def __str__(self):
        return f"{self.state.capitalize()} Order for {self.purchaser.name} ({self.purchaser.email})"

    @staticmethod
    def decode_reference_number(refno):
        return refno.replace(f"{REFERENCE_NUMBER_PREFIX}{settings.ENVIRONMENT}-", "")

    def send_ecommerce_order_receipt(self):
        send_ecommerce_order_receipt.delay(self.id)


class PendingOrder(Order):
    """An order that is pending payment"""

    @transaction.atomic
    def _create_with_data(  # noqa: PLR0913
        self,
        products: List[Tuple[Product, ContractPage | None]],  # noqa: UP006
        user: User,
        discounts: List[Discount] | None = None,  # noqa: UP006
        gateway_type: str = settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY,
        location_from: UserLocationModel | None = None,
        taxes_by_product: dict[int, list[TaxRecord]] | None = None,
    ):
        """
        Creates a new PendingOrder with the supplied data.

        The most current version of each Product passed in is selected, and the
        contract is attached if it is also specified. Discounts will be applied
        if they are also provided. Discount validation is not run at this point.

        Args:
            products (List[Product, ContractPage|None]):  A list of Products to
                add to the order, optionally with ContractPage for B2B orders.
            user (User):  The purchasing user.
            discounts (List[Discounts]):  A list of Discounts to apply to each
                Line associated with the order.
            gateway_type (str): The PaymentGateway class for the order.
            location_from (UserLocationModel|None): a record (usually the
                basket) to copy the user's location from.
            taxes_by_product (dict|None): tax records (usually the basket
                items') keyed by product ID. Each line is taxed at the same
                rate versions, on the line's own price.

        Returns:
            PendingOrder
        """
        unique_products = {}
        for product, contract in products:
            product_key = (product.content_type_id, product.object_id)
            existing_product = unique_products.get(product_key)
            if existing_product:
                if existing_product[1] != contract:
                    msg = "Duplicate products cannot have conflicting contracts."
                    raise ValidationError(msg)
                continue
            unique_products[product_key] = (product, contract)
        products = list(unique_products.values())

        # Get the details from each Product.
        product_versions, product_object_ids, product_content_types = [], [], []
        for product, _ in products:
            # Per docs, this should sort most recent first.
            product_version = Version.objects.get_for_object(product).first()

            if not product_version:
                msg = f"Product {product} is improperly constructed: no versions"
                raise ValueError(msg)

            product_versions.append(product_version)
            product_object_ids.append(product.object_id)
            product_content_types.append(product.content_type_id)

        order = Order(
            state=OrderStatus.PENDING,
            purchaser=user,
            total_price_paid=0,
            gateway_type=gateway_type,
        )
        order.copy_location_from(location_from)
        order.save()

        # Apply any discounts to the PendingOrder
        if discounts:
            from ecommerce.discount_sources import source_line_for  # noqa: PLC0415

            now = now_in_utc()
            for discount in discounts:
                if discount:
                    order.discounts.create(
                        redemption_date=now,
                        redeemed_by=user,
                        redeemed_discount=discount,
                        source_line=source_line_for(
                            discount, user, [product[0] for product in products]
                        ),
                    )

        # Create Lines for each product.  Calculate the Order total based on Lines and discount.
        total = 0
        for i, product_tuple in enumerate(products):
            product, contract = product_tuple
            line = Line.objects.create(
                order=order,
                purchased_object_id=product.object_id,
                purchased_content_type_id=product.content_type_id,
                product_version=product_versions[i],
                quantity=1,
                discounted_unit_price=Line.compute_discounted_unit_price_for(
                    order, product_versions[i]
                ),
                b2b_contract=contract,
            )
            total += line.discounted_price + Line.record_taxes(
                line, (taxes_by_product or {}).get(product.id, [])
            )

        order.total_price_paid = total

        order.save()

        return order

    @classmethod
    def create_from_basket(
        cls,
        basket: Basket,
        *,
        gateway_type: str = settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY,
    ):
        """
        Creates a new pending order from a basket

        Args:
            basket (Basket):  the user's basket to create an order for

        Returns:
            PendingOrder: the created pending order
        """
        products = basket.get_products_contracts()
        discounts = [
            basket_discount.redeemed_discount
            for basket_discount in basket.discounts.all()
        ]
        taxes_by_product = {}
        for item in basket.basket_items.prefetch_related("taxes"):
            taxes_by_product[item.product_id] = list(item.taxes.all())

        order = cls._create_with_data(
            cls,
            products,
            basket.user,
            discounts,
            gateway_type,
            location_from=basket,
            taxes_by_product=taxes_by_product,
        )
        return order  # noqa: RET504

    @classmethod
    def create_from_product(
        cls,
        product: Product,
        user: User,
        discount: Discount | None = None,
        *,
        gateway_type: str = settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY,
    ):
        """
        Creates a new pending order from a product

        This order is never taxed: it has no location and no tax records, so
        its total is the product's discounted price alone. Use it only for
        orders that are not charged through checkout: zero-value orders, orders
        backfilled for historical enrollments, and the pending order that
        tracks an audit enrollment in HubSpot. Anything that charges the user
        goes through a basket (create_from_basket), where checkout assesses
        the tax. Nothing taxes a PendingOrder after it is created.

        Args:
            product (Product):  the product to create an order for
            user (User):  the user to create an order for
            discount (Discount):  the discount code to create an order discount redemption

        Returns:
            PendingOrder: the created pending order
        """

        order = cls._create_with_data(
            cls,
            [(product, None)],
            user,
            [discount],
            gateway_type,
        )

        return order  # noqa: RET504

    class Meta:
        proxy = True


class FulfilledOrder(Order):
    """An order that has a fulfilled payment"""

    class Meta:
        proxy = True


class ReviewOrder(Order):
    """An order that has been placed under review by the payment processor."""

    class Meta:
        proxy = True


class CanceledOrder(Order):
    """
    An order that is canceled.

    The state of this can't be altered further.
    """

    class Meta:
        proxy = True


class RefundedOrder(Order):
    """
    An order that is refunded.

    The state of this can't be altered further.
    """

    class Meta:
        proxy = True


class DeclinedOrder(Order):
    """
    An order that is declined.

    The state of this can't be altered further.
    """

    class Meta:
        proxy = True


class ErroredOrder(Order):
    """
    An order that is errored.

    The state of this can't be altered further.
    """

    class Meta:
        proxy = True


class PartiallyRefundedOrder(Order):
    """
    An order that is partially refunded.

    The state of this can't be altered further.
    """

    class Meta:
        proxy = True


def _product_from_version(version):
    """Reconstruct the Product a reversion Version snapshots.

    The Product is unsaved and its row may be gone: an order line has to render
    what was bought even after the product is deleted, so the fields come from
    the Version's `field_dict` rather than from a lookup. Callers holding a
    `Line` want `Line.product`, which caches this -- the returned instance
    resolves its generic `purchasable_object`, and the CMS pages under it, once
    per instance, so rebuilding per reader multiplies that walk.
    """
    if version is None:
        return None
    field_dict = version.field_dict
    return Product(
        id=field_dict["id"],
        content_type_id=field_dict["content_type_id"],
        object_id=field_dict["object_id"],
        price=field_dict["price"],
        description=field_dict["description"],
        is_active=field_dict["is_active"],
    )


def b2b_order_exists() -> Exists:
    """
    The question ``Order.is_b2b_order`` asks, as an ``Exists`` for annotating
    an Order queryset under that same name.
    """
    return Exists(
        Line.objects.filter(order_id=OuterRef("pk"), b2b_contract__isnull=False)
    )


class Line(TaxedItemMixin, TimestampedModel):
    """A line in an Order."""

    valid_purchasable_objects = valid_purchasable_objects_list()

    def _order_line_product_versions():
        """Returns a Q object filtering to Versions for Products"""
        return models.Q()

    order = models.ForeignKey(
        "ecommerce.Order",
        on_delete=models.CASCADE,
        related_name="lines",
    )
    product_version = models.ForeignKey(
        "reversion.Version",
        limit_choices_to=_order_line_product_versions,
        on_delete=models.CASCADE,
    )
    quantity = models.PositiveIntegerField()
    discounted_unit_price = models.DecimalField(
        decimal_places=5,
        max_digits=20,
        help_text="Post-discount price of one unit, recorded when the order was priced.",
    )
    b2b_contract = models.ForeignKey(
        "b2b.ContractPage", on_delete=models.DO_NOTHING, related_name="+", null=True
    )

    # denormalized reference which otherwise requires the lookup: line.product_version.product.purchasable_object
    purchased_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        limit_choices_to=valid_purchasable_objects,
        null=True,
    )
    purchased_object_id = models.PositiveIntegerField(null=True)
    purchased_object = GenericForeignKey(
        "purchased_content_type", "purchased_object_id"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["order_id", "purchased_content_type", "purchased_object_id"],
                name="unique_order_purchased_object",
            )
        ]

    @staticmethod
    def record_taxes(line: Line, tax_records: Iterable[TaxRecord]) -> Decimal:
        """
        Tax a line at the rate versions of the given tax records.

        The tax is worked out again on the line's own price, so it matches
        what the line charges.

        Returns:
        - Decimal: the total tax recorded
        """
        from ecommerce.tax import calculate_tax_from_version  # noqa: PLC0415

        total = Decimal("0.00")
        for record in tax_records:
            calculated = replace(
                calculate_tax_from_version(
                    line.discounted_price, record.tax_rate_version
                ),
                location_flag_version=record.location_flag_version,
            )
            LineTax.objects.create(line=line, **LineTax.fields_from(calculated))
            total += calculated.tax_amount

        return total

    @property
    def item_description(self):
        return self.product_version.field_dict["description"]

    @property
    def content_type(self):
        return self.product_version.field_dict["content_type"]

    @property
    def unit_price(self):
        """Return the price of the product"""
        return self.product_version.field_dict["price"]

    @cached_property
    def total_price(self):
        """Return the price of the product"""
        return self.unit_price * self.quantity

    @staticmethod
    def compute_discounted_unit_price_for(order, product_version):
        """Price of one unit of product_version under the discounts currently on order."""
        from ecommerce.discount_sources import (  # noqa: PLC0415
            resolved_amounts_from_redemptions,
        )
        from ecommerce.discounts import DiscountType  # noqa: PLC0415

        # source_line is joined for the paid-amount-off rows rather than
        # fetched lazily per row.
        redemptions = list(
            order.discounts.select_related("redeemed_discount", "source_line")
        )
        discounts = [redemption.redeemed_discount for redemption in redemptions]

        return DiscountType.get_discounted_price(
            discounts,
            _product_from_version(product_version),
            resolved_amounts=resolved_amounts_from_redemptions(redemptions),
        ).quantize(Decimal("0.01"))

    def compute_discounted_unit_price(self):
        """Price of one unit under the discounts currently on the order."""
        return Line.compute_discounted_unit_price_for(self.order, self.product_version)

    def get_discounted_unit_price(self):
        """
        Price of one unit after discount, quantized to cents.

        Reads the price recorded when the order was priced, so it does not drift
        when a discount is edited afterwards.

        The column is numeric(20,5), and discounted_price is str()'d into the
        signed CyberSource payload, which must be 2dp — so quantize on the way
        out or item_0_unit_price ships as "999.00000".

        This is a price, not a receipt: an unpaid order still carries a value.
        """
        return self.discounted_unit_price.quantize(Decimal("0.01"))

    def record_discounted_unit_price(self):
        """
        Record the post-discount unit price and save it.

        Call this from every path that re-prices a saved Line, once
        product_version is final; a path that creates one sets the price in the
        INSERT instead, because the column is non-null. Skips the write when the
        price is unchanged, so re-pricing an untouched pending order does not
        churn updated_on.
        """
        new_price = self.compute_discounted_unit_price()
        if new_price != self.discounted_unit_price:
            self.discounted_unit_price = new_price
            self.save(update_fields=["discounted_unit_price", "updated_on"])
        return self.discounted_unit_price

    @property
    def discounted_price(self):
        """Return the price of the product with discounts"""
        return self.get_discounted_unit_price() * self.quantity

    @cached_property
    def product(self):
        product = _product_from_version(self.product_version)
        # A line's `purchased_object` and its product's `purchasable_object`
        # are expected to be the same row: the app copies the line's ids off
        # the product. The product is rebuilt from a snapshot, so only the
        # line's can be prefetched. If it has been, give it to the product so
        # reading it there costs no query. The ids can differ when the
        # snapshot is not the product's current state (a line re-pinned to an
        # older Version, a product repointed without recording one), and
        # assigning would overwrite the snapshot's ids, so those are skipped.
        purchased_object_field = self._meta.get_field("purchased_object")
        if (
            purchased_object_field.is_cached(self)
            and self.purchased_object is not None
            and (self.purchased_content_type_id, self.purchased_object_id)
            == (product.content_type_id, product.object_id)
        ):
            product.purchasable_object = self.purchased_object
        return product

    @cached_property
    def product_content_type(self):
        """Return the content type of the product this line snapshots."""
        # `product` is rebuilt in Python from a reversion Version, so traversing
        # its `content_type` FK would cost a query per line and no prefetch can
        # reach it. The id is in the Version's field_dict, and `get_for_id` is
        # process-cached, so resolving it from the id is free.
        return ContentType.objects.get_for_id(self.product.content_type_id)

    @cached_property
    def courseware(self):
        """Return a string representation of the courseware object."""

        if isinstance(self.purchased_object, CourseRun):
            return self.purchased_object.course.title
        elif isinstance(self.purchased_object, Program):
            return self.purchased_object.readable_id
        else:
            return "Invalid Product"

    def __str__(self):
        return f"{self.product_version}"


class Transaction(TimestampedModel):
    """A transaction on an order, generally a payment but can also cover refunds"""

    # Per CyberSourse, Request ID should be 22 digits
    transaction_id = models.CharField(max_length=255, unique=True)

    order = models.ForeignKey(
        "ecommerce.Order", on_delete=models.CASCADE, related_name="transactions"
    )
    amount = models.DecimalField(
        decimal_places=5,
        max_digits=20,
    )
    data = models.JSONField()
    transaction_type = models.TextField(
        choices=TRANSACTION_TYPES,
        default=TRANSACTION_TYPE_PAYMENT,
        null=False,
        max_length=20,
    )
    reason = models.CharField(max_length=255, blank=True)


class BasketDiscount(TimestampedModel):
    """
    This is a mirror of DiscountRedemption, but is designed to attach the
    redemption to a Basket rather than an Order, allowing discount codes to be
    used as long as a customer has a basket at all. These also need to be
    ephemeral, so we don't clog up the DiscountRedemption model with FKs to
    removed objects.
    """

    redemption_date = models.DateTimeField()
    redeemed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )
    redeemed_discount = models.ForeignKey(
        Discount, on_delete=models.CASCADE, related_name="+"
    )
    redeemed_basket = models.ForeignKey(
        Basket, on_delete=models.CASCADE, related_name="discounts"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["redeemed_by", "redeemed_basket"], name="unique_basket_discount"
            )
        ]

    def __str__(self):
        return f"{self.redemption_date}: {self.redeemed_discount}, {self.redeemed_by}"

    def convert_to_order(self, order: Order):
        """
        Converts basket discounts to order redemptions. Discounts
        applied to the basket are meant to be ephemeral; this makes them
        permanent.

        Args:
            - order (Order): The order to add the discount to.
        Returns:
            - DiscountRedemption for the converted redemption.
        """
        (redemption, isNew) = DiscountRedemption.objects.get_or_create(
            redemption_date=self.redemption_date,
            redeemed_by=self.redeemed_by,
            redeemed_discount=self.redeemed_discount,
            redeemed_order=order,
        )

        if isNew:
            redemption.save()

        return redemption


class DiscountRedemption(TimestampedModel):
    """
    Tracks when discounts were redeemed
    """

    redemption_date = models.DateTimeField()
    redeemed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )
    redeemed_discount = models.ForeignKey(
        Discount, on_delete=models.CASCADE, related_name="order_redemptions"
    )
    redeemed_order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="discounts"
    )
    # PROTECT: once a line funds a redemption its order is part of another
    # order's price history and must stay reconstructible.
    source_line = models.ForeignKey(
        Line,
        on_delete=models.PROTECT,
        related_name="funded_redemptions",
        null=True,
        blank=True,
        help_text="The prior purchase line that funds this redemption.",
    )

    def __str__(self):
        return f"{self.redemption_date}: {self.redeemed_discount}, {self.redeemed_by}"


class StripeEventLog(TimestampedModel):
    """Logs the events that are received by Stripe."""

    event_id = models.CharField(max_length=255)
    event_type = models.CharField(max_length=255, default="invalid.event")
    event_data = models.JSONField()
    related_order = models.ForeignKey(Order, on_delete=models.DO_NOTHING, null=True)

    def __str__(self):
        """Return a useful string representation."""

        event_type = self.event_data.get("type", "Invalid Event")

        return f"Event {self.event_id} type {event_type} received {self.created_on}"

    def save(self, **kwargs):
        """Only allow future saves to adjust the related_order field."""

        if self.pk:
            kwargs["update_fields"] = ["related_order"]
        elif not self.event_type or self.event_type == "invalid.event":
            # Extract event_type
            self.event_type = self.event_data.get("type", "invalid.event")

        super().save(**kwargs)


class RefundReasonChoices(models.TextChoices):
    """
    Reasons a learner can give for requesting a refund.

    The first seven are the choices the refund modal offers, in the order it
    shows them. The last two predate that design and are kept so existing
    requests still resolve to a label; nothing submits them any more.
    """

    NOT_ENOUGH_TIME = "not_enough_time", "I do not have enough time"
    COURSE_NOT_AS_EXPECTED = "course_not_as_expected", "Course is not what I expected"
    TECHNICAL_DIFFICULTIES = "technical_difficulties", "I had a technical issue"
    COURSE_TOO_DIFFICULT = "course_too_difficult", "Course is too difficult"
    PURCHASED_BY_MISTAKE = "purchased_by_mistake", "I purchased by mistake"
    PREFER_NOT_TO_SAY = "prefer_not_to_say", "Prefer not to say"
    OTHER = "other", "Other"

    ENROLLED_IN_ANOTHER_COURSE = (
        "enrolled_in_another_course",
        "I enrolled in another course",
    )
    FINANCIAL_REASONS = "financial_reasons", "Financial reasons"


class RefundRequestStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    DENIED = "denied", "Denied"


class RefundRequest(TimestampedModel):
    """A learner-submitted request for an order refund."""

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="refund_requests",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="refund_requests",
    )
    refund_reason = models.CharField(
        max_length=100,
        choices=RefundReasonChoices,
        blank=True,
    )
    refund_reason_text = models.TextField(blank=True, max_length=1000)
    consent_given = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20,
        choices=RefundRequestStatus,
        default=RefundRequestStatus.PENDING,
    )

    def __str__(self):
        return f"RefundRequest for Order {self.order_id} by {self.user.email}"


class TaxRecord(TimestampedModel):
    """
    A tax charged on one item, as calculated.

    The amounts are stored as calculated, for auditing, alongside a link to the
    exact version of the TaxRate that was applied. An item can carry more than
    one tax (e.g. national and local), so these hang off the item rather than
    being fields on it.
    """

    tax_rate_version = models.ForeignKey(
        "reversion.Version",
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The version of the TaxRate applied.",
    )
    location_flag_version = models.ForeignKey(
        "reversion.Version",
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        help_text=(
            "The version of the LocationFlag whose rule decided the user is "
            "taxed, to show which rule was applied to them."
        ),
    )
    tax_rate_name = models.CharField(
        max_length=100, help_text="The name of the tax (e.g. VAT), as applied."
    )
    rate = models.DecimalField(
        max_digits=7,
        decimal_places=4,
        help_text="The percentage applied.",
    )
    taxable_amount = models.DecimalField(
        max_digits=20,
        decimal_places=5,
        help_text="The amount the tax was calculated on.",
    )
    tax_amount = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="The tax charged.",
    )
    calculated_on = models.DateTimeField(help_text="When the tax was calculated.")

    class Meta:
        abstract = True

    @classmethod
    def fields_from(cls, calculated: CalculatedTax) -> dict:
        """Return the field values for a calculated tax."""

        return {
            "tax_rate_version": calculated.tax_rate_version,
            "location_flag_version": calculated.location_flag_version,
            "tax_rate_name": calculated.tax_rate_name,
            "rate": calculated.rate,
            "taxable_amount": calculated.taxable_amount,
            "tax_amount": calculated.tax_amount,
            "calculated_on": now_in_utc(),
        }

    def __str__(self):
        return f"{self.tax_rate_name} {self.rate}%: {self.tax_amount}"


class BasketItemTax(TaxRecord):
    """A tax charged on a basket item."""

    basket_item = models.ForeignKey(
        BasketItem, on_delete=models.CASCADE, related_name="taxes"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["basket_item", "tax_rate_version"],
                name="unique_basketitemtax_item_version",
            )
        ]


class LineTax(TaxRecord):
    """A tax charged on an order line."""

    line = models.ForeignKey(Line, on_delete=models.CASCADE, related_name="taxes")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["line", "tax_rate_version"],
                name="unique_linetax_line_version",
            )
        ]
