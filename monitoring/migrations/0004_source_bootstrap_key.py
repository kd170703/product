from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0003_indicator_deleted_at_indicator_deleted_by_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="source",
            name="bootstrap_key",
            field=models.CharField(blank=True, editable=False, max_length=50, null=True, unique=True),
        ),
    ]
