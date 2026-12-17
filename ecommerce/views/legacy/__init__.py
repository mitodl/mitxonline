"""
MITxOnline ecommerce views
"""

import logging
from distutils.util import strtobool  # noqa: F401
from urllib.parse import urlencode

import django_filters
from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Count, Q
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import RedirectView, TemplateView, View
from drf_spectacular.utils import OpenApiParameter, extend_schema
from mitol.common.utils import now_in_utc
from mitol.olposthog.features import is_enabled as is_posthog_enabled
from mitol.payment_gateway.api import PaymentGateway
from mitol.payment_gateway.constants import MITOL_PAYMENT_GATEWAY_STRIPE
from rest_framework import mixins, serializers, status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import ParseError
from rest_framework.generics import ListCreateAPIView, RetrieveAPIView
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import (
    GenericViewSet,
    ModelViewSet,
    ReadOnlyModelViewSet,
    ViewSet,
)
from rest_framework_extensions.mixins import NestedViewSetMixin

from b2b.api import is_product_courserun, is_product_program
from compliance.exceptions import ExportComplianceError
from courses.constants import PROGRAM_ENROLLMENT_UPGRADE_MODE
from courses.exceptions import CountryBlockedError
from courses.models import (
    Course,
    CourseRun,
    CourseRunEnrollment,
    PaidProgram,
    Program,
    ProgramEnrollment,
    ProgramRun,
)
from courses.utils import is_uai_course_run, is_uai_program, is_xpro_course_run
from ecommerce import api
from ecommerce.constants import (
    CHECKOUT_RETURN_LEARN,
    CHECKOUT_RETURN_PARAM,
    LEARN_API_MITXONLINE_PATH_PREFIX,
    PAYMENT_TYPE_FINANCIAL_ASSISTANCE,
)
from ecommerce.discounts import DiscountType
from ecommerce.exceptions import (
    VerifiedProgramCourseNotInProgramError,
    VerifiedProgramInvalidBasketError,
    VerifiedProgramInvalidOrderError,
    VerifiedProgramNoEnrollmentError,
    VerifiedProgramNoProductError,
)
from ecommerce.models import (
    Basket,
    BasketDiscount,
    BasketItem,
    Discount,
    DiscountProduct,
    DiscountRedemption,
    Order,
    OrderStatus,
    Product,
    UserDiscount,
)
from ecommerce.serializers import (
    BasketDiscountSerializer,
    BasketItemSerializer,
    BasketSerializer,
    BasketWithProductSerializer,
    BulkDiscountSerializer,
    DiscountProductSerializer,
    DiscountRedemptionSerializer,
    DiscountSerializer,
    OrderHistorySerializer,
    OrderSerializer,
    ProductSerializer,
    UserDiscountMetaSerializer,
    UserDiscountSerializer,
)
from ecommerce.tasks import expire_cancelled_stripe_checkout
from ecommerce.views.utils import AddBasketItemMixin, AttachDiscountProductMixin
from flexiblepricing.api import determine_courseware_flexible_price_discount
from flexiblepricing.models import FlexiblePriceTier
from flexiblepricing.serializers import FlexiblePriceTierSerializer
from hubspot_sync.task_helpers import sync_hubspot_cart_add
from main import features
from main.constants import (
    USER_MSG_TYPE_BASKET_EMPTY,
    USER_MSG_TYPE_COURSE_NON_UPGRADABLE,
    USER_MSG_TYPE_DISCOUNT_INVALID,
    USER_MSG_TYPE_ENROLL_BLOCKED,
    USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
    USER_MSG_TYPE_ENROLL_DUPLICATED,
    USER_MSG_TYPE_ENROLL_FAILED,
    USER_MSG_TYPE_LOCATION_CHANGED,
    USER_MSG_TYPE_PAYMENT_CANCELLED,
    USER_MSG_TYPE_PAYMENT_DECLINED,
    USER_MSG_TYPE_PAYMENT_ERROR,
    USER_MSG_TYPE_PAYMENT_ERROR_UNKNOWN,
    USER_MSG_TYPE_PROFILE_INCOMPLETE,
)
from main.utils import redirect_with_user_message
from main.views import RefinePagination
from openedx.constants import EDX_ENROLLMENT_VERIFIED_MODE
from users.models import User

log = logging.getLogger(__name__)


def _learn_dashboard_redirect(order, order_status=OrderStatus.FULFILLED):
    """Build an HttpResponseRedirect to the Learn dashboard with order info."""
    return HttpResponseRedirect(
        f"{settings.MIT_LEARN_DASHBOARD_URL}?order_status={order_status}&order_id={order.id}"
    )


def _is_learn_checkout_return(request):
    """Whether Stripe returned the learner from a checkout in Learn's cart."""
    return request.GET.get(CHECKOUT_RETURN_PARAM) == CHECKOUT_RETURN_LEARN


def _learn_login_redirect(request):
    """
    Send a logged-out learner returning from a Learn-cart checkout to log in on
    Learn, then back to this page.

    These returns come through Learn's API host, whose gateway serves this app
    under a path prefix it strips before Django sees the request. This app's
    own login builds `next` from the path it sees, so it would send the learner
    back outside this app. Learn's login redirects to a relative `next` on its
    API host, so `next` is this page's path with the prefix put back.
    """
    learn_api_base_url = settings.MIT_LEARN_API_BASE_URL.rstrip("/")
    next_path = f"{LEARN_API_MITXONLINE_PATH_PREFIX}{request.get_full_path()}"
    return HttpResponseRedirect(
        f"{learn_api_base_url}/login?{urlencode({'next': next_path})}"
    )


class ProductsPagination(RefinePagination):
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
    serializer_class = ProductSerializer
    pagination_class = ProductsPagination

    def get_queryset(self):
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
    parameters=[
        OpenApiParameter(
            name="username",
            type=str,
            location=OpenApiParameter.PATH,
            description="Username of the basket owner",
            required=True,
        )
    ]
)
class BasketViewSet(
    NestedViewSetMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, GenericViewSet
):
    """API view set for Basket"""

    serializer_class = BasketSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = "user__username"
    lookup_url_kwarg = "username"

    def get_object(self, username=None):  # noqa: ARG002
        basket, _ = Basket.objects.get_or_create(user=self.request.user)
        return basket

    def get_queryset(self):
        return Basket.objects.filter(user=self.request.user).all()


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_basket",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the basket",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the basket item",
            required=True,
        ),
    ]
)
class BasketItemViewSet(
    NestedViewSetMixin,
    AddBasketItemMixin,
    ListCreateAPIView,
    mixins.DestroyModelMixin,
    GenericViewSet,
):
    """API view set for BasketItem"""

    serializer_class = BasketItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        """Return just basket items owned by the user."""

        return BasketItem.objects.filter(basket__user=self.request.user)

    def create(self, request, *args, **kwargs):  # noqa: ARG002
        """Create a basket item, ensuring the item/basket is owned by the current user."""

        basket = api.establish_basket_for_request(request)
        product_id = request.data.get("product")
        serializer = self.get_serializer(
            data={"product": product_id, "basket": basket.id}
        )
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="parent_lookup_basket",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the basket",
            required=True,
        ),
        OpenApiParameter(
            name="id",
            type=int,
            location=OpenApiParameter.PATH,
            description="ID of the basket discount",
            required=True,
        ),
    ]
)
class BasketDiscountViewSet(ReadOnlyModelViewSet):
    """Applied basket discounts"""

    serializer_class = BasketDiscountSerializer

    def get_queryset(self):
        return BasketDiscount.objects.filter(redeemed_basket__user=self.request.user)


class DiscountFilterSet(django_filters.FilterSet):
    q = django_filters.CharFilter(
        field_name="discount_code", label="q", lookup_expr="icontains"
    )
    is_redeemed = django_filters.ChoiceFilter(
        method="redeemed_filter", choices=(("yes", "yes"), ("no", "no"))
    )

    def redeemed_filter(self, qs, name, value):  # noqa: ARG002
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
    serializer_class = DiscountSerializer
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination
    filter_backends = (django_filters.rest_framework.DjangoFilterBackend,)
    filterset_class = DiscountFilterSet

    @action(url_name="create_batch", detail=False, methods=["post"])
    def create_batch(self, request):
        """
        Create a batch of codes. This is used in the staff-dashboard.
        POST arguments are the same as in generate_discount_code - look there
        for details.
        """
        otherSerializer = BulkDiscountSerializer(data=request.data)

        if otherSerializer.is_valid():
            generated_codes = api.generate_discount_code(
                **otherSerializer.validated_data
            )

            discounts = DiscountSerializer(generated_codes, many=True)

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
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination

    def destroy(self, request, **kwargs):  # noqa: ARG002
        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])
        product = Product.objects.get(pk=kwargs["pk"])

        discount_product = DiscountProduct.objects.filter(  # noqa: F841
            discount=discount, product=product
        ).delete()

        return Response(
            DiscountProductSerializer(
                DiscountProduct.objects.filter(discount=discount).all(), many=True
            ).data
        )


class NestedDiscountRedemptionViewSet(NestedViewSetMixin, ModelViewSet):
    """API view set for Discount Redemptions"""

    serializer_class = DiscountRedemptionSerializer
    queryset = DiscountRedemption.objects.all()
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination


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
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination

    def partial_update(self, request, **kwargs):
        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])

        (_, created) = UserDiscount.objects.get_or_create(
            discount=discount, user_id=request.data["user_id"]
        )

        return Response(
            UserDiscountMetaSerializer(
                UserDiscount.objects.filter(discount=discount).all(), many=True
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def destroy(self, request, **kwargs):  # noqa: ARG002
        discount = Discount.objects.get(pk=kwargs["parent_lookup_discount"])
        user = User.objects.get(pk=kwargs["pk"])

        discount_user = UserDiscount.objects.filter(  # noqa: F841
            discount=discount, user=user
        ).delete()

        return Response(
            UserDiscountMetaSerializer(
                UserDiscount.objects.filter(discount=discount).all(), many=True
            ).data
        )


class NestedDiscountTierViewSet(NestedViewSetMixin, ModelViewSet):
    """
    API view set for Flexible Pricing Tiers. This one is for use within a Discount.
    """

    serializer_class = FlexiblePriceTierSerializer
    queryset = FlexiblePriceTier.objects.all()
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination


class UserDiscountViewSet(ModelViewSet):
    """API view set for User Discounts. This one is for working with the set as a whole."""

    serializer_class = UserDiscountSerializer
    queryset = UserDiscount.objects.all()
    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated, IsAdminUser)
    pagination_class = RefinePagination


# Add serializers for request/response schemas
class RedeemDiscountRequestSerializer(serializers.Serializer):
    """Serializer for discount redemption requests"""

    discount = serializers.CharField(required=True)


class RedeemDiscountResponseSerializer(serializers.Serializer):
    """Serializer for discount redemption responses"""

    message = serializers.CharField()
    code = serializers.CharField()


class AddToCartRequestSerializer(serializers.Serializer):
    """Serializer for add to cart requests"""

    product_id = serializers.IntegerField(required=True)


class AddToCartResponseSerializer(serializers.Serializer):
    """Serializer for add to cart responses"""

    message = serializers.CharField()


class CheckoutApiViewSet(ViewSet):
    """API viewset for checkout operations"""

    authentication_classes = (SessionAuthentication, TokenAuthentication)
    permission_classes = (IsAuthenticated,)

    def get_permissions(self):
        """Allow anonymous access to everything except discount redemption"""
        if self.action == "redeem_discount":
            return [IsAuthenticated()]
        return [AllowAny()]

    @extend_schema(
        request=RedeemDiscountRequestSerializer,
        responses={200: RedeemDiscountResponseSerializer},
        description="Apply a discount code to the current basket",
    )
    @action(
        detail=False,
        methods=["post"],
        name="Redeem Discount",
        url_name="redeem_discount",
    )
    def redeem_discount(self, request):
        """
        API call to redeem a discount. Discounts are attached to the basket so
        they can be attached at any time in the checkout process. Later on,
        they'll be converted to attach to the resulting Order (as Baskets are
        ephemeral).

        Discount application is subject to these rules:
        - The discount can't be flagged for use with flexible pricing.
        - If the discount is tied to a product, the product must already be in
          the basket.

        POST Args:
            - discount (str): Discount Code to apply

        Returns:
            - Success message on success
            - HTTP 406 if there's no basket yet
            - HTTP 404 if the discount isn't found
        """
        try:
            basket = Basket.objects.filter(user=request.user).get()
        except ObjectDoesNotExist:
            return Response("No basket", status=status.HTTP_406_NOT_ACCEPTABLE)

        try:
            discount = Discount.objects.exclude(
                payment_type=PAYMENT_TYPE_FINANCIAL_ASSISTANCE
            ).get(discount_code=request.data["discount"].strip())

            if not api.check_discount_for_products(discount, basket):
                raise ObjectDoesNotExist()  # noqa: RSE102, TRY301

            if not discount.is_redeemable_by(request.user):
                log.error(
                    f"Discount code {request.data['discount']} has already been redeemed"  # noqa: G004
                )
                raise ObjectDoesNotExist()  # noqa: RSE102, TRY301
        except ObjectDoesNotExist:
            return Response(
                f"Discount '{request.data['discount']}' not found.",
                status=status.HTTP_404_NOT_FOUND,
            )

        # Swap the discount under the basket lock: the delete and the save
        # would otherwise lock the discount rows before the basket (see
        # api.apply_discount_to_basket), and the swap is one change.
        with transaction.atomic():
            api.lock_basket(basket)
            # If you try to redeem a second code, clear out the discounts that
            # have been redeemed.
            BasketDiscount.objects.filter(redeemed_basket=basket).delete()

            product = BasketItem.objects.get(basket=basket).product
            flexible_price_discount = determine_courseware_flexible_price_discount(
                product, request.user
            )
            if flexible_price_discount:
                flexible_price = DiscountType.get_discounted_price(
                    [flexible_price_discount], product
                )
                discounted_price = DiscountType.get_discounted_price(
                    [discount], product
                )
                if flexible_price < discounted_price:
                    discount = flexible_price_discount

            basket_discount = BasketDiscount(
                redemption_date=now_in_utc(),
                redeemed_by=request.user,
                redeemed_discount=discount,
                redeemed_basket=basket,
            )
            basket_discount.save()

        return Response(
            {
                "message": "Discount applied",
                "code": basket_discount.redeemed_discount.discount_code,
            }
        )

    @extend_schema(
        request=AddToCartRequestSerializer,
        responses={200: AddToCartResponseSerializer},
        description="Add a product to the shopping cart",
    )
    @action(
        detail=False,
        methods=["post"],
        name="Add To Cart",
        url_name="add_to_cart",
    )
    def add_to_cart(self, request):
        """Add product to the cart"""
        with transaction.atomic():
            basket = api.establish_basket_for_request(request, for_update=True)

            # Check if multiple cart items feature is enabled
            allow_multiple_items = getattr(
                settings, "ENABLE_MULTIPLE_CART_ITEMS", False
            )

            if not allow_multiple_items:
                # Legacy behavior: clear existing items and discounts
                basket.basket_items.all().delete()
                BasketDiscount.objects.filter(redeemed_basket=basket).delete()
            else:
                # New behavior: only clear discounts, keep existing items
                BasketDiscount.objects.filter(redeemed_basket=basket).delete()

            product_id = request.data["product_id"]

            try:
                product = Product.objects.get(id=product_id)
            except Product.DoesNotExist:
                return Response(
                    {"message": "Product not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            message = "Product already in cart"
            if allow_multiple_items:
                # Run the add even if the product is already in the basket, so
                # the basket hooks see it (it isn't added twice).
                _, created = api.add_product_to_basket(self.request, basket, product)
                if created:
                    message = "Product added to cart"

                    sync_hubspot_cart_add(
                        self.request.user,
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
            else:
                # Legacy behavior: add single item
                api.add_product_to_basket(self.request, basket, product)
                message = "Product added to cart"

                sync_hubspot_cart_add(
                    self.request.user,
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

        return Response(
            {
                "message": message,
            }
        )

    @extend_schema(
        responses={200: BasketWithProductSerializer},
        description="Get current cart contents",
    )
    @action(detail=False, methods=["get"], name="Cart Info", url_name="cart")
    def cart(self, request):
        """
        Returns the current cart, with the product info embedded.
        """
        if request.user.is_authenticated:
            basket = (
                Basket.objects.filter(user=request.user).select_related("user").first()
            )
        else:
            anonymous_id = api.get_anonymous_basket_id(request, create=False)
            basket = (
                Basket.objects.filter(anonymous_id=anonymous_id).first()
                if anonymous_id
                else None
            )

        if basket is None:
            return Response("No basket", status=status.HTTP_406_NOT_ACCEPTABLE)

        if not basket.get_products():
            return Response(
                "No product in basket", status=status.HTTP_406_NOT_ACCEPTABLE
            )

        if request.user.is_authenticated:
            api.apply_user_discounts(basket)

        api.assess_basket_tax(request, basket)

        return Response(BasketWithProductSerializer(basket).data)

    @action(
        detail=False,
        methods=["get"],
        name="Basket Items Count",
        url_name="basket_items_count",
    )
    def basket_items_count(self, request):
        if request.user.is_authenticated:
            basket, _ = Basket.objects.get_or_create(user=request.user)
        else:
            anonymous_id = api.get_anonymous_basket_id(request, create=False)
            basket = (
                Basket.objects.filter(anonymous_id=anonymous_id).first()
                if anonymous_id
                else None
            )

        return Response(basket.basket_items.count() if basket else 0)


@method_decorator(csrf_exempt, name="dispatch")
class CheckoutCallbackView(View):
    """
    Handle a checkout cancellation or receipt
    """

    authentication_classes = []  # disables authentication
    permission_classes = []  # disables permission

    def __init__(self, *args, **kwargs):  # noqa: ARG002
        self.logger = logging.getLogger(__name__)

    def post_checkout_redirect(self, order_state, order, request):
        """
        Redirect the user depending on the provided state: to the cart with a
        message for canceled, errored and declined orders, to the Learn
        dashboard with the order's details for fulfilled ones, and to the
        dashboard with an error message for any other state.

        Args:
            - order_state (str): the order state to consider
            - order (Order): the order itself
            - request (HttpRequest): the request

        Returns: HttpResponse
        """
        if order_state == OrderStatus.CANCELED:
            return redirect_with_user_message(
                reverse("cart"), {"type": USER_MSG_TYPE_PAYMENT_CANCELLED}
            )
        elif order_state == OrderStatus.ERRORED:
            return redirect_with_user_message(
                reverse("cart"), {"type": USER_MSG_TYPE_PAYMENT_ERROR}
            )
        elif order_state == OrderStatus.DECLINED:
            return redirect_with_user_message(
                reverse("cart"), {"type": USER_MSG_TYPE_PAYMENT_DECLINED}
            )
        elif order_state == OrderStatus.FULFILLED:
            return _learn_dashboard_redirect(order)
        else:
            processor_response = PaymentGateway.get_formatted_response(
                settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY, request
            )
            self.logger.error(
                "Checkout callback unknown error for transaction_id %s, state %s, reason_code %s, message %s, and ProcessorResponse %s",
                processor_response.transaction_id,
                order_state,
                processor_response.response_code,
                processor_response.message,
                processor_response,
            )
            return redirect_with_user_message(
                reverse("user-dashboard"),
                {"type": USER_MSG_TYPE_PAYMENT_ERROR_UNKNOWN},
            )

    def post(self, request, *args, **kwargs):  # noqa: ARG002
        """
        This is where customers should land when they have completed the
        transaction successfully. This does a handful of things:
        1. Verifies the incoming payload, which should be signed by the
        processor
        2. Finds and fulfills the order in the system (which should also then
        clear out the stored basket)
        3. Perform any enrollments, account status changes, etc.
        """

        if not PaymentGateway.validate_processor_response(
            settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY, request
        ):
            user_email = (
                "anonymous"
                if not request.user or request.user.is_anonymous
                else request.user.email
            )

            self.logger.error(
                "CheckoutCallbackView: unable to validate the processor payload for user %s",
                user_email,
            )
            return HttpResponseForbidden("Unable to validate request.")

        with transaction.atomic():
            order = api.get_order_from_cybersource_payment_response(request)
            if order is None:
                return HttpResponse("Order not found")

            # Only process the response if the database record in pending status
            # If it is, then we can process the response as per usual.
            # If it isn't, then we just need to redirect the user with the
            # proper message.

            if order.state == OrderStatus.PENDING:
                processed_order_state = api.process_cybersource_payment_response(
                    request, order
                )

                return self.post_checkout_redirect(
                    processed_order_state, order, request
                )
            else:
                return self.post_checkout_redirect(order.state, order, request)

    def get(self, request):
        """
        Process a GET request to this endpoint.

        Stripe just redirects users back to the app, for both successful and
        canceled checkouts, and the order is fulfilled by the webhook. So only
        report the order as fulfilled once it is; otherwise just go back to the
        dashboard.
        """

        order_ref = request.session.pop("order_reference_number", None)
        if order_ref:
            order = Order.objects.filter(
                reference_number=order_ref, state=OrderStatus.FULFILLED
            ).first()
            if order:
                return _learn_dashboard_redirect(order)

        return HttpResponseRedirect(reverse("user-dashboard"))


class CheckoutResultSuccessView(View):
    """
    Landing page for a user returning from a successful Stripe checkout.

    Stripe sends the actual result of the transaction to the webhook
    asynchronously, so landing here doesn't mean the order is fulfilled yet.
    This redirects the user to the Learn dashboard with the order's current
    state, or to the Learn dashboard alone if they aren't logged in or have no
    order with this reference; it doesn't touch the order. A logged-out learner
    returning from Learn's cart logs in on Learn first (see
    _learn_login_redirect).
    """

    def get(self, request, reference_number):
        """Redirect the user to the appropriate dashboard."""

        if not request.user.is_authenticated and _is_learn_checkout_return(request):
            return _learn_login_redirect(request)

        order = (
            Order.objects.filter(
                reference_number=reference_number, purchaser=request.user
            ).first()
            if request.user.is_authenticated
            else None
        )

        if order:
            # The state logged here is the order_status sent to Learn, so this
            # line shows whether the webhook fulfilled the order before the
            # learner returned from Stripe.
            log.info(
                "CheckoutResultSuccessView: order=%s order_state=%s user=%s",
                order.reference_number,
                order.state,
                request.user.id,
            )
            return _learn_dashboard_redirect(order, order_status=order.state)

        log.info(
            "CheckoutResultSuccessView: no matching order: order=%s user=%s",
            reference_number,
            request.user.id,
        )
        return HttpResponseRedirect(settings.MIT_LEARN_DASHBOARD_URL)


class CheckoutResultCancelView(LoginRequiredMixin, View):
    """
    Landing page for a user who cancelled a Stripe checkout.

    This queues expiring the order's checkout session, so the payment page
    can't still be used (e.g. from another tab), and redirects the user back to
    the cart they checked out from: MIT Learn's, if the cancel URL says so, or
    this app's. The order is cancelled once Stripe confirms the session
    expired. Only the signed cancel URL given to Stripe expires the session, so
    a link from elsewhere can't cancel the learner's checkout.

    A logged-out learner logs in first and comes back here, on Learn for a
    checkout from Learn's cart (see _learn_login_redirect).
    """

    def handle_no_permission(self):
        """Send a logged-out learner to log in, on Learn if they came from there."""
        if _is_learn_checkout_return(self.request):
            return _learn_login_redirect(self.request)
        return super().handle_no_permission()

    def get(self, request, reference_number):
        """Redirect the user to the cart with the payment cancelled message."""

        log.info(
            "CheckoutResultCancelView: order=%s user=%s",
            reference_number,
            request.user.id,
        )

        order = Order.objects.filter(
            reference_number=reference_number,
            purchaser=request.user,
            state=OrderStatus.PENDING,
            gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE,
        ).first()

        if order and api.is_checkout_cancel_signed(
            reference_number, request.GET.get("token")
        ):
            expire_cancelled_stripe_checkout.delay(order.id)

        if _is_learn_checkout_return(request):
            return HttpResponseRedirect(
                f"{settings.MIT_LEARN_BASE_URL}/cart?order_status={OrderStatus.CANCELED}"
            )

        return redirect_with_user_message(
            reverse("cart"), {"type": USER_MSG_TYPE_PAYMENT_CANCELLED}
        )


# Add a serializer for the cybersource payment response
class CybersourcePaymentResponseSerializer(serializers.Serializer):
    """Serializer for Cybersource payment callback responses"""

    req_reference_number = serializers.CharField(required=True)
    decision = serializers.CharField(required=True)
    message = serializers.CharField(required=True)
    reason_code = serializers.CharField(required=True)
    transaction_id = serializers.CharField(required=True)


@extend_schema(
    request=CybersourcePaymentResponseSerializer,
    responses={200: None},
    description="Endpoint for Cybersource server-to-server payment callbacks",
)
@method_decorator(csrf_exempt, name="dispatch")
class BackofficeCallbackView(APIView):
    """API view for processing Cybersource payment callbacks"""

    authentication_classes = []  # disables authentication
    permission_classes = []  # disables permission
    serializer_class = CybersourcePaymentResponseSerializer

    def post(self, request, *args, **kwargs):  # noqa: ARG002
        """
        This endpoint is called by Cybersource as a server-to-server call
        to respond with the payment details.
        """
        if not PaymentGateway.validate_processor_response(
            settings.ECOMMERCE_DEFAULT_PAYMENT_GATEWAY, request
        ):
            log.error(
                "BackofficeCallbackView: unable to validate the processor payload from CyberSource"
            )
            return Response(
                "Unable to validate request.", status=status.HTTP_401_UNAUTHORIZED
            )

        with transaction.atomic():
            order = api.get_order_from_cybersource_payment_response(request)

            if order is None:
                raise Http404
            elif order.state == OrderStatus.PENDING:
                api.process_cybersource_payment_response(request, order)

            return Response(status=status.HTTP_200_OK)


class CheckoutProductView(RedirectView):
    """View to add products to the cart and proceed to the checkout page"""

    pattern_name = "cart"

    def get_redirect_url(self, *args, **kwargs):
        """Populate the basket before redirecting"""
        with transaction.atomic():
            # Incoming product ids from internal checkout
            all_product_ids = self.request.GET.getlist("product_id")

            # If the request is from an external source we would have course_id as query param
            # Note that course_id passed in param corresponds to course run's courseware_id on mitxonline
            course_run_ids = self.request.GET.getlist("course_run_id")
            courseware_ids = self.request.GET.getlist("course_id")
            program_ids = self.request.GET.getlist("program_id")

            dashboard_redirect_url = self._enroll_via_verified_program(
                all_product_ids, course_run_ids, courseware_ids, program_ids
            )
            if dashboard_redirect_url is not None:
                return dashboard_redirect_url

            basket = api.establish_basket_for_request(self.request, for_update=True)
            basket.basket_items.all().delete()
            BasketDiscount.objects.filter(redeemed_basket=basket).delete()

            all_product_ids.extend(
                list(
                    CourseRun.objects.filter(
                        Q(courseware_id__in=course_run_ids)
                        | Q(courseware_id__in=courseware_ids)
                    ).values_list("products__id", flat=True)
                )
            )
            all_product_ids.extend(
                list(
                    ProgramRun.objects.filter(program__id__in=program_ids).values_list(
                        "products__id", flat=True
                    )
                )
            )
            for product in Product.objects.filter(id__in=all_product_ids):
                api.add_product_to_basket(self.request, basket, product)

        return super().get_redirect_url(*args, **kwargs)

    def _enroll_via_verified_program(  # noqa: PLR0911
        self, product_ids, course_run_ids, courseware_ids, program_ids
    ):
        """
        If this is a request for a single course run, and the learner already
        holds a verified enrollment in a program that run's course belongs
        to, create the verified run enrollment directly (they've already
        paid for it via the program) and return the dashboard URL to redirect
        to instead of the cart.

        The run can be requested by courseware id (external checkout) or by
        the id of its product (in-app "Add to Cart" buttons).

        Returns None if the request doesn't qualify for the shortcut, so the
        caller falls back to the normal basket flow.
        """
        if program_ids or not self.request.user.is_authenticated:
            return None

        products = Product.objects.filter(id__in=product_ids)
        if products.exclude(
            content_type=ContentType.objects.get_for_model(CourseRun)
        ).exists():
            # A program (or anything else that isn't a run) is in the request.
            return None

        runs = list(
            CourseRun.objects.filter(
                Q(courseware_id__in=course_run_ids)
                | Q(courseware_id__in=courseware_ids)
                | Q(id__in=products.values_list("object_id", flat=True))
            )
        )
        if len(runs) != 1:
            return None
        run = runs[0]

        # Only a program the learner actually paid for counts - an upgraded
        # enrollment can also be set without a purchase (e.g. by staff), and
        # that shouldn't make the program's courses free.
        # order_by keeps this deterministic if the learner somehow holds more
        # than one matching upgraded program enrollment (e.g. the course is
        # in multiple programs) -- prefer the most recently created one.
        program_enrollment = (
            ProgramEnrollment.objects.filter(
                user=self.request.user,
                enrollment_mode=PROGRAM_ENROLLMENT_UPGRADE_MODE,
                active=True,
                program__all_requirements__course=run.course,
                program__id__in=PaidProgram.objects.filter(
                    user=self.request.user,
                    order__state=OrderStatus.FULFILLED,
                ).values_list("program__id", flat=True),
            )
            .distinct()
            .order_by("-id")
            .first()
        )
        if program_enrollment is None:
            return None

        if CourseRunEnrollment.objects.filter(
            user=self.request.user,
            run=run,
            enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            active=True,
        ).exists():
            # Already fully enrolled at the verified level for this run --
            # nothing to purchase, so skip straight to the dashboard instead
            # of falling through to the cart.
            return reverse("user-dashboard")

        try:
            api.create_verified_program_course_run_enrollment(
                self.request, run, program_enrollment.program
            )
        except (CountryBlockedError, ExportComplianceError):
            # Restoring a run the learner already paid for enrolls directly, so
            # a block surfaces as these rather than as a checkout result. The
            # cause is logged where it's raised.
            return None
        except (
            VerifiedProgramNoEnrollmentError,
            VerifiedProgramCourseNotInProgramError,
            VerifiedProgramNoProductError,
            VerifiedProgramInvalidBasketError,
            VerifiedProgramInvalidOrderError,
        ):
            log.exception(
                "Failed to create verified program course enrollment for user id %s, run %s",
                self.request.user.id,
                run.courseware_id,
            )
            return None

        return reverse("user-dashboard")


class AnonymousCheckoutView(LoginRequiredMixin, RedirectView):
    """Claim the anonymous basket for the now-authenticated user, then proceed to checkout"""

    pattern_name = "checkout_interstitial_page"

    def get_redirect_url(self, *args, **kwargs):
        api.claim_anonymous_basket(self.request)
        return super().get_redirect_url(*args, **kwargs)


class CheckoutInterstitialView(LoginRequiredMixin, TemplateView):
    template_name = "checkout_interstitial.html"

    def _create_ga4_context(self, order):
        lines = order.lines.all()
        payload_items = []
        if len(lines) > 0:
            for line in lines:
                related_learning_object = line.purchased_object
                if related_learning_object:
                    line_object = {
                        "item_id": line.purchased_object_id,
                        "item_name": line.item_description,
                        "affiliation": "MITx Online",
                        "discount": float(line.discounted_price),
                        "price": float(line.total_price),
                        "quantity": int(line.quantity),
                        "item_category": "Series",
                    }
                    if line.purchased_content_type.model == "programrun":
                        line_object["item_category"] = (
                            related_learning_object.program.program_type
                        )
                    payload_items.append(line_object)
        ga_purchase_payload = {
            "transaction_id": order.reference_number,
            "value": float(order.total_price_paid),
            "tax": 0.00,
            "shipping": 0.00,
            "currency": "USD",
            "items": payload_items,
        }
        if order.discounts.count() > 0:
            ga_purchase_payload["coupon"] = ",".join(
                [
                    discount.redeemed_discount.discount_code
                    for discount in order.discounts.all()
                ]
            )
        return ga_purchase_payload

    def _restore_paid_basket_runs(self, request):
        """
        If the basket holds just a course run the learner already paid for,
        restore that verified enrollment and empty the basket.

        Checkout refuses it as a duplicate purchase, but the learner reaches it
        by upgrading an enrollment that was moved off verified (e.g. set to
        audit), so give them back what the existing order paid for. An upgrade
        puts a single run in the basket; anything else keeps the duplicate
        message rather than restoring part of the basket.

        Returns:
        - bool: True if the enrollment was restored
        """
        with transaction.atomic():
            basket = api.establish_basket_for_request(request, for_update=True)
            items = list(basket.basket_items.select_related("product"))
            if len(items) != 1:
                return False
            run = items[0].product.purchasable_object
            if not isinstance(run, CourseRun):
                return False
            if CourseRunEnrollment.objects.filter(
                user=request.user,
                run=run,
                enrollment_mode=EDX_ENROLLMENT_VERIFIED_MODE,
            ).exists():
                # Already verified: nothing to restore, keep the duplicate message
                return False
            try:
                restored = api.restore_paid_course_run_enrollment(request.user, run)
            except (CountryBlockedError, ExportComplianceError):
                # The cause is logged where it's raised.
                return False
            if restored is None:
                return False
            basket.basket_items.all().delete()
            BasketDiscount.objects.filter(redeemed_basket=basket).delete()
        return True

    def get(self, request):  # noqa: PLR0911, C901
        try:
            checkout_payload = api.generate_checkout_payload(request)
        except ObjectDoesNotExist:
            return HttpResponse("No basket")
        if "country_blocked" in checkout_payload:
            return redirect_with_user_message(
                reverse("user-dashboard"),
                {"type": USER_MSG_TYPE_ENROLL_BLOCKED},
            )
        if "compliance_declined" in checkout_payload:
            # Support recognizes the code and does a manual review. Back to
            # the cart, since the dashboard is now on MIT Learn and wouldn't
            # show this message.
            return redirect_with_user_message(
                reverse("cart"),
                {
                    "type": USER_MSG_TYPE_ENROLL_COMPLIANCE_DECLINED,
                    "code": checkout_payload["reason_code"],
                },
            )
        if "profile_incomplete" in checkout_payload:
            # The cart opens its profile dialog on these fields. It can't edit
            # the email address, so a rejection of only that goes to support.
            missing_fields = [
                field
                for field in checkout_payload["missing_fields"]
                if field != "email"
            ]
            if not missing_fields:
                return redirect_with_user_message(
                    reverse("cart"), {"type": USER_MSG_TYPE_ENROLL_FAILED}
                )
            params = urlencode({"profile_incomplete": ",".join(missing_fields)})
            return redirect_with_user_message(
                f"{reverse('cart')}?{params}",
                {"type": USER_MSG_TYPE_PROFILE_INCOMPLETE},
            )
        if "no_checkout" in checkout_payload:
            return _learn_dashboard_redirect(checkout_payload["order"])
        if "purchased_same_courserun" in checkout_payload:
            if self._restore_paid_basket_runs(request):
                return redirect(reverse("user-dashboard"))
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_ENROLL_DUPLICATED},
            )
        if "purchased_non_upgradeable_courserun" in checkout_payload:
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_COURSE_NON_UPGRADABLE},
            )
        if "invalid_discounts" in checkout_payload:
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_DISCOUNT_INVALID},
            )
        if "location_changed" in checkout_payload:
            # The tax changed since the cart was shown (the user moved, or the
            # rate changed); show them the new total before they pay it.
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_LOCATION_CHANGED},
            )
        if "basket_empty" in checkout_payload:
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_BASKET_EMPTY},
            )
        if (
            "checkout_unavailable" in checkout_payload
            or "order_cancelled" in checkout_payload
        ):
            return redirect_with_user_message(
                reverse("cart"),
                {"type": USER_MSG_TYPE_PAYMENT_ERROR},
            )
        if "payment_in_progress" in checkout_payload:
            paid_order = checkout_payload["order"]
            return _learn_dashboard_redirect(paid_order, order_status=paid_order.state)

        if checkout_payload["method"] == "GET":
            # GET method means we redirect the learner
            # Throw a couple of identifiers into the session because otherwise
            # we aren't guaranteed to get them back out the other side
            log.debug(
                "Interstitial: payload said GET, so redirecting to %s",
                checkout_payload["url"],
            )
            request.session["stripe_session_id"] = checkout_payload["payload"].id
            request.session["order_reference_number"] = checkout_payload[
                "payload"
            ].client_reference_id
            return HttpResponseRedirect(checkout_payload["url"])

        context = {
            "checkout_payload": checkout_payload,
            "form": checkout_payload["payload"],
        }

        # NOTE: Leave a user with no global_id unflagged rather than passing
        # None through. is_posthog_enabled falls back to its default unique id
        # (the hostname) when opt_unique_id is empty, which would evaluate and
        # cache the flag once for every such user collectively.
        global_id = self.request.user.global_id
        ga_purchase_flag = bool(
            global_id
            and is_posthog_enabled(
                features.ENABLE_GOOGLE_ANALYTICS_DATA_PUSH,
                default=False,
                opt_unique_id=global_id,
            )
        )
        ga_purchase_payload = None
        if ga_purchase_flag:
            order = Order.objects.get(
                reference_number=checkout_payload["payload"]["reference_number"]
            )
            if order:
                ga_purchase_payload = self._create_ga4_context(order)
            context["ga_purchase_flag"] = ga_purchase_flag
            context["ga_purchase_payload"] = ga_purchase_payload

        return render(
            request,
            self.template_name,
            context,
        )


class OrderHistoryViewSet(ReadOnlyModelViewSet):
    serializer_class = OrderHistorySerializer
    pagination_class = RefinePagination
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return (
            Order.objects.filter(purchaser=self.request.user)
            .filter(state__in=[OrderStatus.FULFILLED, OrderStatus.REFUNDED])
            # Read by LineSerializer's tax fields.
            .prefetch_related("lines__taxes")
            .order_by("-created_on")
            .all()
        )


class OrderReceiptView(RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(purchaser=self.request.user).all()
