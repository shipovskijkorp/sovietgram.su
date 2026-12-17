import uuid

import django.db.models.deletion
from django.db import migrations, models


def migrate_legacy_shares(apps, schema_editor):
    folder = apps.get_model("messenger", "ChatFolder")
    link = apps.get_model("messenger", "ChatFolderShareLink")
    subscription = apps.get_model("messenger", "ChatFolderShareSubscription")
    alias = schema_editor.connection.alias
    for source in folder.objects.using(alias).exclude(share_token__isnull=True).iterator():
        row = link.objects.using(alias).create(folder_id=source.pk, token=source.share_token, chat_ids=source.shared_chat_ids)
        pending = []
        for recipient in folder.objects.using(alias).filter(imported_source_id=source.pk).iterator():
            pending.append(subscription(folder_id=recipient.pk, link_id=row.pk, seen_chat_ids=source.shared_chat_ids))
            if len(pending) == 500:
                subscription.objects.using(alias).bulk_create(pending)
                pending = []
        subscription.objects.using(alias).bulk_create(pending)


class Migration(migrations.Migration):
    dependencies = [("messenger", "0047_folder_metadata")]
    operations = [
        migrations.CreateModel(
            name="ChatFolderShareLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("token", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("name", models.CharField(blank=True, default="", max_length=64)),
                ("chat_ids", models.JSONField(blank=True, default=list)),
                ("private_chat_ids", models.JSONField(blank=True, default=list)),
                ("folder", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                             related_name="share_links", to="messenger.chatfolder")),
            ],
            options={"ordering": ("pk",)},
        ),
        migrations.CreateModel(
            name="ChatFolderShareSubscription",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("seen_chat_ids", models.JSONField(blank=True, default=list)),
                ("joined_chat_ids", models.JSONField(blank=True, default=list)),
                ("folder", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="followed_links",
                                             to="messenger.chatfolder")),
                ("link", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="subscriptions",
                                           to="messenger.chatfoldersharelink")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("folder", "link"), name="sg_folder_one_link_subscription")]},
        ),
        migrations.RunPython(migrate_legacy_shares, migrations.RunPython.noop),
    ]
