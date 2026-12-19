from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0022_comrades"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="platform_suspension_was_active",
            field=models.BooleanField(editable=False, null=True),
        ),
    ]
