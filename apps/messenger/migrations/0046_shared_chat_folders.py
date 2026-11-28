from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("messenger", "0045_comment_media_search_reactions")]
    operations = [
        migrations.AddField(model_name="chatfolder", name="share_token", field=models.UUIDField(blank=True, editable=False, null=True, unique=True)),
        migrations.AddField(model_name="chatfolder", name="shared_name", field=models.CharField(blank=True, default="", editable=False, max_length=32)),
        migrations.AddField(model_name="chatfolder", name="shared_chat_ids", field=models.JSONField(blank=True, default=list, editable=False)),
        migrations.AddField(model_name="chatfolder", name="imported_source_id", field=models.PositiveBigIntegerField(blank=True, editable=False, null=True)),
        migrations.AddConstraint(model_name="chatfolder", constraint=models.UniqueConstraint(fields=("owner", "imported_source_id"), name="sg_folder_one_import")),
        migrations.AlterField(model_name="communitymembershipevent", name="source", field=models.CharField(max_length=20, choices=[
            ("created", "Создание сообщества"),
            ("initial_add", "Добавление при создании"),
            ("manual_add", "Добавление администратором"),
            ("public", "Публичный адрес"),
            ("directory", "Каталог сообществ"),
            ("folder", "Общая папка чатов"),
            ("invite", "Ссылка-приглашение"),
            ("approval", "Одобренная заявка"),
            ("leave", "Самостоятельный выход"),
            ("removed", "Удаление участника"),
            ("banned", "Блокировка"),
            ("account_deleted", "Удаление аккаунта"),
        ])),
    ]
