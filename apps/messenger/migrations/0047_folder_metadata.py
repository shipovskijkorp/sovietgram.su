from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("messenger", "0046_shared_chat_folders")]

    operations = [
        migrations.AddField(
            model_name="chatfolder", name="icon",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="chatfolder", name="color",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]
