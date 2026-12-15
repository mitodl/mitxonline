from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0044_alter_user_b2b_contracts"),
    ]

    operations = [
        migrations.DeleteModel(
            name="ChangeEmailRequest",
        ),
    ]
