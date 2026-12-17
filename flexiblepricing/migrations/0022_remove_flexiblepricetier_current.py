from django.db import migrations

TABLE = "flexiblepricing_flexiblepricetier"


class Migration(migrations.Migration):
    """
    Stop using FlexiblePriceTier.current without dropping the column yet.

    Release 1 (this migration): the model forgets the field, and the column gets
    a database default of true so inserts from the new code still satisfy its
    NOT NULL constraint while old pods are still running.
    Release 2 (a follow-up migration): drop the column once nothing reads it.
    """

    dependencies = [
        ("flexiblepricing", "0021_alter_flexiblepricingrequestsubmission_form_data"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="flexiblepricetier",
                    name="current",
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql=f'ALTER TABLE {TABLE} ALTER COLUMN "current" SET DEFAULT true',
                    reverse_sql=f'ALTER TABLE {TABLE} ALTER COLUMN "current" DROP DEFAULT',
                ),
            ],
        ),
    ]
