"""Tests for ecommerce admin views"""

import pytest
from django.contrib import admin
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.test import RequestFactory
from django.urls import NoReverseMatch, reverse
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_CYBERSOURCE,
    MITOL_PAYMENT_GATEWAY_STRIPE,
    STRIPE_PAYMENT_METHOD_TYPE_BUILTIN,
    STRIPE_PAYMENT_METHOD_TYPE_CUSTOM,
)
from mitol.payment_gateway.models import StripePaymentMethodType
from reversion.models import Version
from stripe import APIConnectionError, InvalidRequestError

from courses.factories import CourseRunFactory, ProgramFactory
from ecommerce.admin import DiscountAdmin
from ecommerce.constants import STRIPE_REFUND_PENDING_MESSAGE
from ecommerce.factories import (
    DiscountRedemptionFactory,
    InternalDiscountFactory,
    OrderFactory,
    ProductFactory,
    ProgramProductFactory,
    UnlimitedUseDiscountFactory,
)
from ecommerce.models import Discount, OrderStatus, Product

pytestmark = [pytest.mark.django_db]


def _login_admin(client, admin_user):
    """Log in the admin user into the Django test client."""

    client.force_login(admin_user)
    return client


def test_admin_refund_order_get_success(client, admin_user):
    """GET should render the refund confirmation page for a fulfilled order."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)

    response = client.get(f"{reverse('refund-order')}?order={order.id}")

    assert response.status_code == 200
    assert response.context["order"].id == order.id

    refund_form = response.context["refund_form"]
    assert refund_form.initial["_selected_action"] == order.id
    assert float(refund_form.initial["refund_amount"]) == float(order.total_price_paid)
    assert response.context["form_valid"] is True
    assert response.context["errors"] == {}


def test_admin_refund_order_get_not_found(client, admin_user):
    """GET with a non-existing order should redirect with an error message."""

    _login_admin(client, admin_user)
    missing_order_id = 999999

    response = client.get(f"{reverse('refund-order')}?order={missing_order_id}")

    assert response.status_code == 302
    assert response.url == reverse("admin:ecommerce_fulfilledorder_changelist")

    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    assert f"Order {missing_order_id} could not be found - is it Fulfilled?" == str(
        messages[0].message
    )


def test_admin_refund_order_get_not_fulfilled(client, admin_user):
    """GET with a non-fulfilled order should behave like missing fulfilled order."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.PENDING)

    response = client.get(f"{reverse('refund-order')}?order={order.id}")

    assert response.status_code == 302
    assert response.url == reverse("admin:ecommerce_fulfilledorder_changelist")

    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    assert f"Order {order.id} could not be found - is it Fulfilled?" == str(
        messages[0].message
    )


@pytest.mark.parametrize(
    ("perform_unenrolls", "expected_message_suffix"),
    [
        (False, "refunded."),
        (True, "refunded and unenrollment is in progress."),
    ],
)
def test_admin_refund_order_post_success(
    client, admin_user, mocker, perform_unenrolls, expected_message_suffix
):
    """POST with valid data should call refund_order and redirect to refunded order admin."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)

    mock_refund_order = mocker.patch(
        "ecommerce.admin.refund_order", return_value=(True, None)
    )

    post_data = {
        "order": str(order.id),
        "_selected_action": str(order.id),
        "refund_reason": "Test refund",
        "refund_amount": "10.00",
    }
    if perform_unenrolls:
        post_data["perform_unenrolls"] = "on"

    response = client.post(reverse("refund-order"), data=post_data)

    assert response.status_code == 302
    assert response.url == reverse(
        "admin:ecommerce_refundedorder_change", args=(order.id,)
    )

    mock_refund_order.assert_called_once()
    kwargs = mock_refund_order.call_args.kwargs
    assert kwargs["order_id"] == order.id
    assert kwargs["refund_reason"] == "Test refund"
    assert kwargs["unenroll"] is perform_unenrolls

    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    assert (
        str(messages[0].message)
        == f"Order {order.reference_number} {expected_message_suffix}"
    )


def test_admin_refund_order_post_refund_failed(client, admin_user, mocker):
    """If refund_order returns False, an error message is shown and redirect occurs."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)

    mocker.patch(
        "ecommerce.admin.refund_order",
        return_value=(False, "Refund program order X instead."),
    )

    post_data = {
        "order": str(order.id),
        "_selected_action": str(order.id),
        "refund_reason": "Test refund",
        "refund_amount": "10.00",
    }

    response = client.post(reverse("refund-order"), data=post_data)

    assert response.status_code == 302
    assert response.url == reverse(
        "admin:ecommerce_fulfilledorder_change", args=(order.id,)
    )

    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    assert (
        str(messages[0].message)
        == f"Order {order.reference_number} refund failed. Refund program order X instead."
    )


def test_admin_refund_order_post_invalid_form(client, admin_user, mocker):
    """Invalid form data should re-render the page with errors and not call refund_order."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)

    mock_refund_order = mocker.patch("ecommerce.admin.refund_order")

    post_data = {
        "order": str(order.id),
        "_selected_action": str(order.id),
    }

    response = client.post(reverse("refund-order"), data=post_data)

    assert response.status_code == 200
    mock_refund_order.assert_not_called()

    assert response.context["form_valid"] is False
    assert "refund_reason" in response.context["errors"]
    assert "refund_amount" in response.context["errors"]


def test_admin_refund_order_post_order_not_found(client, admin_user):
    """Missing order on POST should redirect to fulfilled orders changelist with an error."""

    _login_admin(client, admin_user)
    missing_order_id = 999999

    post_data = {
        "order": str(missing_order_id),
        "_selected_action": str(missing_order_id),
        "refund_reason": "Test refund",
        "refund_amount": "10.00",
    }

    response = client.post(reverse("refund-order"), data=post_data)

    assert response.status_code == 302
    assert response.url == reverse("admin:ecommerce_fulfilledorder_changelist")

    messages = list(get_messages(response.wsgi_request))
    assert len(messages) == 1
    assert (
        str(messages[0].message)
        == f"Order {missing_order_id} could not be found - is it Fulfilled?"
    )


def test_order_admin_has_no_fsm_transition_urls():
    """The Order admin no longer registers viewflow transition routes."""

    with pytest.raises(NoReverseMatch):
        reverse("admin:ecommerce_order_transition", args=(1, "refund"))


def test_order_admin_shows_refund_order_link(client, admin_user):
    """A fulfilled order in the generic Order admin offers the working refund link."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)

    response = client.get(reverse("admin:ecommerce_order_change", args=(order.id,)))

    assert response.status_code == 200
    content = response.content.decode()
    assert f"{reverse('refund-order')}/?order={order.id}" in content
    assert "Refund Order" in content


def test_state_specific_order_admins_keep_fsm_transition_urls():
    """Pending/refunded admins keep their working state-transition controls."""

    assert reverse("admin:ecommerce_pendingorder_transition", args=(1, "decline"))
    assert reverse("admin:ecommerce_refundedorder_transition", args=(1, "refund"))


def test_canceled_order_admin_has_no_fsm_transition_urls():
    """A canceled order's state can't be altered further, so it drops FSM controls."""

    with pytest.raises(NoReverseMatch):
        reverse("admin:ecommerce_canceledorder_transition", args=(1, "errored"))


def test_transition_view_state_field_not_editable(client, admin_user):
    """The transition confirmation form must not offer an editable state field.

    The transition always forces its own hardcoded target state on save, so
    letting the admin edit "state" in this form is misleading busywork.
    """

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.PENDING)

    response = client.get(
        reverse("admin:ecommerce_pendingorder_transition", args=(order.id, "cancel"))
    )

    assert response.status_code == 200
    assert 'name="state"' not in response.content.decode()


def test_transition_view_ignores_posted_state(client, admin_user):
    """The transition confirmation form can't be used to pick an arbitrary target state."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.PENDING)

    response = client.post(
        reverse("admin:ecommerce_pendingorder_transition", args=(order.id, "cancel")),
        data={"state": OrderStatus.FULFILLED},
    )

    assert response.status_code == 302
    order.refresh_from_db()
    assert order.state == OrderStatus.CANCELED


@pytest.mark.parametrize(
    ("gateway_type", "expect_expire"),
    [(MITOL_PAYMENT_GATEWAY_STRIPE, True), (MITOL_PAYMENT_GATEWAY_CYBERSOURCE, False)],
)
def test_pending_order_admin_cancel_expires_stripe_checkout(  # noqa: PLR0913
    mocker,
    client,
    admin_user,
    django_capture_on_commit_callbacks,
    gateway_type,
    expect_expire,
):
    """Staff cancelling a Stripe order also expires its payment page."""

    mock_expire = mocker.patch("ecommerce.admin.expire_cancelled_stripe_checkout.delay")
    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.PENDING, gateway_type=gateway_type)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse(
                "admin:ecommerce_pendingorder_transition", args=(order.id, "cancel")
            ),
            # An empty POST doesn't bind the confirmation form.
            data={"confirm": "1"},
        )

    assert response.status_code == 302
    order.refresh_from_db()
    assert order.state == OrderStatus.CANCELED
    if expect_expire:
        mock_expire.assert_called_once_with(order.id)
    else:
        mock_expire.assert_not_called()


def test_pending_order_admin_other_transition_skips_expire(mocker, client, admin_user):
    """Only cancelling queues expiring the payment page."""

    mock_expire = mocker.patch("ecommerce.admin.expire_cancelled_stripe_checkout.delay")
    _login_admin(client, admin_user)
    order = OrderFactory.create(
        state=OrderStatus.PENDING, gateway_type=MITOL_PAYMENT_GATEWAY_STRIPE
    )

    client.get(
        reverse("admin:ecommerce_pendingorder_transition", args=(order.id, "cancel"))
    )

    mock_expire.assert_not_called()


def test_admin_product_create_generates_reversion(client, admin_user):
    """Creating a Product via admin should create an initial reversion entry."""

    _login_admin(client, admin_user)
    courserun = CourseRunFactory.create()
    content_type = ContentType.objects.get_for_model(courserun)

    response = client.post(
        reverse("admin:ecommerce_product_add"),
        data={
            "content_type": content_type.id,
            "object_id": courserun.id,
            "price": "123.45",
            "description": "Admin created versioned product",
            "is_active": "on",
            "_save": "Save",
        },
    )

    assert response.status_code == 302

    product = Product.all_objects.get(description="Admin created versioned product")
    assert Version.objects.get_for_object(product).count() == 1


def test_admin_refund_view_lists_the_credits_a_refund_would_leave_behind(
    client, admin_user, paid_amount_off_source
):
    """Support sees which order the credit went to before knowingly refunding."""
    _login_admin(client, admin_user)
    order = paid_amount_off_source.source_line.order
    redemption = DiscountRedemptionFactory.create(
        redeemed_discount=paid_amount_off_source.discount,
        source_line=paid_amount_off_source.source_line,
        redeemed_order=OrderFactory.create(state=OrderStatus.FULFILLED),
    )

    response = client.get(f"{reverse('refund-order')}?order={order.id}")

    assert response.status_code == 200
    assert list(response.context["used_source_redemptions"]) == [redemption]
    assert redemption.redeemed_order.reference_number in response.content.decode()


def test_admin_refund_view_keeps_the_credit_warning_on_a_rejected_form(
    client, admin_user, paid_amount_off_source
):
    """The re-rendered form after a validation error still carries the warning."""
    _login_admin(client, admin_user)
    order = paid_amount_off_source.source_line.order
    redemption = DiscountRedemptionFactory.create(
        redeemed_discount=paid_amount_off_source.discount,
        source_line=paid_amount_off_source.source_line,
        redeemed_order=OrderFactory.create(state=OrderStatus.FULFILLED),
    )

    response = client.post(
        reverse("refund-order"),
        data={"order": str(order.id), "_selected_action": str(order.id)},
    )

    assert response.status_code == 200
    assert response.context["form_valid"] is False
    assert list(response.context["used_source_redemptions"]) == [redemption]
    assert redemption.redeemed_order.reference_number in response.content.decode()


@pytest.mark.parametrize(
    ("factory", "locked"),
    [(InternalDiscountFactory, True), (UnlimitedUseDiscountFactory, False)],
)
def test_discount_admin_locks_redemption_type_for_internal_discounts(
    admin_user, factory, locked
):
    """Re-typing an internal discount would turn it into a live 100%-off code."""
    discount = factory.create()
    request = RequestFactory().get("/")
    request.user = admin_user

    readonly = DiscountAdmin(Discount, admin.site).get_readonly_fields(
        request, discount
    )

    assert ("redemption_type" in readonly) is locked


@pytest.fixture(autouse=True)
def _payment_method_types_disabled(settings):
    """Keep the Stripe check off unless a test turns it on."""

    settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES = False


def _stripe_payment_method_type_url(obj=None):
    """Return the admin add URL, or the change URL for the given object."""

    if obj is None:
        return reverse("admin:payment_gateway_stripepaymentmethodtype_add")

    return reverse(
        "admin:payment_gateway_stripepaymentmethodtype_change", args=[obj.pk]
    )


def test_stripe_payment_method_type_admin_form_fields(client, admin_user):
    """The add form should show the Stripe fields, not gateway or gateway_data."""

    _login_admin(client, admin_user)

    response = client.get(_stripe_payment_method_type_url())

    assert response.status_code == 200
    form_fields = response.context["adminform"].form.fields
    assert set(form_fields) == {"name", "stripe_type", "stripe_id", "is_default"}


def test_stripe_payment_method_type_admin_create(client, admin_user):
    """Creating a payment method should store the Stripe fields in gateway_data."""

    _login_admin(client, admin_user)

    response = client.post(
        _stripe_payment_method_type_url(),
        {
            "name": "Test method",
            "stripe_type": STRIPE_PAYMENT_METHOD_TYPE_CUSTOM,
            "stripe_id": "cpmt_123",
            "is_default": "on",
            # These aren't on the form, so they should be ignored.
            "gateway": "not-stripe",
            "gateway_data": '{"type": "builtin", "id": "card"}',
        },
    )

    assert response.status_code == 302
    method = StripePaymentMethodType.objects.get(name="Test method")
    assert method.gateway == MITOL_PAYMENT_GATEWAY_STRIPE
    assert method.gateway_data == {
        "type": STRIPE_PAYMENT_METHOD_TYPE_CUSTOM,
        "id": "cpmt_123",
    }
    assert method.is_default is True


def test_stripe_payment_method_type_admin_change(client, admin_user):
    """The change form should load and save the Stripe fields."""

    _login_admin(client, admin_user)
    method = StripePaymentMethodType.objects.create(
        name="Card",
        gateway_data={"type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "id": "card"},
    )

    response = client.get(_stripe_payment_method_type_url(method))

    form = response.context["adminform"].form
    assert form.initial["stripe_type"] == STRIPE_PAYMENT_METHOD_TYPE_BUILTIN
    assert form.initial["stripe_id"] == "card"

    response = client.post(
        _stripe_payment_method_type_url(method),
        {
            "name": "Card",
            "stripe_type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN,
            "stripe_id": "us_bank_account",
        },
    )

    assert response.status_code == 302
    method.refresh_from_db()
    assert method.gateway_data == {
        "type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN,
        "id": "us_bank_account",
    }
    assert method.is_default is False


@pytest.mark.parametrize(
    ("stripe_type", "stripe_id"),
    [
        (STRIPE_PAYMENT_METHOD_TYPE_CUSTOM, "card"),
        (STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "cpmt_123"),
    ],
)
def test_stripe_payment_method_type_admin_invalid_data(
    client, admin_user, stripe_type, stripe_id
):
    """Model validation errors should show on the form instead of crashing."""

    _login_admin(client, admin_user)

    response = client.post(
        _stripe_payment_method_type_url(),
        {"name": "Bad method", "stripe_type": stripe_type, "stripe_id": stripe_id},
    )

    assert response.status_code == 200
    assert response.context["adminform"].form.non_field_errors()
    assert not StripePaymentMethodType.objects.filter(name="Bad method").exists()


def test_stripe_payment_method_type_admin_duplicate_name(client, admin_user):
    """A name already used by another Stripe payment method should be rejected."""

    _login_admin(client, admin_user)
    StripePaymentMethodType.objects.create(
        name="Card",
        gateway_data={"type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "id": "card"},
    )

    response = client.post(
        _stripe_payment_method_type_url(),
        {
            "name": "Card",
            "stripe_type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN,
            "stripe_id": "card",
        },
    )

    assert response.status_code == 200
    assert "name" in response.context["adminform"].form.errors
    assert StripePaymentMethodType.objects.filter(name="Card").count() == 1


def test_stripe_payment_method_type_admin_changelist_malformed_data(client, admin_user):
    """A row whose gateway_data isn't a JSON object shouldn't break the changelist."""

    _login_admin(client, admin_user)
    StripePaymentMethodType.objects.create(
        name="Card",
        gateway_data={"type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "id": "card"},
    )
    StripePaymentMethodType.objects.create(name="Broken", gateway_data=["cpmt_123"])

    response = client.get(
        reverse("admin:payment_gateway_stripepaymentmethodtype_changelist")
    )

    assert response.status_code == 200
    content = response.content.decode()
    assert "Broken" in content
    assert "gateway_data must be a JSON object." in content
    assert "card" in content


@pytest.fixture
def mock_stripe_gateway(mocker, settings):
    """Turn the Stripe check on and mock the gateway it uses."""

    settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES = True
    gateway = mocker.MagicMock()
    gateway.prepare_checkout.return_value = {"payload": mocker.Mock(id="cs_test_1")}
    mocker.patch(
        "ecommerce.forms.PaymentGateway.get_gateway_class", return_value=gateway
    )
    return gateway


def _post_default_method(client, stripe_type, stripe_id, *, is_default=True):
    """Post a new payment method through the admin add form."""

    data = {"name": "New method", "stripe_type": stripe_type, "stripe_id": stripe_id}
    if is_default:
        data["is_default"] = "on"

    return client.post(_stripe_payment_method_type_url(), data)


def test_stripe_payment_method_type_admin_default_checked_with_stripe(
    client, admin_user, mock_stripe_gateway
):
    """Saving a default should try the resulting defaults with Stripe, then expire the session."""

    _login_admin(client, admin_user)
    existing = StripePaymentMethodType.objects.create(
        name="PayPal",
        gateway_data={"type": STRIPE_PAYMENT_METHOD_TYPE_CUSTOM, "id": "cpmt_123"},
        is_default=True,
    )
    StripePaymentMethodType.objects.create(
        name="Not default",
        gateway_data={"type": STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "id": "link"},
    )

    response = _post_default_method(client, STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "card")

    assert response.status_code == 302
    assert StripePaymentMethodType.objects.filter(name="New method").exists()
    sent = mock_stripe_gateway.prepare_checkout.call_args.kwargs["payment_method_types"]
    assert [method.stripe_id for method in sent] == [existing.stripe_id, "card"]
    mock_stripe_gateway.stripe_client.v1.checkout.sessions.expire.assert_called_once_with(
        "cs_test_1"
    )


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            InvalidRequestError("Invalid allowed_payment_method_types[0]", None),
            "Stripe rejected the default payment methods",
        ),
        (
            APIConnectionError("Network down"),
            "Couldn't check the default payment methods with Stripe",
        ),
    ],
)
def test_stripe_payment_method_type_admin_default_rejected(
    client, admin_user, mock_stripe_gateway, error, message
):
    """If Stripe won't accept the defaults, the form should refuse the save."""

    _login_admin(client, admin_user)
    mock_stripe_gateway.prepare_checkout.side_effect = error

    response = _post_default_method(client, STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "cards")

    assert response.status_code == 200
    errors = response.context["adminform"].form.non_field_errors()
    assert any(message in error_text for error_text in errors)
    assert not StripePaymentMethodType.objects.filter(name="New method").exists()


@pytest.mark.parametrize(
    ("enabled", "is_default", "stripe_type", "stripe_id"),
    [
        (False, True, STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "card"),
        (True, False, STRIPE_PAYMENT_METHOD_TYPE_BUILTIN, "card"),
        # Invalid data is left to model validation rather than sent to Stripe.
        (True, True, STRIPE_PAYMENT_METHOD_TYPE_CUSTOM, "card"),
    ],
)
def test_stripe_payment_method_type_admin_default_not_checked(  # noqa: PLR0913
    client,
    admin_user,
    mock_stripe_gateway,
    settings,
    enabled,
    is_default,
    stripe_type,
    stripe_id,
):
    """Stripe isn't called when the feature is off, the method isn't a default, or the data is invalid."""

    settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES = enabled
    _login_admin(client, admin_user)

    _post_default_method(client, stripe_type, stripe_id, is_default=is_default)

    mock_stripe_gateway.prepare_checkout.assert_not_called()


@pytest.fixture
def filter_products():
    """Products covering each zero-value and B2B combination."""
    return {
        "paid_run": ProductFactory.create(price=10),
        "free_run": ProductFactory.create(price=0),
        "b2b_run": ProductFactory.create(
            price=0, purchasable_object=CourseRunFactory.create(b2b_only=True)
        ),
        "paid_program": ProgramProductFactory.create(price=20),
        "b2b_program": ProgramProductFactory.create(
            price=30, purchasable_object=ProgramFactory.create(b2b_only=True)
        ),
        "inactive_free": ProductFactory.create(price=0, is_active=False),
    }


def _changelist_ids(client, params):
    """Return the ids of the products the admin changelist shows for params."""
    response = client.get(reverse("admin:ecommerce_product_changelist"), params)
    assert response.status_code == 200
    return {product.id for product in response.context["cl"].result_list}


@pytest.mark.parametrize(
    ("param", "value", "expected"),
    [
        ("zero_value", "yes", {"free_run", "b2b_run", "inactive_free"}),
        ("zero_value", "no", {"paid_run", "paid_program", "b2b_program"}),
        ("b2b", "yes", {"b2b_run", "b2b_program"}),
        ("b2b", "no", {"paid_run", "free_run", "paid_program", "inactive_free"}),
    ],
)
def test_product_admin_filters(  # noqa: PLR0913
    client, admin_user, filter_products, param, value, expected
):
    """The zero-value and B2B filters show only the matching products."""
    _login_admin(client, admin_user)

    assert _changelist_ids(client, {param: value}) == {
        filter_products[key].id for key in expected
    }


def test_product_admin_filters_all(client, admin_user, filter_products):
    """With no filter selected every product is listed, inactive ones included."""
    _login_admin(client, admin_user)

    assert _changelist_ids(client, {}) == {p.id for p in filter_products.values()}


def test_product_admin_checkout_link(client, admin_user):
    """Each product row links to the checkout URL, opening in a new tab."""
    _login_admin(client, admin_user)
    product = ProductFactory.create()

    response = client.get(reverse("admin:ecommerce_product_changelist"))

    assert (
        f'<a href="/cart/add?product_id={product.id}" target="_blank" '
        'rel="noopener">Checkout</a>'
    ) in response.content.decode()


def test_product_admin_no_cart_link_for_inactive_product(client, admin_user):
    """Inactive products get no checkout link, since checkout skips them."""
    _login_admin(client, admin_user)
    product = ProductFactory.create(is_active=False)

    response = client.get(reverse("admin:ecommerce_product_changelist"))

    assert [row.id for row in response.context["cl"].result_list] == [product.id]
    assert f"product_id={product.id}" not in response.content.decode()


def test_admin_refund_order_post_stripe_pending(client, admin_user, mocker):
    """A Stripe refund that's pending returns to the fulfilled order with a waiting message."""

    _login_admin(client, admin_user)
    order = OrderFactory.create(state=OrderStatus.FULFILLED)
    mocker.patch(
        "ecommerce.admin.refund_order",
        return_value=(True, STRIPE_REFUND_PENDING_MESSAGE),
    )

    response = client.post(
        reverse("refund-order"),
        data={
            "order": str(order.id),
            "_selected_action": str(order.id),
            "refund_reason": "Test refund",
            "refund_amount": "10.00",
            "perform_unenrolls": "on",
        },
    )

    assert response.status_code == 302
    assert response.url == reverse(
        "admin:ecommerce_fulfilledorder_change", args=(order.id,)
    )
    messages = [str(m.message) for m in get_messages(response.wsgi_request)]
    assert len(messages) == 1
    assert "waiting on Stripe" in messages[0]
    assert "unenrollment is in progress" not in messages[0]
