"""MITx Online serializers"""

from rest_framework import serializers
from wagtail.rich_text import expand_db_html


class WriteableSerializerMethodField(serializers.SerializerMethodField):
    """
    A SerializerMethodField which has been marked as not read_only so that submitted data passed validation.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.read_only = False

    def to_internal_value(self, data):
        return data


class DecimalMethodField(serializers.DecimalField):
    """
    A read-only DecimalField whose value is what the serializer's
    `get_<field_name>` method returns.

    A SerializerMethodField returns its method's Decimal as it is, and DRF's JSON
    encoder writes a bare Decimal as a float. This sends the Decimal as a
    string, as a DecimalField on a model field does, and is documented as one.
    """

    def __init__(self, **kwargs):
        super().__init__(source="*", read_only=True, **kwargs)

    def to_representation(self, instance):
        amount = getattr(self.parent, f"get_{self.field_name}")(instance)
        return None if amount is None else super().to_representation(amount)


class StrictFieldsSerializer(serializers.Serializer):
    """A serializer that validates that only fields defined on the serializer are used"""

    def validate(self, data):
        """
        Validate that the only fields that are being passed are the ones defined by the serializer
        """
        data = super().validate(data)

        # because we allow the data to be serialized right into the database
        # we need to ensure there are no fields being passed that we haven't specified above
        if hasattr(self, "initial_data"):
            unknown_keys = set(self.initial_data.keys()) - set(self.fields.keys())
            if unknown_keys:
                raise ValidationError(dict.fromkeys(unknown_keys, "Invalid field"))  # noqa: F821

        return data


class RichTextSerializer(serializers.CharField):
    def to_representation(self, instance):
        representation = super().to_representation(instance)
        return expand_db_html(representation)
