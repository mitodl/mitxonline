"""
MITx Online API-ready views, migrated from Unified Ecommerce.
"""

import logging

import django_filters
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404
from django.shortcuts import redirect
from django.views import View
from django_filters import rest_framework as filters
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from mitol.common.utils import now_in_utc
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import ParseError
from rest_framework.generics import CreateAPIView, RetrieveAPIView
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet
from rest_framework_extensions.mixins import NestedViewSetMixin

from b2b.api import (
    apply_contract_discounts_to_basket,
    is_product_courserun,
    is_product_program,
)
from b2b.serializers.v0.manager import DetailErrorSerializer
from courses.models import (
    Course,
    CourseRun,
    PaidCourseRun,
    PaidProgram,
    Program,
    ProgramRun,
)
from courses.utils import is_uai_course_run, is_uai_program, is_xpro_course_run
from ecommerce.api import (
    add_product_to_basket,
    apply_discount_to_basket,
    assess_basket_tax_for_display,
    establish_basket,
    establish_basket_for_request,
    generate_checkout_payload,
    generate_discount_code,
    get_auto_apply_discounts_for_basket,
    lock_basket,
    quote_user_price,
    run_basket_post_update_hooks,
    run_basket_pre_update_hooks,
)
from ecommerce.constants import BASKET_UPDATE_ADD_ITEM, DiscountApplication
from ecommerce.dataclasses import BasketUpdate
from ecommerce.discount_sources import funds_fulfilled_redemption_exists
from ecommerce.exceptions import ProductBlockedError
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    Discount,
    DiscountProduct,
    DiscountRedemption,
    Line,
    Order,
    OrderStatus,
    Product,
    UserDiscount,
    b2b_order_exists,
)
from ecommerce.serializers import BulkDiscountSerializer
from ecommerce.serializers.v0 import (
    AddDiscountResponseSerializer,
    BasketItemSerializer,
    BasketWithProductSerializer,
    CheckoutErrorSerializer,
    CheckoutPayloadSerializer,
    DiscountProductSerializer,
    DiscountRedemptionSerializer,
    OrderHistorySerializer,
    OrderSerializer,
    OrderStatusSerializer,
    ProductFlexiblePriceSerializer,
    ProductSerializer,
    RefundRequestSerializer,
    UserDiscountMetaSerializer,
    UserDiscountSerializer,
    UserPricingProductSerializer,
    V0DiscountSerializer,
    requests,
)
from ecommerce.tasks import process_refund_request
from ecommerce.views.utils import AttachDiscountProductMixin
from flexiblepricing.models import FlexiblePriceTier
from flexiblepricing.serializers import FlexiblePriceTierSerializer
from hubspot_sync.task_helpers import sync_hubspot_cart_add

log = logging.getLogger(__name__)
User = get_user_model()


@extend_schema(
    description="Returns the basket items for the current user.",
    request=None,
    responses=BasketItemSerializer,
    parameters=[
        OpenApiParameter(
            name="parent_lookup_basket",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent basket",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the basket item",
            required=True,
        ),
    ],
)
class BasketItemViewSet(ModelViewSet):
    """ViewSet for handling BasketItem operations."""

    permission_classes = (IsAuthenticated,)
    serializer_class = BasketItemSerializer

    def get_queryset(self):
        """Return only basket items owned by this user."""
        if getattr(self, "swagger_fake_view", False):
            return BasketItem.objects.none()

        basket_id = self.kwargs.get("parent_lookup_basket", "")
        if not (basket_id.isascii() and basket_id.isdigit()):
            raise Http404

        # BasketItem has no Meta.ordering, so without this the row order is
        # whatever Postgres hands back - it varies between requests.
        return BasketItem.objects.filter(
            basket__user=self.request.user,
            basket__id=basket_id,
        ).order_by("id")

    def perform_update(self, serializer):
        """
        Save the update, running the basket hooks if it changes the item's product.

        Changing the product puts a different product in the basket, so the
        hooks see it as an addition. The basket itself can't be changed: it's
        read-only on the serializer, so an item can't be moved to another one.
        """

        item = serializer.instance
        product = serializer.validated_data.get("product")
        if product is None or product == item.product:
            serializer.save()
            return

        basket = item.basket
        run_basket_pre_update_hooks(
            self.request,
            basket,
            BasketUpdate(operation=BASKET_UPDATE_ADD_ITEM, product=product),
        )
        serializer.save()
        run_basket_post_update_hooks(
            self.request,
            basket,
            BasketUpdate(
                operation=BASKET_UPDATE_ADD_ITEM,
                product=product,
                basket_item=serializer.instance,
            ),
        )


@extend_schema_view(
    list=extend_schema(
        description=("Retrives the current user's baskets."),
        parameters=[],
    ),
    retrieve=extend_schema(
        description="Retrieve a basket for the current user.",
        parameters=[
            OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH),
        ],
    ),
)
class BasketViewSet(ReadOnlyModelViewSet):
    """API view set for Basket"""

    serializer_class = BasketWithProductSerializer
    permission_classes = (IsAuthenticated,)
    filter_backends = (filters.DjangoFilterBackend,)

    def get_queryset(self):
        """Return only baskets owned by this user."""

        if getattr(self, "swagger_fake_view", False):
            return Basket.objects.none()

        return Basket.objects.filter(user=self.request.user).all()

    def get_object(self):
        """Return the basket, taxed as the user is now."""

        basket = super().get_object()
        assess_basket_tax_for_display(self.request, basket)
        return basket

    def list(self, request, *args, **kwargs):
        """List the user's baskets, each taxed as the user is now."""

        queryset = self.filter_queryset(self.get_queryset())
        for basket in queryset:
            assess_basket_tax_for_display(request, basket)
        return super().list(request, *args, **kwargs)


_AddDiscountErrorSerializer = inline_serializer(
    name="AddDiscountError", fields={"error": serializers.CharField()}
)


@extend_schema(
    description=(
        "Creates or updates a basket for the current user, adding the discount "
        "if it's valid for the basket and prices some item at or below what the "
        "basket's current discount charges for it. `discount_result` says which happened: "
        "`applied`, or `not_better` when the basket keeps its current discount. "
        "`contract_code_kept` means a basket item is tied to a B2B contract and the "
        "basket keeps that contract's code, whatever the submitted code would "
        "charge. A code that doesn't exist and a code that isn't valid for the basket "
        "both get the same 404; a request without `discount_code` gets a 400."
    ),
    methods=["POST"],
    request=None,
    responses={
        200: AddDiscountResponseSerializer,
        400: _AddDiscountErrorSerializer,
        404: _AddDiscountErrorSerializer,
    },
    parameters=[
        OpenApiParameter(
            "discount_code", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True
        ),
    ],
)
@api_view(["POST"])
@permission_classes((IsAuthenticated,))
def add_discount_to_basket(request):
    """
    Add a discount to the basket for the currently logged in user.

    POST Args:
        discount_code (str): discount code to apply to the basket

    Returns:
        Response: HTTP response
    """
    discount_code = request.query_params.get("discount_code")
    if not discount_code:
        return Response(
            {"error": "discount_code is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # A real code that isn't valid for this basket gets the same response as
    # an unknown one, so this endpoint doesn't confirm that a single-use or
    # learner-tied code exists.
    not_found = Response(
        {"error": f"Discount '{discount_code}' not found"},
        status=status.HTTP_404_NOT_FOUND,
    )

    # The lock makes concurrent submissions compare against each other's
    # result, so a weaker code can't overwrite a stronger one, and keeps the
    # response's basket the one this request's result describes.
    with transaction.atomic():
        # Establish the basket before looking the code up, so an unknown code
        # and an invalid one both leave the learner with a basket.
        basket = establish_basket_for_request(request, for_update=True)
        try:
            discount = Discount.objects.get(discount_code=discount_code)
        except Discount.DoesNotExist:
            return not_found
        result = apply_discount_to_basket(basket, discount)
        if result == DiscountApplication.NOT_VALID:
            return not_found
        assess_basket_tax_for_display(request, basket)
        data = AddDiscountResponseSerializer(
            basket, context={"discount_result": result}
        ).data

    return Response(data, status=status.HTTP_200_OK)


def _create_basket_from_product(
    request, product_id: int, discount_code: str | None = None
):
    """
    Create a new basket item from a product for the currently logged in user. Reuse
    the existing basket object if it exists.

    If the checkout flag is set in the POST data, then this will create the
    basket, then immediately flip the user to the checkout interstitial (which
    then redirects to the payment gateway).

    If the discount code is provided, then it will be applied to the basket. If
    the discount isn't found or doesn't apply, then it will be ignored.

    Args:
        request (Request): The request object.
        product_id (int): Product ID
        discount_code (str): Discount code
    POST Args:
        quantity (int): quantity of the product to add to the basket (defaults to 1)
        checkout (bool): redirect to checkout interstitial (defaults to False)

    Returns:
        Response: HTTP response
    """
    quantity = request.data.get("quantity", 1)
    checkout = request.data.get("checkout", False)

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        return Response(
            {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
        )

    with transaction.atomic():
        basket = establish_basket_for_request(request, for_update=True)

        if not getattr(settings, "ENABLE_MULTIPLE_CART_ITEMS", False):
            basket.basket_items.all().delete()
            # Don't clear discounts here — the read→delete→reapply logic below
            # already preserves and re-checks them correctly.

        (_, created) = add_product_to_basket(
            request, basket, product, quantity=quantity
        )

        if request.user.is_authenticated:
            sync_hubspot_cart_add(
                request.user,
                product,
                is_uai=(
                    is_product_courserun(product)
                    and is_uai_course_run(product.purchasable_object)
                )
                or (
                    is_product_program(product)
                    and is_uai_program(product.purchasable_object)
                ),
                is_xpro=(
                    is_product_courserun(product)
                    and is_xpro_course_run(product.purchasable_object)
                ),
            )

            # Discounts (including auto-applied financial assistance) are only
            # ever computed against a real user, and shouldn't show up at all for
            # a logged-out cart - so this whole step is skipped for anonymous
            # baskets rather than run against a basket with no user to check.
            existing_basket_discounts = [
                bd.redeemed_discount for bd in basket.discounts.all()
            ]
            discounts_to_apply = [
                *existing_basket_discounts,
                *list(get_auto_apply_discounts_for_basket(basket.id).all()),
            ]

            # Clear the discounts that are in the basket - we retained whatever was
            # already applied above and will re-apply so the codes get re-checked. (So,
            # if a code has now expired, you don't get it anymore.)
            BasketDiscount.objects.filter(redeemed_basket=basket).delete()

            for discount in discounts_to_apply:
                apply_discount_to_basket(basket, discount, allow_finaid=True)

            # Order matters - apply the code supplied last so we can always attach a
            # better-value discount by hand if we want. (Also, turn off finaid flag here.)
            if discount_code:
                try:
                    supplied_discount = Discount.objects.get(
                        discount_code=discount_code
                    )
                    apply_discount_to_basket(basket, supplied_discount)
                except Discount.DoesNotExist:
                    pass

            # Contract pricing goes last - if it wins, the item gets tied to the
            # contract, and that only holds if nothing replaces its code after.
            apply_contract_discounts_to_basket(basket)

    basket.refresh_from_db()

    assess_basket_tax_for_display(request, basket)

    if checkout:
        return redirect(
            "checkout_interstitial_page"
            if request.user.is_authenticated
            else "checkout-anonymous"
        )

    return Response(
        BasketWithProductSerializer(basket).data,
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@extend_schema(
    description=(
        "Creates or updates a basket for the current user, adding the selected product."
    ),
    methods=["POST"],
    request=None,
    responses=BasketWithProductSerializer,
    parameters=[
        OpenApiParameter(
            "product_id", OpenApiTypes.INT, OpenApiParameter.PATH, required=True
        ),
    ],
)
@api_view(["POST"])
@permission_classes((AllowAny,))
def create_basket_from_product(request, product_id: int):
    """Run _create_basket_from_product."""

    return _create_basket_from_product(request, product_id)


@extend_schema(
    operation_id="create_basket_from_product_with_discount",
    description=(
        "Creates or updates a basket for the current user, "
        "adding the selected product and discount."
    ),
    methods=["POST"],
    request=None,
    responses=BasketWithProductSerializer,
    parameters=[
        OpenApiParameter(
            "product_id", OpenApiTypes.INT, OpenApiParameter.PATH, required=True
        ),
        OpenApiParameter(
            "discount_code", OpenApiTypes.STR, OpenApiParameter.PATH, required=True
        ),
    ],
)
@api_view(["POST"])
@permission_classes((IsAuthenticated,))
def create_basket_from_product_with_discount(
    request, product_id: int, discount_code: str | None = None
):
    """Run _create_basket_from_product with the discount code."""

    return _create_basket_from_product(request, product_id, discount_code)


@extend_schema(
    description=(
        "Creates or updates a basket for the current user, adding the selected product."
    ),
    methods=["POST"],
    responses=BasketWithProductSerializer,
    request=requests.CreateBasketWithProductsSerializer,
)
@api_view(["POST"])
@permission_classes((IsAuthenticated,))
def create_basket_with_products(request):
    """
    Create new basket items for the currently logged in user. Reuse the existing
    basket object if it exists. Optionally apply the supplied discount code.

    Eligible auto-apply and financial assistance discounts are applied whether
    or not a discount code is supplied.

    If the checkout flag is set in the POST data, then this will create the
    basket, then immediately flip the user to the checkout interstitial (which
    then redirects to the payment gateway).

    If any of the products aren't found, this will return a 404 error. A
    discount code that isn't found, isn't redeemable, or doesn't beat a
    discount already on the basket is dropped silently, and the basket is
    still updated.

    POST Args:
        product_ids (list[dict]): products to add to the basket, each
            ``{"product_id": int, "quantity": int}`` (required)
        checkout (bool): redirect to checkout interstitial (defaults to False)
        discount_code (str): discount code to apply to the basket (optional)

    Returns:
        Response: HTTP response
    """
    serializer = requests.CreateBasketWithProductsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    checkout = serializer.validated_data["checkout"]
    discount_code = serializer.validated_data["discount_code"]
    product_ids = serializer.validated_data["product_ids"]

    basket = establish_basket(request)

    requested_ids = {item["product_id"] for item in product_ids}
    # sync_hubspot_cart_add's arguments below read each product's
    # purchasable_object, a GenericForeignKey that no queryset loads without an
    # explicit prefetch_related.
    products_by_id = Product.objects.prefetch_related("purchasable_object").in_bulk(
        requested_ids
    )
    if len(products_by_id) != len(requested_ids):
        return Response(
            {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
        )
    products = [
        (products_by_id[item["product_id"]], item["quantity"]) for item in product_ids
    ]

    allow_multiple_items = getattr(settings, "ENABLE_MULTIPLE_CART_ITEMS", False)
    if not allow_multiple_items and len(products) > 1:
        return Response(
            {"error": "Multiple cart items are not enabled."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Clearing the basket and adding the products is one change: if a hook
    # refuses a product, the basket keeps what it had. Do it under the basket's
    # lock, so a concurrent change can't land in between, and so the discount
    # writes take the basket lock before the discount rows (see
    # apply_discount_to_basket).
    try:
        with transaction.atomic():
            lock_basket(basket)

            if not allow_multiple_items:
                basket.basket_items.all().delete()
                BasketDiscount.objects.filter(redeemed_basket=basket).delete()

            for product, quantity in products:
                add_product_to_basket(request, basket, product, quantity=quantity)

                sync_hubspot_cart_add(
                    request.user,
                    product,
                    is_uai=(
                        is_product_courserun(product)
                        and is_uai_course_run(product.purchasable_object)
                    )
                    or (
                        is_product_program(product)
                        and is_uai_program(product.purchasable_object)
                    ),
                    is_xpro=(
                        is_product_courserun(product)
                        and is_xpro_course_run(product.purchasable_object)
                    ),
                )

            auto_apply_discounts = get_auto_apply_discounts_for_basket(basket.id)
            for discount in auto_apply_discounts:
                apply_discount_to_basket(basket, discount, allow_finaid=True)

            if discount_code:
                try:
                    discount = Discount.objects.get(discount_code=discount_code)
                    apply_discount_to_basket(basket, discount)
                except Discount.DoesNotExist:
                    pass

            apply_contract_discounts_to_basket(basket)
    except ProductBlockedError:
        return Response(
            {"error": "Product blocked from purchasing.", "product": product.id},
            status=status.HTTP_451_UNAVAILABLE_FOR_LEGAL_REASONS,
        )

    basket.refresh_from_db()

    assess_basket_tax_for_display(request, basket)

    if checkout:
        return redirect("checkout_interstitial_page")

    return Response(
        BasketWithProductSerializer(basket).data,
        status=status.HTTP_200_OK,
    )


@extend_schema(
    description="Clears the basket for the current user.",
    methods=["DELETE"],
    request=None,
    responses={204: OpenApiResponse(description="Basket cleared successfully")},
)
@api_view(["DELETE"])
@permission_classes([AllowAny])
def clear_basket(request):
    """
    Clear the basket for the current user.

    Returns:
        Response: HTTP response
    """
    with transaction.atomic():
        basket = establish_basket_for_request(request, for_update=True)
        basket.delete()

    return Response(None, status=status.HTTP_204_NO_CONTENT)


@extend_schema(
    description=(
        "Creates a pending order from the user's basket and returns the payload "
        "necessary to start the payment process. A basket that costs nothing is "
        "fulfilled instead, and the response sets `no_checkout`."
    ),
    methods=["POST"],
    request=None,
    responses={
        200: CheckoutPayloadSerializer,
        400: OpenApiResponse(
            CheckoutErrorSerializer,
            description="The checkout was refused; `error` says why.",
        ),
        409: OpenApiResponse(
            CheckoutErrorSerializer,
            description=(
                "The order was cancelled while its payment page was being "
                "opened, by a newer checkout or by staff. Checking out again "
                "starts a new order."
            ),
        ),
        502: OpenApiResponse(
            CheckoutErrorSerializer,
            description=(
                "Stripe couldn't be reached to close an earlier payment page, "
                "so no new one was opened. Try again later."
            ),
        ),
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def checkout_basket(request):
    """
    Generate the data for checkout and return it.

    This gathers and converts the data in the current user's Basket, makes it
    into an Order, and returns the data to start the checkout process.
    """

    # Only MIT Learn calls this endpoint.
    payload = generate_checkout_payload(request, return_to_learn=True)
    if "error" not in payload:
        return Response(CheckoutPayloadSerializer(payload).data)

    if "checkout_unavailable" in payload:
        refusal_status = status.HTTP_502_BAD_GATEWAY
    elif "order_cancelled" in payload:
        refusal_status = status.HTTP_409_CONFLICT
    else:
        refusal_status = status.HTTP_400_BAD_REQUEST
    return Response(CheckoutErrorSerializer(payload).data, status=refusal_status)


class ProductsPagination(LimitOffsetPagination):
    """Sets a default limit for the product list API."""

    default_limit = 2


class AllProductViewSet(ModelViewSet):
    """This doesn't filter unenrollable products out, and adds name search for
    courseware object readable id. It's really for the staff dashboard.
    """

    serializer_class = ProductSerializer
    pagination_class = ProductsPagination
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        """Get the queryset for products, including run and program information."""
        name_search = self.request.query_params.get("search")

        if name_search is None:
            return Product.objects.all()

        matching_courserun_ids = CourseRun.objects.filter(
            courseware_id__icontains=name_search
        ).values_list("id", flat=True)

        matching_program_ids = Program.objects.filter(
            readable_id__icontains=name_search
        ).values_list("id", flat=True)

        return (
            Product.objects.filter(
                (
                    Q(object_id__in=matching_courserun_ids)
                    & Q(content_type__model="courserun")
                )
                | (
                    Q(object_id__in=matching_program_ids)
                    & Q(content_type__model="program")
                )
                | (Q(description__icontains=name_search))
            )
            .select_related("content_type")
            .prefetch_related("purchasable_object")
        )


class ProductViewSet(ReadOnlyModelViewSet):
    """List and view products within the system."""

    serializer_class = ProductSerializer
    pagination_class = ProductsPagination

    def get_queryset(self):
        """Get product queryset, with course and program information."""

        now = now_in_utc()

        unenrollable_courserun_ids = CourseRun.objects.filter(
            enrollment_end__lt=now
        ).values_list("id", flat=True)

        unenrollable_course_ids = (
            Course.objects.annotate(
                num_runs=Count(
                    "courseruns", filter=~Q(courseruns__in=unenrollable_courserun_ids)
                )
            )
            .filter(num_runs=0)
            .values_list("id", flat=True)
        )

        unenrollable_program_ids = (
            Program.objects.annotate(
                valid_runs=Count(
                    "programruns",
                    filter=Q(programruns__end_date__gt=now)
                    | Q(programruns__end_date=None),
                )
            )
            .filter(
                Q(programruns__isnull=True)
                | Q(valid_runs=0)
                | Q(all_requirements__course__in=unenrollable_course_ids)
            )
            .values_list("id", flat=True)
            .distinct()
        )

        unenrollable_programrun_ids = ProgramRun.objects.filter(
            Q(program__in=unenrollable_program_ids) | Q(end_date__lt=now)
        )

        return (
            Product.objects.exclude(
                (
                    Q(object_id__in=unenrollable_courserun_ids)
                    & Q(content_type__model="courserun")
                )
                | (
                    Q(object_id__in=unenrollable_programrun_ids)
                    & Q(content_type__model="programrun")
                )
            )
            .select_related("content_type")
            .prefetch_related("purchasable_object")
        )

    @extend_schema(
        operation_id="products_user_flexible_price_retrieve",
        description=(
            "Retrieve a product with user-specific flexible price information. "
            "Use `user_pricing` instead."
        ),
        deprecated=True,
        responses={
            200: ProductFlexiblePriceSerializer,
        },
    )
    @action(
        detail=True,
        methods=["get"],
        permission_classes=[],
        url_path="user_flexible_price",
    )
    def user_flexible_price(self, request, **kwargs):  # noqa: ARG002
        """Get product with user-specific flexible price information."""
        product = self.get_object()
        serializer = ProductFlexiblePriceSerializer(
            product, context={"request": request}
        )
        return Response(serializer.data)

    @extend_schema(
        operation_id="products_user_pricing_retrieve",
        description=(
            "The price this user pays for this product, computed the way "
            "checkout computes it (financial assistance, user-tied and "
            "automatic discounts, including paid-amount-off credit for a "
            "qualifying prior purchase). The response also carries "
            "product_flexible_price exactly as the deprecated "
            "user_flexible_price endpoint returns it, so a caller moves over "
            "field for field. Anonymous requests are a 403; an unknown or "
            "no-longer-purchasable product is a 404."
        ),
        responses={
            200: UserPricingProductSerializer,
            403: DetailErrorSerializer,
            404: DetailErrorSerializer,
        },
    )
    @action(
        detail=True,
        methods=["get"],
        permission_classes=[IsAuthenticated],
        url_path="user_pricing",
    )
    def user_pricing(self, request, **kwargs):  # noqa: ARG002
        """Quote the per-user price of a product."""
        product = self.get_object()
        serializer = UserPricingProductSerializer(
            product,
            context={
                "request": request,
                "quote": quote_user_price(product, request.user),
            },
        )
        return Response(serializer.data)


class DiscountFilterSet(django_filters.FilterSet):
    """Custom filtering for discounts."""

    q = django_filters.CharFilter(
        field_name="discount_code", label="q", lookup_expr="icontains"
    )
    is_redeemed = django_filters.ChoiceFilter(
        method="redeemed_filter", choices=(("yes", "yes"), ("no", "no"))
    )

    def redeemed_filter(self, qs, name, value):  # noqa: ARG002
        """Filter by discount redemption status."""

        qs = qs.annotate(num_redemptions=Count("order_redemptions"))

        if value == "yes":
            qs = qs.filter(num_redemptions__gt=0)
        elif value == "no":
            qs = qs.filter(num_redemptions=0)

        return qs

    class Meta:
        model = Discount
        fields = [
            "q",
            "redemption_type",
            "payment_type",
            "is_redeemed",
        ]


class DiscountViewSet(ModelViewSet):
    """API view set for Discounts"""

    queryset = Discount.objects.order_by("-created_on").all()
    serializer_class = V0DiscountSerializer
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination
    filter_backends = (django_filters.rest_framework.DjangoFilterBackend,)
    filterset_class = DiscountFilterSet

    # filters=False and pagination_class=None because the schema otherwise
    # inherits the viewset's filter and pagination query params, which this
    # POST action never reads.
    @extend_schema(
        request=BulkDiscountSerializer,
        responses={201: V0DiscountSerializer(many=True)},
        filters=False,
    )
    @action(
        url_name="create_batch",
        detail=False,
        methods=["post"],
        pagination_class=None,
    )
    def create_batch(self, request):
        """
        Create a batch of codes. This is used in the staff-dashboard.
        POST arguments are the same as in generate_discount_code - look there
        for details.
        """
        otherSerializer = BulkDiscountSerializer(data=request.data)

        if otherSerializer.is_valid():
            generated_codes = generate_discount_code(**otherSerializer.validated_data)

            discounts = V0DiscountSerializer(generated_codes, many=True)

            return Response(discounts.data, status=status.HTTP_201_CREATED)

        raise ParseError(f"Batch creation failed: {otherSerializer.errors}")  # noqa: EM102


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_discount",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent discount",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the discount product",
            required=True,
        ),
    ]
)
class NestedDiscountProductViewSet(
    AttachDiscountProductMixin, NestedViewSetMixin, ModelViewSet
):
    """API view set for Discounts"""

    serializer_class = DiscountProductSerializer
    queryset = DiscountProduct.objects.all()
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination

    def destroy(self, request, **kwargs):  # noqa: ARG002
        """Delete a linked product from a discount."""

        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])
        product = Product.objects.get(pk=kwargs["pk"])

        DiscountProduct.objects.filter(discount=discount, product=product).delete()

        return Response(
            DiscountProductSerializer(
                DiscountProduct.objects.filter(discount=discount).all(), many=True
            ).data
        )


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_redeemed_discount",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent discount",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the user discount",
            required=True,
        ),
    ]
)
class NestedDiscountRedemptionViewSet(NestedViewSetMixin, ModelViewSet):
    """API view set for Discount Redemptions"""

    serializer_class = DiscountRedemptionSerializer
    queryset = DiscountRedemption.objects.all()
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_discount",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent discount",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the user discount",
            required=True,
        ),
    ]
)
class NestedUserDiscountViewSet(NestedViewSetMixin, ModelViewSet):
    """
    API view set for User Discounts. This one is for use within a Discount.
    """

    serializer_class = UserDiscountMetaSerializer
    queryset = UserDiscount.objects.all()
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination

    def create(self, request, **kwargs):
        """Create an association between a user and a discount."""

        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])

        UserDiscount.objects.create(discount=discount, user_id=request.data["user"])

        return Response(
            UserDiscountMetaSerializer(
                UserDiscount.objects.filter(discount=discount).all(), many=True
            ).data,
            status=status.HTTP_201_CREATED,
        )

    def partial_update(self, request, **kwargs):
        """Partial update for a user discount."""

        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])

        (_, created) = UserDiscount.objects.get_or_create(
            discount=discount, user_id=request.data["user"]
        )

        return Response(
            UserDiscountMetaSerializer(
                UserDiscount.objects.filter(discount=discount).all(), many=True
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def destroy(self, request, **kwargs):  # noqa: ARG002
        """Delete a user discount."""

        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])
        user = User.objects.get(pk=kwargs["pk"])

        UserDiscount.objects.filter(discount=discount, user=user).delete()

        return Response(
            UserDiscountMetaSerializer(
                UserDiscount.objects.filter(discount=discount).all(), many=True
            ).data
        )


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_discount",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent discount",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the user discount",
            required=True,
        ),
    ]
)
class NestedDiscountTierViewSet(NestedViewSetMixin, ModelViewSet):
    """
    API view set for Flexible Pricing Tiers. This one is for use within a Discount.
    """

    serializer_class = FlexiblePriceTierSerializer
    queryset = FlexiblePriceTier.objects.all()
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_discount",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the parent discount",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the user discount",
            required=True,
        ),
    ]
)
class UserDiscountViewSet(ModelViewSet):
    """API view set for User Discounts. This one is for working with the set as a whole."""

    serializer_class = UserDiscountSerializer
    queryset = UserDiscount.objects.all()
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsAdminUser,)
    pagination_class = LimitOffsetPagination


class OrderHistoryPagination(LimitOffsetPagination):
    """
    Sets a default limit for the order history API.

    Without a default, DRF skips pagination when the caller omits `limit` and
    returns a bare list instead of the `{count, next, previous, results}` envelope
    the generated spec declares.
    """

    default_limit = 20


@extend_schema_view(
    list=extend_schema(
        description=("Retrives the current user's order history."),
        parameters=[],
    ),
    retrieve=extend_schema(
        description="Retrieve a historical order for the current user.",
        parameters=[
            OpenApiParameter("id", OpenApiTypes.INT, OpenApiParameter.PATH),
        ],
    ),
)
class OrderHistoryViewSet(ReadOnlyModelViewSet):
    """Viewset to retrieve a user's order history."""

    serializer_class = OrderHistorySerializer
    pagination_class = OrderHistoryPagination
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        """Return only the user's fulfilled or refunded orders."""
        return (
            Order.objects.filter(purchaser=self.request.user)
            .filter(state__in=[OrderStatus.FULFILLED, OrderStatus.REFUNDED])
            .select_related("purchaser")
            .prefetch_related(
                # select_related builds a separate purchaser instance per row,
                # so User.openedx_user (behind the serializer's `username`)
                # needs its own prefetch to stay off the per-row path.
                "purchaser__openedx_users",
                # `refund_requests` feeds Order.latest_refund_request.
                "refund_requests",
                # `product_version` is read by Line.product and
                # Line.item_description. `purchased_object` feeds
                # Order.purchased_runs, behind refund_deadline, and
                # Line.product hands it to the rebuilt product as its
                # `purchasable_object`, which the serializer walks into the
                # run's course. It is nested rather than a sibling
                # "lines__purchased_object" lookup, which is order-dependent:
                # declared ahead of this Prefetch it raises
                # "'lines' lookup was already seen with a different queryset".
                Prefetch(
                    "lines",
                    queryset=Line.objects.select_related(
                        "product_version"
                    ).prefetch_related(
                        # Read by LineSerializer's tax fields.
                        "taxes",
                        # all_objects: CourseRun.objects hides source runs, and
                        # a run bought before it was flagged as one still has
                        # to resolve, as Django's unfiltered default lookup
                        # for the other content types does.
                        GenericPrefetch(
                            "purchased_object",
                            [CourseRun.all_objects.select_related("course")],
                        ),
                    ),
                ),
            )
            # Read by Order.refund_status for every fulfilled row.
            .annotate(funds_fulfilled_redemption=funds_fulfilled_redemption_exists())
            # Read by Order.refund_status and the serializer for every row.
            .annotate(is_b2b_order=b2b_order_exists())
            .order_by("-created_on")
            .all()
        )


class OrderReceiptView(RetrieveAPIView):
    """Viewset to retrieve an order so it can be viewed as a receipt."""

    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        """Return only the user's orders"""
        return (
            Order.objects.filter(purchaser=self.request.user)
            # Read by the serializer's tax fields.
            .prefetch_related("lines__taxes")
            .all()
        )


class ReceiptByRunView(LoginRequiredMixin, View):
    """Redirects to the MIT Learn receipt for an order associated with a course run."""

    def get(self, request, run_id):
        """Look up the receipt for the given course run and redirect to it."""
        paid_run = (
            PaidCourseRun.objects.filter(
                user=request.user,
                course_run_id=run_id,
                order__state=OrderStatus.FULFILLED,
            )
            .order_by("-created_on")
            .first()
        )
        if paid_run is None:
            raise Http404
        return redirect(f"{settings.MIT_LEARN_BASE_URL}/receipt/{paid_run.order_id}")


class ReceiptByProgramView(LoginRequiredMixin, View):
    """Redirects to the MIT Learn receipt for an order associated with a program."""

    def get(self, request, program_id):
        """Look up the receipt for the given program and redirect to it."""
        paid_program = (
            PaidProgram.objects.filter(
                user=request.user,
                program_id=program_id,
                order__state=OrderStatus.FULFILLED,
            )
            .order_by("-created_on")
            .first()
        )
        if paid_program is None:
            raise Http404
        return redirect(
            f"{settings.MIT_LEARN_BASE_URL}/receipt/{paid_program.order_id}"
        )


@extend_schema(
    description=("Pollable interface to determine status of a particular order."),
    methods=["GET"],
    request=None,
    responses=OrderStatusSerializer,
    parameters=[
        OpenApiParameter(
            "order_id", OpenApiTypes.STR, OpenApiParameter.PATH, required=True
        ),
    ],
)
@api_view(["GET"])
@permission_classes(
    [
        IsAuthenticated,
    ]
)
def get_order_status(request, order_id: str):
    """
    Return the status of the specified order.

    This is to support payment processors that don't necessarily give us an
    immediate decision on order status - the frontend can poll this to see if
    the order has gone through or not.
    """

    order = Order.objects.filter(purchaser=request.user)

    if order_id.isnumeric():
        order = order.filter(pk=order_id)
    else:
        order = order.filter(reference_number=order_id)

    try:
        order = order.get()
    except Order.DoesNotExist:
        return Response({"state": "Not found."}, status=status.HTTP_404_NOT_FOUND)

    return Response(OrderStatusSerializer(order).data)


@extend_schema(
    description="Submit a refund request for a fulfilled order. Only the order's purchaser may submit a request, and B2B contract orders are excluded.",
    request=RefundRequestSerializer,
    responses={201: RefundRequestSerializer},
)
class RefundRequestView(CreateAPIView):
    """Accept and store a learner-submitted refund request, then notify customer service."""

    serializer_class = RefundRequestSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
        instance = serializer.save()
        process_refund_request.delay(instance.id)
