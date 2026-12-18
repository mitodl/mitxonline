"""Admin management for Ecommerce module"""

import logging
from functools import partial
from typing import Any

import reversion
from django.contrib import admin, messages
from django.contrib.admin.decorators import display
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode
from django.views.generic import TemplateView
from mitol.common.admin import TimestampedModelAdmin
from mitol.payment_gateway.constants import MITOL_PAYMENT_GATEWAY_STRIPE
from mitol.payment_gateway.models import (
    StripePaymentMethodType,
    StripeWebhookSecret,
    StripeWebhookSecretRoute,
)
from reversion.admin import VersionAdmin
from viewflow import fsm

from ecommerce.api import refund_order
from ecommerce.constants import REDEMPTION_TYPE_INTERNAL, STRIPE_REFUND_PENDING_MESSAGE
from ecommerce.discount_sources import fulfilled_redemptions_funded_by
from ecommerce.forms import AdminRefundOrderForm, StripePaymentMethodTypeAdminForm
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    BasketItemTax,
    CanceledOrder,
    Discount,
    DiscountProduct,
    DiscountRedemption,
    FulfilledOrder,
    Line,
    LineTax,
    Order,
    OrderFlow,
    OrderStatus,
    PendingOrder,
    Product,
    RefundedOrder,
    RefundRequest,
    StripeEventLog,
    TaxRate,
    Transaction,
    UserDiscount,
)
from ecommerce.tasks import expire_cancelled_stripe_checkout
from main.admin import ReadOnlyModelAdmin

log = logging.getLogger(__name__)


@admin.register(Transaction)
class TransactionAdmin(VersionAdmin):
    """Admin for Transaction"""

    model = Transaction
    list_display = (
        "id",
        "transaction_id",
        "order",
        "amount",
        "transaction_type",
        "created_on",
        "updated_on",
    )
    readonly_fields = (
        "transaction_id",
        "order",
        "amount",
        "data",
        "transaction_type",
        "reason",
        "created_on",
        "updated_on",
    )
    raw_id_fields = ("order",)

    def has_delete_permission(self, request, obj=None):  # noqa: ARG002
        return False


class YesNoAllListFilter(admin.SimpleListFilter):
    """
    Base for a list filter with "Yes" and "No" options; "All" applies no filter.

    Subclasses set title and parameter_name, and implement get_q to return the
    Q object that matches the "Yes" case. "No" excludes those rows.
    """

    def lookups(self, request, model_admin):  # noqa: ARG002
        """Return the Yes/No options; Django adds "All" itself."""
        return (("yes", "Yes"), ("no", "No"))

    def get_q(self):
        """Return the Q object matching the "Yes" case."""
        raise NotImplementedError

    def queryset(self, request, queryset):  # noqa: ARG002
        """Filter the queryset by the selected option."""
        if self.value() == "yes":
            return queryset.filter(self.get_q())
        if self.value() == "no":
            return queryset.exclude(self.get_q())
        return queryset


class ZeroValueProductFilter(YesNoAllListFilter):
    """Filter products by whether their price is zero."""

    title = "zero value"
    parameter_name = "zero_value"

    def get_q(self):
        return Q(price=0)


class B2BProductFilter(YesNoAllListFilter):
    """
    Filter products by whether their purchasable object is B2B only.

    Products have no B2B flag of their own; course runs and programs do.
    """

    title = "B2B"
    parameter_name = "b2b"

    def get_q(self):
        return Q(courserunproducts__b2b_only=True) | Q(programs__b2b_only=True)


@admin.register(Product)
class ProductAdmin(VersionAdmin):
    """Admin for Product"""

    model = Product
    search_fields = (
        "description",
        "courserunproducts__title",
        "programruns__program__title",
        "courserunproducts__courseware_id",
        "programruns__program__readable_id",
    )
    list_display = (
        "id",
        "content_object",
        "description",
        "price",
        "is_active",
        "checkout_link",
    )
    list_filter = (
        "content_type",
        "is_active",
        ZeroValueProductFilter,
        B2BProductFilter,
    )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        product = Product.all_objects.get(id=object_id)
        extra_context = {"subtitle": self.content_object(product)}
        return super(ProductAdmin, self).change_view(  # noqa: UP008
            request, object_id, form_url, extra_context
        )

    def content_object(self, obj):
        """Return the content object details"""
        return str(obj.purchasable_object)

    @display(description="Checkout")
    def checkout_link(self, obj):
        """
        Link to checkout for the product, opened in a new tab.

        The link goes to the same URL as the storefront's Enroll buttons
        (CheckoutProductView), so it behaves the same way for the staff user
        who clicks it:
        - It replaces the cart: the basket's items and discounts are removed
          before the product is added, whatever ENABLE_MULTIPLE_CART_ITEMS says.
        - For a course run product, if the user holds a paid verified
          enrollment in a program the run's course belongs to, it enrolls them
          in the run and redirects to the dashboard instead of the cart.

        Inactive products get no link: the cart view empties the basket and
        then skips inactive products, so the link would only clear the cart.
        """
        if not obj.is_active:
            return self.get_empty_value_display()
        return format_html(
            '<a href="{}?{}" target="_blank" rel="noopener">Checkout</a>',
            reverse("checkout-product"),
            urlencode({"product_id": obj.id}),
        )

    def get_queryset(self, request):  # noqa: ARG002
        """
        Return the all objects for the Product Admin
        """
        return self.model.all_objects.get_queryset().prefetch_related(
            "purchasable_object"
        )

    def save_model(self, request, obj, form, change):
        """Ensure Product saves via admin always produce a reversion entry."""
        with reversion.create_revision():
            super().save_model(request, obj, form, change)
            reversion.set_user(request.user)

    def delete_model(self, request, obj):
        """Soft-delete the model."""

        with reversion.create_revision():
            obj.is_active = False
            obj.save()
            reversion.set_user(request.user)

    def delete_queryset(self, request, queryset):
        """Soft-delete using the queryset."""

        with reversion.create_revision():
            for item in queryset:
                item.is_active = False
                item.save()

            reversion.set_user(request.user)


@admin.register(TaxRate)
class TaxRateAdmin(VersionAdmin):
    """Admin for TaxRate"""

    model = TaxRate
    list_display = (
        "id",
        "is_active",
        "country_code",
        "subdivision_1_code",
        "subdivision_2_code",
        "tax_rate",
        "tax_rate_name",
    )
    list_filter = ("is_active", "country_code")
    search_fields = ("country_code", "tax_rate_name")

    def get_queryset(self, request):  # noqa: ARG002
        """Use the all_objects manager, so we can see deleted rates."""

        return self.model.all_objects.get_queryset()

    def delete_queryset(self, request, queryset):
        """
        Delete each rate on its own, so each deletion is versioned.

        A queryset delete is a bulk update, which records no versions.
        """

        # Already-deleted rates are skipped, so their deletion time is kept.
        for tax_rate in queryset.filter(is_active=True):
            with reversion.create_revision():
                tax_rate.delete()
                reversion.set_user(request.user)

    def delete_model(self, request: HttpRequest, obj: Any) -> None:
        """
        Delete the model and record a revision for that op correctly.

        Skip deletion if the object is already deleted. If the object is deleted,
        then ensure the user is set on the revision.
        """

        prior_version = self.get_queryset(request).filter(pk=obj.id)
        if not prior_version.exists() or not prior_version.get().is_active:
            return

        with reversion.create_revision():
            obj.delete()
            reversion.set_user(request.user)


@admin.register(Basket)
class BasketAdmin(VersionAdmin):
    """Admin for Basket"""

    model = Basket
    search_fields = ["user__email", "user__username"]
    list_display = ["id", "user", "location_country_code", "location_source"]
    list_filter = ["location_source"]
    raw_id_fields = ("user",)
    readonly_fields = Basket.LOCATION_FIELDS


@admin.register(BasketItem)
class BasketItemAdmin(VersionAdmin):
    """Admin for BasketItem"""

    model = BasketItem
    search_fields = ["product__description", "product__price"]
    list_display = ["id", "product", "quantity"]
    raw_id_fields = ("basket", "product")


@admin.register(Discount)
class DiscountAdmin(admin.ModelAdmin):
    model = Discount
    exclude = ["is_program_discount"]
    raw_id_fields = ["b2b_contract"]
    search_fields = ["discount_type", "redemption_type", "discount_code"]
    list_display = [
        "id",
        "discount_code",
        "discount_type",
        "amount",
        "redemption_type",
        "payment_type",
    ]
    list_filter = ["discount_type", "redemption_type", "payment_type"]

    def get_readonly_fields(self, request, obj=None):  # noqa: ARG002
        # An internal discount's code is visible on receipts, so any other
        # redemption type would make that code live. DiscountShapeMixin refuses
        # the same change over the API.
        if obj is not None and obj.redemption_type == REDEMPTION_TYPE_INTERNAL:
            return ("redemption_type",)
        return ()


@admin.register(DiscountProduct)
class DiscountProductAdmin(admin.ModelAdmin):
    model = DiscountProduct
    search_fields = [
        "discount__discount_type",
        "discount__redemption_type",
        "discount__discount_code",
        "product__description",
        "product__price",
    ]
    list_display = ["id", "discount", "product"]
    list_filter = ["product"]
    raw_id_fields = ("discount", "product")


@admin.register(UserDiscount)
class UserDiscountAdmin(admin.ModelAdmin):
    model = UserDiscount
    search_fields = [
        "discount__discount_type",
        "discount__redemption_type",
        "user__name",
        "user__email",
        "user__username",
    ]
    list_display = ["id", "discount", "user"]
    raw_id_fields = ("discount", "user")


@admin.register(DiscountRedemption)
class DiscountRedemptionAdmin(admin.ModelAdmin):
    model = DiscountRedemption
    search_fields = [
        "redeemed_discount__discount_code",
        "redeemed_by__email",
        "redeemed_by__username",
        "redeemed_order__reference_number",
    ]
    list_display = [
        "id",
        "redemption_date",
        "redeemed_discount",
        "redeemed_by",
        "redeemed_order",
    ]
    readonly_fields = (
        "redemption_date",
        "redeemed_discount",
        "redeemed_by",
        "redeemed_order",
        "source_line",
    )


@admin.register(BasketDiscount)
class BasketDiscountAdmin(admin.ModelAdmin):
    model = BasketDiscount
    list_display = ["id", "redeemed_basket", "redeemed_discount"]
    raw_id_fields = ("redeemed_basket", "redeemed_discount", "redeemed_by")


class OrderLineInline(admin.TabularInline):
    """Inline editor for lines"""

    model = Line
    readonly_fields = [
        "unit_price",
        "total_price",
        "discounted_price",
        "discounted_unit_price",
    ]
    min_num = 1
    extra = 0


class OrderDiscountInline(admin.TabularInline):
    """Inline editor for DiscountRedemptions in an Order"""

    model = DiscountRedemption
    readonly_fields = [
        "redemption_date",
        "redeemed_by",
        "redeemed_discount",
        "source_line",
    ]
    min_num = 0
    extra = 0


class OrderTransactionInline(admin.TabularInline):
    """Inline editor for transactions for an Order"""

    def has_add_permission(self, request, obj=None):  # noqa: ARG002
        return False

    model = Transaction
    readonly_fields = ["order", "amount", "data"]
    min_num = 0
    extra = 0
    can_delete = False
    can_add = False


class BaseOrderAdmin(TimestampedModelAdmin):
    """Base admin for Order"""

    include_timestamps_in_list = True
    search_fields = [
        "id",
        "purchaser__email",
        "purchaser__username",
        "reference_number",
    ]
    list_display = [
        "id",
        "state",
        "gateway_type",
        "get_purchaser",
        "total_price_paid",
        "location_country_code",
    ]
    list_fields = ["state"]
    list_filter = ["state", "location_source"]
    inlines = [OrderLineInline, OrderDiscountInline, OrderTransactionInline]
    readonly_fields = ["reference_number", *Order.LOCATION_FIELDS]

    def has_change_permission(self, request, obj=None):  # noqa: ARG002
        return False

    @display(description="Purchaser")
    def get_purchaser(self, obj: Order):
        return f"{obj.purchaser.name} ({obj.purchaser.email})"

    def get_queryset(self, request):
        """Filter only to pending orders"""
        return (
            super()
            .get_queryset(request)
            .prefetch_related("purchaser", "lines__product_version")
        )


class FlowOrderAdmin(fsm.FlowAdminMixin, BaseOrderAdmin):
    """Order admin with viewflow FSM state-transition controls.

    Deliberately not used for the generic Order admin: the only transition it
    would surface there is `refund`, which is post-gateway bookkeeping and blows
    up when triggered directly from a button.
    """

    flow_state = OrderFlow.state

    def get_object_flow(self, request, obj):
        return OrderFlow(obj, user=request.user)


@admin.register(Order)
class OrderAdmin(BaseOrderAdmin):
    """Admin for Order"""

    list_display = [
        "id",
        "state",
        "gateway_type",
        "purchaser",
        "total_price_paid",
        "reference_number",
        "location_country_code",
    ]
    model = Order


@admin.register(PendingOrder)
class PendingOrderAdmin(FlowOrderAdmin):
    """Admin for PendingOrder"""

    model = PendingOrder

    def get_queryset(self, request):
        """Filter only to pending orders"""
        return super().get_queryset(request).filter(state=OrderStatus.PENDING)

    def transition_view(self, request, object_id, slug):
        """
        Expire the Stripe session of an order staff cancel, as cancelling the
        order alone leaves its payment page payable.
        """

        response = super().transition_view(request, object_id, slug)

        canceled_order = Order.objects.filter(
            pk=object_id,
            state=OrderStatus.CANCELED,
            gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        ).first()

        if slug == "cancel" and request.method == "POST" and canceled_order:
            transaction.on_commit(
                partial(expire_cancelled_stripe_checkout.delay, canceled_order.id)
            )

        return response


@admin.register(CanceledOrder)
class CanceledOrderAdmin(BaseOrderAdmin):
    """Admin for CanceledOrder

    Not a FlowOrderAdmin: a canceled order's state can't be altered further.
    """

    model = CanceledOrder

    def get_queryset(self, request):
        """Filter only to canceled orders"""
        return super().get_queryset(request).filter(state=OrderStatus.CANCELED)


@admin.register(FulfilledOrder)
class FulfilledOrderAdmin(BaseOrderAdmin):
    """Admin for FulfilledOrder"""

    model = FulfilledOrder

    def get_queryset(self, request):
        """Filter only to fulfilled orders"""
        return super().get_queryset(request).filter(state=OrderStatus.FULFILLED)


@admin.register(RefundRequest)
class RefundRequestAdmin(TimestampedModelAdmin):
    """Admin for learner-submitted refund requests. Status is editable; all other fields are read-only."""

    model = RefundRequest
    list_display = (
        "id",
        "user",
        "order",
        "refund_reason",
        "status",
        "consent_given",
        "created_on",
    )
    list_filter = ("status", "refund_reason")
    search_fields = ("user__email", "order__reference_number")
    readonly_fields = (
        "order",
        "user",
        "refund_reason",
        "refund_reason_text",
        "consent_given",
        "created_on",
        "updated_on",
    )

    def has_add_permission(self, _request):
        return False

    def has_delete_permission(self, _request, _obj=None):
        return False


@admin.register(RefundedOrder)
class RefundedOrderAdmin(FlowOrderAdmin):
    """Admin for RefundedOrder"""

    model = RefundedOrder

    def get_queryset(self, request):
        """Filter only to refunded orders"""
        return super().get_queryset(request).filter(state=OrderStatus.REFUNDED)


def _used_source_redemptions(order):
    """Paid-amount-off credits a line of this order funded, which a refund leaves in place."""
    return fulfilled_redemptions_funded_by(order)


class AdminRefundOrderView(LoginRequiredMixin, PermissionRequiredMixin, TemplateView):
    template_name = "refund_order_confirm.html"
    permission_required = "is_superuser"

    def post(self, request):  # noqa: PLR0911
        try:
            refund_form = AdminRefundOrderForm(request.POST)
            order = FulfilledOrder.objects.get(pk=request.POST["order"])

            if refund_form.is_valid():
                should_unenroll = refund_form.cleaned_data.get(
                    "perform_unenrolls", False
                )
                refund_reason = refund_form.cleaned_data.get("refund_reason")
                refund_amount = refund_form.cleaned_data.get("refund_amount")

                # Refund through the order's payment gateway with the provided
                # reason and amount
                try:
                    refund_api_success, refund_message = refund_order(
                        order_id=order.id,
                        refund_amount=refund_amount,
                        refund_reason=refund_reason,
                        unenroll=should_unenroll,
                    )
                except Exception as ex:
                    log.exception(
                        "Unexpected error while refunding order %s",
                        order.reference_number,
                    )
                    messages.error(
                        request,
                        f"Order {order.reference_number} refund failed with an unexpected error: {ex}",
                    )
                    return HttpResponseRedirect(
                        reverse(
                            "admin:ecommerce_fulfilledorder_change", args=(order.id,)
                        )
                    )

                if not refund_api_success:
                    messages.error(
                        request,
                        f"Order {order.reference_number} refund failed. {refund_message}".strip(),
                    )
                    return HttpResponseRedirect(
                        reverse(
                            "admin:ecommerce_fulfilledorder_change", args=(order.id,)
                        )
                    )

                if refund_message == STRIPE_REFUND_PENDING_MESSAGE:
                    # Stripe hasn't finished the refund, so the order isn't
                    # refunded yet. The webhook records it and unenrolls.
                    messages.success(
                        request,
                        f"Order {order.reference_number} refund was submitted and is waiting on Stripe. "
                        "The order will be updated when Stripe confirms the refund.",
                    )
                    return HttpResponseRedirect(
                        reverse(
                            "admin:ecommerce_fulfilledorder_change", args=(order.id,)
                        )
                    )

                if should_unenroll:
                    messages.success(
                        request,
                        f"Order {order.reference_number} refunded and unenrollment is in progress.",
                    )
                else:
                    messages.success(
                        request, f"Order {order.reference_number} refunded."
                    )

                return HttpResponseRedirect(
                    reverse("admin:ecommerce_refundedorder_change", args=(order.id,))
                )

            errors = []
            error_messages = {}

            for refund_error in refund_form.errors:
                errors.append(refund_error)
                error_messages[refund_error] = refund_form.errors[refund_error]

            return render(
                request,
                self.template_name,
                {
                    "refund_form": refund_form,
                    "order": order,
                    "form_valid": refund_form.is_valid(),
                    "errors": errors,
                    "error_messages": error_messages,
                    "used_source_redemptions": _used_source_redemptions(order),
                },
            )
        except NotImplementedError:
            messages.error(request, f"Order {request.POST['order']} can't be refunded.")
            return HttpResponseRedirect(
                reverse("admin:ecommerce_refundedorder_changelist")
            )
        except ObjectDoesNotExist:
            messages.error(
                request,
                f"Order {request.POST['order']} could not be found - is it Fulfilled?",
            )
            return HttpResponseRedirect(
                reverse("admin:ecommerce_fulfilledorder_changelist")
            )

    def get(self, request):
        try:
            order = FulfilledOrder.objects.get(pk=request.GET["order"])
            if order.state != OrderStatus.FULFILLED:
                raise ObjectDoesNotExist()  # noqa: RSE102, TRY301
        except ObjectDoesNotExist:
            messages.error(
                request,
                f"Order {request.GET['order']} could not be found - is it Fulfilled?",
            )
            return HttpResponseRedirect(
                reverse("admin:ecommerce_fulfilledorder_changelist")
            )

        refund_form = AdminRefundOrderForm(
            initial={
                "_selected_action": order.id,
                "refund_amount": order.total_price_paid,
            }
        )

        return render(
            request,
            self.template_name,
            {
                "refund_form": refund_form,
                "order": order,
                "form_valid": True,
                "errors": {},
                "used_source_redemptions": _used_source_redemptions(order),
            },
        )


class StripeEventTypeNamespaceFilter(admin.SimpleListFilter):
    """Filter by Stripe event "namespace"."""

    title = "event namespace"
    parameter_name = "event_namespace"

    def lookups(self, request, model_admin):  # noqa: ARG002
        """Return the list of namespaces. This is the first dot of the type."""

        type_qs = (
            StripeEventLog.objects.order_by("event_type")
            .only("event_type")
            .values_list("event_type", flat=True)
        )

        namespaces = []

        for eventtype in type_qs.all():
            names = eventtype.split(".")
            namespaces.append((names[0], names[0])) if (
                names[0],
                names[0],
            ) not in namespaces else None

        return namespaces

    def queryset(self, request, queryset):  # noqa: ARG002
        """Return the queryset filtered by the specified type."""

        if self.value():
            queryset = queryset.filter(event_type__startswith=self.value())

        return queryset


class TaxRecordAdmin(ReadOnlyModelAdmin):
    """Read-only admin for tax records: they're written by the tax calculation."""

    list_display = (
        "id",
        "tax_rate_name",
        "rate",
        "taxable_amount",
        "tax_amount",
        "calculated_on",
    )
    list_filter = ("tax_rate_name",)


@admin.register(BasketItemTax)
class BasketItemTaxAdmin(TaxRecordAdmin):
    """Admin for BasketItemTax"""

    model = BasketItemTax
    list_display = ("basket_item", *TaxRecordAdmin.list_display)
    raw_id_fields = ("basket_item", "tax_rate_version")


@admin.register(LineTax)
class LineTaxAdmin(TaxRecordAdmin):
    """Admin for LineTax"""

    model = LineTax
    list_display = ("line", *TaxRecordAdmin.list_display)
    search_fields = ("line__order__reference_number",)
    raw_id_fields = ("line", "tax_rate_version")


@admin.register(StripeEventLog)
class StripeEventLogAdmin(ReadOnlyModelAdmin):
    """Admin for StripeEventLog"""

    model = StripeEventLog
    list_display = [
        "created_on",
        "event_id",
        "event_type",
        "related_order__reference_number",
        "related_order__purchaser__email",
    ]
    list_filter = [
        StripeEventTypeNamespaceFilter,
        "event_type",
    ]


class StripeWebhookSecretRouteInline(admin.TabularInline):
    """Inline for the routes for the webhook secret"""

    model = StripeWebhookSecretRoute


@admin.register(StripeWebhookSecret)
class StripeWebhookSecretAdmin(admin.ModelAdmin):
    """Admin for the Stripe Webhook Secrets model from payment_gateway."""

    model = StripeWebhookSecret
    list_display = [
        "secret_name",
        "is_active",
    ]
    list_filter = [
        "is_active",
    ]
    inlines = [
        StripeWebhookSecretRouteInline,
    ]

    def get_queryset(self, request):  # noqa: ARG002
        """Return the all_objects manager."""

        return StripeWebhookSecret.all_objects


@admin.register(StripePaymentMethodType)
class StripePaymentMethodTypeAdmin(admin.ModelAdmin):
    """Admin for the StripePaymentMethodType model from payment_gateway."""

    model = StripePaymentMethodType
    form = StripePaymentMethodTypeAdminForm
    list_display = [
        "name",
        "gateway",
        "is_default",
        "display_stripe_type",
        "display_stripe_id",
        "problems",
    ]
    list_filter = [
        "is_default",
    ]

    @staticmethod
    def _gateway_data(obj):
        """
        Return the gateway data, or an empty dict if it isn't a JSON object.

        The model's stripe_type/stripe_id properties raise TypeError on
        non-object data, which would take down the whole changelist.
        """

        return obj.gateway_data if isinstance(obj.gateway_data, dict) else {}

    @admin.display(description="Stripe type")
    def display_stripe_type(self, obj):
        """Return the Stripe type without failing on bad gateway data."""

        return self._gateway_data(obj).get("type") or "-"

    @admin.display(description="Stripe ID")
    def display_stripe_id(self, obj):
        """Return the Stripe ID without failing on bad gateway data."""

        return self._gateway_data(obj).get("id") or "-"

    @admin.display(description="Problems")
    def problems(self, obj):
        """Flag rows whose gateway data checkout would skip."""

        return " ".join(obj.get_validation_errors()) or "-"
