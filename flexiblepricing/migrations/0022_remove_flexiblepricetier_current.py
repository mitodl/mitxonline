from django.db import migrations
from django.utils import timezone


def expire_discounts_of_inactive_tiers(apps, schema_editor):
    """
    Without `current`, a tier is only retired by its discount's expiration date.
    Expire the discounts of inactive tiers, unless an active tier shares them.
    """
    FlexiblePriceTier = apps.get_model("flexiblepricing", "FlexiblePriceTier")
    Discount = apps.get_model("ecommerce", "Discount")

    active_discount_ids = FlexiblePriceTier.objects.filter(current=True).values(
        "discount_id"
    )
    Discount.objects.filter(
        flexible_price_tiers__current=False,
        expiration_date=None,
    ).exclude(id__in=active_discount_ids).update(expiration_date=timezone.now())


class Migration(migrations.Migration):
    dependencies = [
        ("ecommerce", "0058_backfill_discount_b2b_contract"),
        ("flexiblepricing", "0021_alter_flexiblepricingrequestsubmission_form_data"),
    ]

    operations = [
        migrations.RunPython(
            expire_discounts_of_inactive_tiers, migrations.RunPython.noop
        ),
        migrations.RemoveField(
            model_name="flexiblepricetier",
            name="current",
        ),
    ]
