import logging
from decimal import Decimal

import stripe
from django import forms
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from mitol.payment_gateway.api import CartItem, Order, PaymentGateway
from mitol.payment_gateway.constants import (
    MITOL_PAYMENT_GATEWAY_STRIPE,
    STRIPE_PAYMENT_METHOD_TYPES,
)
from mitol.payment_gateway.models import StripePaymentMethodType

log = logging.getLogger(__name__)


class AdminRefundOrderForm(forms.Form):
    _selected_action = forms.CharField(widget=forms.HiddenInput)
    refund_reason = forms.CharField(
        label="Refund reason",
        help_text="The reason for this refund.",
        widget=forms.Textarea(),
        required=True,
    )
    refund_amount = forms.FloatField(
        label="Refund amount", help_text="The amount to be refunded", required=True
    )
    perform_unenrolls = forms.BooleanField(
        label="Unenroll from the purchased course or program", required=False
    )


class StripePaymentMethodTypeAdminForm(forms.ModelForm):
    """
    Admin form for StripePaymentMethodType.

    Edits the Stripe type and ID directly rather than the raw gateway_data, and
    leaves out the gateway field, since the model always saves it as Stripe.
    """

    stripe_type = forms.ChoiceField(
        choices=[(choice, choice.title()) for choice in STRIPE_PAYMENT_METHOD_TYPES],
        help_text=(
            "Custom for a Stripe custom payment method, Builtin for one of Stripe's"
            " own payment methods."
        ),
    )
    stripe_id = forms.CharField(
        max_length=255,
        label="Stripe ID",
        help_text=(
            "The custom payment method type ID (e.g. cpmt_123) for custom methods,"
            " or the Stripe payment method type (e.g. card) for builtin ones."
        ),
    )

    class Meta:
        model = StripePaymentMethodType
        fields = ["name", "stripe_type", "stripe_id", "is_default"]

    def __init__(self, *args, **kwargs):
        """Fill in the Stripe fields from the instance's gateway data."""

        super().__init__(*args, **kwargs)

        if self.instance.pk and isinstance(self.instance.gateway_data, dict):
            self.initial.setdefault("stripe_type", self.instance.stripe_type)
            self.initial.setdefault("stripe_id", self.instance.stripe_id)

    def clean_name(self):
        """
        Make sure the name is unique among Stripe payment methods.

        The unique constraint includes the gateway field, which isn't on this
        form, so Django won't check it for us.
        """

        name = self.cleaned_data["name"]
        duplicates = StripePaymentMethodType.objects.filter(name=name).exclude(
            pk=self.instance.pk
        )
        if duplicates.exists():
            msg = "A Stripe payment method with this name already exists."
            raise ValidationError(msg)

        return name

    def clean(self):
        """
        Check the default payment methods with Stripe before saving a default.

        Whether a set of payment method types works depends on the Stripe
        account and on how the types combine (e.g. us_bank_account can't be
        used alongside custom payment methods), so only Stripe can say. This
        creates a Checkout Session with the defaults that would be in place
        after saving and expires it straight away; if Stripe rejects it, every
        learner's checkout would fail, so the save is refused instead.
        """

        cleaned_data = super().clean()

        if not (
            settings.MITOL_PAYMENT_GATEWAY_STRIPE_ENABLE_PAYMENT_METHOD_TYPES
            and cleaned_data.get("is_default")
            and cleaned_data.get("stripe_type")
            and cleaned_data.get("stripe_id")
        ):
            return cleaned_data

        candidate = StripePaymentMethodType(
            name=cleaned_data.get("name", ""),
            gateway_data={
                "type": cleaned_data["stripe_type"],
                "id": cleaned_data["stripe_id"],
            },
        )
        if candidate.get_validation_errors():
            # Model validation reports these on the form.
            return cleaned_data

        other_defaults = StripePaymentMethodType.objects.filter(
            is_default=True
        ).exclude(pk=self.instance.pk)

        gateway = PaymentGateway.get_gateway_class(MITOL_PAYMENT_GATEWAY_STRIPE)
        probe_order = Order(
            username="payment-method-validation",
            ip_address="127.0.0.1",
            reference="payment-method-validation",
            items=[CartItem(name="Payment method validation", unitprice=Decimal(1))],
        )

        try:
            result = gateway.prepare_checkout(
                probe_order,
                receipt_url="https://example.com/",
                cancel_url="https://example.com/",
                payment_method_types=[*other_defaults.order_by("id"), candidate],
            )
        except stripe.InvalidRequestError as exc:
            msg = (
                "Stripe rejected the default payment methods with this one "
                f"added, so checkout would fail: {exc.user_message or exc}"
            )
            raise ValidationError(msg) from exc
        except stripe.StripeError as exc:
            msg = f"Couldn't check the default payment methods with Stripe: {exc}"
            raise ValidationError(msg) from exc

        try:
            gateway.stripe_client.v1.checkout.sessions.expire(result["payload"].id)
        except stripe.StripeError:
            log.exception(
                "Couldn't expire payment method validation session %s",
                result["payload"].id,
            )

        return cleaned_data

    def _post_clean(self):
        """Copy the Stripe fields onto the instance before the model validates it."""

        if not isinstance(self.instance.gateway_data, dict):
            self.instance.gateway_data = {}

        if "stripe_type" in self.cleaned_data:
            self.instance.stripe_type = self.cleaned_data["stripe_type"]
        if "stripe_id" in self.cleaned_data:
            self.instance.stripe_id = self.cleaned_data["stripe_id"]

        super()._post_clean()

    def _update_errors(self, errors):
        """
        Show the model's gateway_data errors as form-wide errors.

        gateway_data isn't a field on this form, so Django would raise a
        ValueError if we passed those errors through unchanged.
        """

        if hasattr(errors, "error_dict") and "gateway_data" in errors.error_dict:
            error_dict = dict(errors.error_dict)
            gateway_errors = error_dict.pop("gateway_data")
            error_dict[NON_FIELD_ERRORS] = [
                *error_dict.get(NON_FIELD_ERRORS, []),
                *gateway_errors,
            ]
            errors = ValidationError(error_dict)

        super()._update_errors(errors)
