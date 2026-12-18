from datetime import timedelta
from pathlib import Path
import unicodedata
from uuid import uuid4

from django.conf import settings
from django.db import models, router, transaction
from django.utils import timezone
from django.utils.text import slugify


def message_attachment_path(instance, filename):
    extension = Path(filename).suffix.lower()[:12]
    now = timezone.now()
    return f"messages/{instance.message.chat_id}/{now:%Y/%m}/{uuid4().hex}{extension}"


def scheduled_attachment_path(instance, filename):
    # Already protected by the messages namespace on Nginx and Django.
    extension = Path(filename).suffix.lower()[:12]
    now = timezone.now()
    return f"messages/{instance.scheduled.chat_id}/{now:%Y/%m}/{uuid4().hex}{extension}"


def comment_attachment_path(instance, filename):
    extension = Path(filename).suffix.lower()[:12]
    now = timezone.now()
    return f"messages/comments/{instance.comment.post.chat_id}/{now:%Y/%m}/{uuid4().hex}{extension}"


def saved_gif_path(instance, filename):
    # The existing private messages namespace is denied by both Nginx
    # and Django's debug media routes. Access always goes through gifs.py.
    return f"messages/gifs/{instance.owner_id}/{uuid4().hex}.gif"


def chat_avatar_path(instance, filename):
    extension = Path(filename).suffix.lower()[:12]
    return f"chat_avatars/{instance.pk or 'new'}/{uuid4().hex}{extension}"


class Contact(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contact_links",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contact_of",
    )
    alias = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.UniqueConstraint(fields=("owner", "user"), name="unique_contact"),
        ]

    def __str__(self):
        return f"{self.owner} -> {self.user}"


def community_search_key(*values):
    return unicodedata.normalize("NFKC", " ".join(str(value or "") for value in values)).casefold()


class Chat(models.Model):
    class Type(models.TextChoices):
        PRIVATE = "private", "Личный чат"
        GROUP = "group", "Группа"
        CHANNEL = "channel", "Канал"

    type = models.CharField(
        max_length=16,
        choices=Type.choices,
        default=Type.PRIVATE,
        db_index=True,
    )
    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="ChatParticipant",
        related_name="messenger_chats",
    )
    direct_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    title = models.CharField(max_length=120, blank=True, default="")
    username = models.CharField(max_length=64, unique=True, null=True, blank=True)
    private_address = models.CharField(max_length=64, null=True, blank=True, editable=False)
    description = models.TextField(max_length=500, blank=True, default="")
    directory_search_key = models.TextField(blank=True, default="", editable=False)
    avatar = models.ImageField(upload_to=chat_avatar_path, blank=True)
    history_visible_to_new_members = models.BooleanField(default=True)
    protect_content = models.BooleanField(default=False)
    members_can_send_messages = models.BooleanField(default=True)
    members_can_send_media = models.BooleanField(default=True)
    # None preserves the legacy "all media kinds" permission.
    members_allowed_media = models.JSONField(null=True, blank=True, default=None)
    members_can_send_links = models.BooleanField(default=True)
    members_can_add_members = models.BooleanField(default=False)
    members_can_pin_messages = models.BooleanField(default=False)
    slow_mode_seconds = models.PositiveSmallIntegerField(default=0)
    # NULL allows the full current reaction catalog; [] disables new reactions.
    allowed_reactions = models.JSONField(default=None, null=True, blank=True)
    signatures_enabled = models.BooleanField(default=False)
    comments_enabled = models.BooleanField(default=False)
    platform_public_restricted = models.BooleanField(default=False, editable=False)
    auto_delete_seconds = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ("-updated_at", "-id")
        constraints = [
            models.UniqueConstraint(fields=("type", "private_address"), name="sg_unique_private_chat_address"),
            models.CheckConstraint(condition=models.Q(platform_public_restricted=False) | models.Q(username__isnull=True), name="sg_chat_public_restriction"),
        ]

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or {"title", "username", "description"}.intersection(fields):
            self.directory_search_key = community_search_key(self.title, self.username, self.description)
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {"directory_search_key"}
        if (self.type in {self.Type.GROUP, self.Type.CHANNEL} and not self.username
                and not self.private_address and (fields is None or {"type", "username"}.intersection(fields))):
            from apps.accounts.identity import lock_identity_namespace

            using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
            with transaction.atomic(using=using):
                lock_identity_namespace(using=using)
                self.private_address = self._allocate_private_address(using)
                if fields is not None:
                    kwargs["update_fields"] = set(kwargs["update_fields"]) | {"private_address"}
                kwargs["using"] = using
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)

    def _allocate_private_address(self, using):
        candidate = "" if self.platform_public_restricted else slugify(self.title.casefold(), allow_unicode=True)[:64].rstrip("-_")
        queryset = type(self).objects.using(using).filter(type=self.type).exclude(pk=self.pk)
        while not candidate or queryset.filter(
            models.Q(private_address=candidate) | models.Q(username__iexact=candidate),
        ).exists():
            # Alternate complete ID, not a suffix or a public handle.
            candidate = uuid4().hex
        return candidate

    def __str__(self):
        return f"Chat {self.pk}"


class ChatParticipant(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Владелец"
        ADMIN = "admin", "Администратор"
        MEMBER = "member", "Участник"

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chat_memberships",
    )
    role = models.CharField(
        max_length=16,
        choices=Role.choices,
        default=Role.MEMBER,
        db_index=True,
    )
    # None preserves full privileges for existing administrators; [] is explicitly no privileges.
    admin_permissions = models.JSONField(default=None, null=True, blank=True)
    admin_title = models.CharField(max_length=32, blank=True, default="")
    can_see_pre_join_history = models.BooleanField(default=True)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_read_message = models.ForeignKey(
        "Message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="read_by_memberships",
    )
    # A durable read cursor survives deletion/expiry of the referenced message.
    read_through_id = models.PositiveBigIntegerField(default=0)
    # A personal reminder, independent of the real read receipt cursor.
    marked_unread_at = models.DateTimeField(null=True, blank=True)
    is_pinned = models.BooleanField(default=False)
    # Personal order within the current folder, independent of message activity.
    pin_order = models.PositiveBigIntegerField(default=0)
    is_archived = models.BooleanField(default=False)
    is_muted = models.BooleanField(default=False)
    muted_until = models.DateTimeField(null=True, blank=True)
    is_hidden = models.BooleanField(default=False, db_index=True)
    cleared_before_message_id = models.PositiveBigIntegerField(default=0)
    draft_text = models.TextField(blank=True, default="", max_length=4096)
    draft_updated_at = models.DateTimeField(null=True, blank=True)
    draft_reply_id = models.PositiveBigIntegerField(null=True, blank=True)
    draft_quote = models.CharField(max_length=88, blank=True, default="")
    last_typing_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("chat", "user"), name="unique_chat_participant"),
            models.CheckConstraint(condition=models.Q(role__in=("owner", "admin")) | models.Q(admin_title=""), name="sg_admin_title_role"),
        ]

    @property
    def notifications_muted(self):
        return bool(
            self.is_muted
            and (self.muted_until is None or self.muted_until > timezone.now())
        )

    def __str__(self):
        return f"{self.user} in {self.chat}"


class Message(models.Model):
    class SpecialType(models.TextChoices):
        NONE = "", "Обычное сообщение"
        POLL = "poll", "Опрос"
        TODO = "todo", "Список задач"
        ARTICLE = "article", "Статья"
        LOCATION = "location", "Геопозиция"

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_messages",
    )
    text = models.TextField(blank=True, max_length=4096)
    reply_to = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
    )
    # Source offset, length and SHA-256; not a duplicated copy of private text.
    reply_quote = models.CharField(max_length=88, blank=True, default="")
    forwarded_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="forwarded_copies",
    )
    forwarded_from_name = models.CharField(max_length=300, blank=True, default="")
    forwarded_from_username = models.CharField(max_length=150, blank=True, default="")
    signature_name = models.CharField(max_length=300, blank=True, default="")
    sender_title = models.CharField(max_length=32, blank=True, default="", editable=False)
    special_type = models.CharField(
        max_length=16,
        choices=SpecialType.choices,
        blank=True,
        default=SpecialType.NONE,
        db_index=True,
    )
    special_data = models.JSONField(blank=True, default=dict)
    is_deleted = models.BooleanField(default=False, db_index=True)
    silent = models.BooleanField(default=False)
    comments_closed = models.BooleanField(default=False)
    reaction_version = models.PositiveBigIntegerField(default=0)
    reaction_changed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    def save(self, *args, **kwargs):
        if self._state.adding and self.chat_id and self.sender_id:
            if self.chat.type == Chat.Type.GROUP or (self.chat.type == Chat.Type.CHANNEL and self.signature_name):
                self.sender_title = ChatParticipant.objects.filter(
                    chat_id=self.chat_id, user_id=self.sender_id, is_hidden=False,
                    role__in=(ChatParticipant.Role.OWNER, ChatParticipant.Role.ADMIN),
                ).values_list("admin_title", flat=True).first() or ""
            else:
                self.sender_title = ""
        if self._state.adding and self.expires_at is None and self.chat_id:
            seconds = int(getattr(self.chat, "auto_delete_seconds", 0) or 0)
            if seconds > 0:
                self.expires_at = timezone.now() + timedelta(seconds=seconds)
        super().save(*args, **kwargs)

    class Meta:
        ordering = ("id",)

    @property
    def reply_quote_text(self):
        from .quotes import resolve_quote

        if not self.reply_to_id or not self.reply_quote:
            return ""
        return resolve_quote(self.reply_to, self.reply_quote)

    @property
    def sync_revision(self):
        # Integer microseconds, safely representable by JS Number for the
        # lifetime of this application. Avoid lossy millisecond Date parsing.
        return int(self.updated_at.timestamp()) * 1_000_000 + self.updated_at.microsecond

    @property
    def preview(self):
        if self.is_deleted:
            return "Сообщение удалено"
        if self.special_type == self.SpecialType.POLL:
            question = " ".join(str(self.special_data.get("question", "")).split())
            return f"Опрос: {question}" if question else "Опрос"
        if self.special_type == self.SpecialType.TODO:
            title = " ".join(str(self.special_data.get("title", "")).split())
            return f"Список задач: {title}" if title else "Список задач"
        if self.special_type == self.SpecialType.ARTICLE:
            title = " ".join(str(self.special_data.get("title", "")).split())
            return title or "Статья"
        if self.special_type == self.SpecialType.LOCATION:
            label = " ".join(str(self.special_data.get("label", "")).split())
            return f"Геопозиция: {label}" if label else "Геопозиция"
        compact = " ".join(self.text.split())
        if compact:
            return compact
        attachment = self.attachments.first()
        if not attachment:
            return "Сообщение"
        return {
            MessageAttachment.Kind.IMAGE: "Фото",
            MessageAttachment.Kind.VIDEO: "Видео",
            MessageAttachment.Kind.VIDEO_NOTE: "Видеокружок",
            MessageAttachment.Kind.AUDIO: "Аудио",
            MessageAttachment.Kind.VOICE: "Голосовое сообщение",
            MessageAttachment.Kind.STICKER: "Стикер",
        }.get(attachment.kind, "Файл")

    def __str__(self):
        return self.preview[:80]


class ChannelPostView(models.Model):
    """A unique authenticated account viewing a channel publication."""

    post = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="channel_views")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="channel_post_views",
    )
    # NULL only for legacy views that were recorded before timestamps existed.
    viewed_at = models.DateTimeField(default=timezone.now, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("post", "user"), name="sg_channel_post_view_once"),
        ]
        indexes = [models.Index(fields=("post", "viewed_at"), name="sg_post_view_date_idx")]


class MessageHiddenForUser(models.Model):
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="hidden_for_users",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="hidden_chat_messages",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("message", "user"),
                name="unique_hidden_message_for_user",
            ),
        ]

    def __str__(self):
        return f"{self.user} hides message {self.message_id}"


class MessageAttachment(models.Model):
    class Kind(models.TextChoices):
        IMAGE = "image", "Изображение"
        VIDEO = "video", "Видео"
        VIDEO_NOTE = "video_note", "Видеокружок"
        AUDIO = "audio", "Аудио"
        VOICE = "voice", "Голосовое сообщение"
        STICKER = "sticker", "Стикер"
        FILE = "file", "Файл"

    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=message_attachment_path)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.FILE)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=127, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    waveform = models.JSONField(default=list, blank=True)
    is_spoiler = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.original_name


class VoiceMessagePlayback(models.Model):
    attachment = models.ForeignKey(
        MessageAttachment,
        on_delete=models.CASCADE,
        related_name="voice_playbacks",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="voice_message_playbacks",
    )
    played_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("attachment", "user"),
                name="unique_voice_playback_per_user",
            ),
        ]
        ordering = ("-played_at", "-id")

    def __str__(self):
        return f"{self.user} played voice attachment {self.attachment_id}"


class PinnedMessage(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="pinned_messages")
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="pin_records")
    pinned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="pinned_chat_messages",
    )
    pinned_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-pinned_at", "-id")
        constraints = [
            models.UniqueConstraint(fields=("chat", "message"), name="unique_pinned_message"),
        ]

    def __str__(self):
        return f"Pinned {self.message_id} in {self.chat_id}"


class ChatInviteLink(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="invite_links")
    token = models.CharField(max_length=64, unique=True, db_index=True)
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_chat_invite_links",
    )
    name = models.CharField(max_length=64, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    usage_limit = models.PositiveIntegerField(null=True, blank=True)
    usage_count = models.PositiveIntegerField(default=0)
    requires_approval = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")

    @property
    def is_active(self):
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= timezone.now():
            return False
        if self.usage_limit is not None and self.usage_count >= self.usage_limit:
            return False
        return True

    def __str__(self):
        return f"Invite for {self.chat_id}: {self.name or self.token[:8]}"


class CommunityMembershipEvent(models.Model):
    """Membership transitions without user IDs or invite tokens."""

    class Source(models.TextChoices):
        CREATED = "created", "Создание сообщества"
        INITIAL_ADD = "initial_add", "Добавление при создании"
        MANUAL_ADD = "manual_add", "Добавление администратором"
        PUBLIC = "public", "Публичный адрес"
        DIRECTORY = "directory", "Каталог сообществ"
        FOLDER = "folder", "Общая папка чатов"
        INVITE = "invite", "Ссылка-приглашение"
        APPROVAL = "approval", "Одобренная заявка"
        LEAVE = "leave", "Самостоятельный выход"
        REMOVED = "removed", "Удаление участника"
        BANNED = "banned", "Блокировка"
        ACCOUNT_DELETED = "account_deleted", "Удаление аккаунта"

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="membership_events")
    source = models.CharField(max_length=20, choices=Source.choices)
    invite_id = models.PositiveBigIntegerField(null=True, blank=True)
    count = models.PositiveIntegerField(default=1)
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [models.Index(fields=("chat", "occurred_at"), name="sg_member_event_chat_time")]
        constraints = [models.CheckConstraint(condition=models.Q(count__gt=0), name="sg_member_event_positive")]


class ChatAdminLog(models.Model):
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="admin_log")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="chat_admin_actions",
    )
    action = models.CharField(max_length=64, db_index=True)
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="chat_admin_actions_targeting",
    )
    description = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self):
        return f"{self.chat_id}: {self.description}"


class MessageSendReceipt(models.Model):
    """Idempotency receipt; survives deletion of the original message."""

    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="message_send_receipts",
    )
    client_id = models.UUIDField()
    request_digest = models.CharField(max_length=64)
    message = models.ForeignKey(
        Message, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="send_receipts",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("sender", "client_id"), name="unique_message_send_receipt"),
        ]


class MessageReaction(models.Model):
    """Distinct emoji reactions; posting is capped per user and message."""

    MAX_PER_USER = 3

    class Emoji(models.TextChoices):
        THUMBS_UP = "👍", "Нравится"
        HEART = "❤️", "Любовь"
        FIRE = "🔥", "Огонь"
        LAUGH = "😂", "Смешно"
        SURPRISE = "😮", "Удивление"
        THUMBS_DOWN = "👎", "Не нравится"
        PARTY = "🎉", "Праздник"
        CLAP = "👏", "Аплодисменты"
        THINKING = "🤔", "Задумался"
        CRY = "😢", "Грустно"
        ANGRY = "😡", "Злость"
        HEART_EYES = "😍", "Восхищение"
        WINK = "😉", "Подмигивание"
        COOL = "😎", "Круто"
        SALUTE = "🫡", "Салют"
        OK = "👌", "Отлично"
        HUNDRED = "💯", "Сто процентов"
        PRAY = "🙏", "Спасибо"
        SKULL = "💀", "Череп"
        CLOWN = "🤡", "Клоун"
        FACEPALM = "🤦", "Фейспалм"
        POPCORN = "🍿", "Попкорн"
        ROCKET = "🚀", "Ракета"
        CHECK = "✅", "Согласен"

    message = models.ForeignKey(
        Message, on_delete=models.CASCADE, related_name="reactions",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="message_reactions",
    )
    emoji = models.CharField(max_length=8, choices=Emoji.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("message", "user", "emoji"), name="sg_unique_message_user_emoji"),
        ]


class ScheduledMessage(models.Model):
    """Private outbox. A Message ID is allocated only at actual delivery."""

    class Status(models.TextChoices):
        PENDING = "pending", "Запланировано"
        FAILED = "failed", "Не отправлено"
        SENT = "sent", "Отправлено"
        CANCELED = "canceled", "Отменено"

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="scheduled_messages")
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scheduled_messages",
    )
    client_id = models.UUIDField()
    request_digest = models.CharField(max_length=64)
    text = models.TextField(blank=True, max_length=4096)
    special_type = models.CharField(max_length=16, choices=Message.SpecialType.choices, blank=True, default="")
    special_data = models.JSONField(default=dict, blank=True)
    # Private immutable snapshot; deletion of a sticker pack cannot invalidate a scheduled send.
    sticker_source_id = models.PositiveBigIntegerField(null=True, blank=True)
    sticker_image = models.BinaryField(default=bytes, blank=True)
    # Keep the original ID even if the referenced message is removed.
    reply_message_id = models.PositiveBigIntegerField(null=True, blank=True)
    reply_quote = models.CharField(max_length=88, blank=True, default="")
    silent = models.BooleanField(default=False)
    scheduled_for = models.DateTimeField()
    next_attempt_at = models.DateTimeField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    error = models.CharField(max_length=300, blank=True, default="")
    revision = models.PositiveBigIntegerField(default=1)
    delivered_message = models.ForeignKey(
        Message, on_delete=models.SET_NULL, null=True, blank=True, related_name="scheduled_sources",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("sender", "client_id"), name="unique_scheduled_send_key"),
        ]
        indexes = [
            models.Index(fields=("status", "next_attempt_at", "id"), name="sg_sched_due_idx"),
            models.Index(fields=("sender", "chat", "status"), name="sg_sched_owner_idx"),
        ]


class ScheduledAttachment(models.Model):
    """Private file snapshot owned by an undelivered ScheduledMessage."""
    scheduled = models.ForeignKey(ScheduledMessage, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=scheduled_attachment_path)
    kind = models.CharField(max_length=16, choices=MessageAttachment.Kind.choices, default=MessageAttachment.Kind.FILE)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=127, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    waveform = models.JSONField(default=list, blank=True)
    is_spoiler = models.BooleanField(default=False)

    class Meta:
        ordering = ("pk",)


class ChatFolder(models.Model):
    """A personal saved chat filter; never changes chat membership or history."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_folders")
    name = models.CharField(max_length=32)
    icon = models.CharField(max_length=16, default="", blank=True)
    color = models.PositiveSmallIntegerField(null=True, blank=True)
    position = models.PositiveIntegerField(default=0)
    revision = models.PositiveBigIntegerField(default=1)
    categories = models.JSONField(default=list, blank=True)
    included_chat_ids = models.JSONField(default=list, blank=True)
    excluded_chat_ids = models.JSONField(default=list, blank=True)
    pinned_chat_ids = models.JSONField(default=list, blank=True)
    exclude_muted = models.BooleanField(default=False)
    exclude_read = models.BooleanField(default=False)
    exclude_archived = models.BooleanField(default=False)
    share_token = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    shared_name = models.CharField(max_length=32, blank=True, default="", editable=False)
    shared_chat_ids = models.JSONField(default=list, blank=True, editable=False)
    imported_source_id = models.PositiveBigIntegerField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ("position", "pk")
        constraints = [models.UniqueConstraint(fields=("owner", "imported_source_id"), name="sg_folder_one_import")]
        indexes = [models.Index(fields=("owner", "position"), name="sg_folder_owner_pos")]


class StickerPack(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sticker_packs")
    name = models.CharField(max_length=48)
    share_token = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    catalog_published_at = models.DateTimeField(null=True, blank=True, db_index=True, editable=False)
    # A local snapshot, independent of deletion/revocation of the source.
    # Do not expose the source ID or token to recipients' public profiles.
    source_pack_id = models.PositiveBigIntegerField(null=True, blank=True, editable=False, db_index=True)
    source_share_token = models.UUIDField(null=True, blank=True, editable=False)
    auto_update_at = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    auto_update_error = models.CharField(max_length=180, blank=True, default="", editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)
        constraints = [
            models.UniqueConstraint(fields=("owner", "source_pack_id"), name="sg_one_imported_sticker_pack"),
        ]


class Sticker(models.Model):
    pack = models.ForeignKey(StickerPack, on_delete=models.CASCADE, related_name="stickers")
    emoji = models.CharField(max_length=24, blank=True, default="")
    # Bounded, normalized small WebP assets. Cascading deletes need no file cleanup.
    image = models.BinaryField()
    is_favorite = models.BooleanField(default=False)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)


class SavedGif(models.Model):
    """Independent, bounded copy in an account's GIF library."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_gifs")
    file = models.FileField(upload_to=saved_gif_path)
    digest = models.CharField(max_length=64, editable=False)
    size = models.PositiveBigIntegerField(default=0, editable=False)
    name = models.CharField(max_length=80)
    tags = models.CharField(max_length=160, blank=True, default="")
    search_key = models.CharField(max_length=512, editable=False, default="")
    favorite = models.BooleanField(default=False)
    can_publish = models.BooleanField(default=False, editable=False)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [models.UniqueConstraint(fields=("owner", "digest"), name="sg_gif_owner_digest")]


class ChatJoinRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "На рассмотрении"
        APPROVED = "approved", "Одобрена"
        REJECTED = "rejected", "Отклонена"
        CANCELED = "canceled", "Отменена"

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="join_requests")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_join_requests")
    invite = models.ForeignKey(ChatInviteLink, on_delete=models.CASCADE, related_name="join_requests")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="decided_join_requests")

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [models.UniqueConstraint(fields=("chat", "user"), name="unique_chat_join_request")]
        indexes = [models.Index(fields=("chat", "status", "created_at"), name="sg_join_chat_status_idx")]


class ChatMemberModeration(models.Model):
    """Community-local sanctions survive membership removal and rejoining."""
    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name="member_moderation")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="community_moderation")
    banned = models.BooleanField(default=False)
    denied_permissions = models.JSONField(default=list, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=200, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="community_moderation_actions")

    class Meta:
        ordering = ("-updated_at", "-pk")
        constraints = [models.UniqueConstraint(fields=("chat", "user"), name="unique_chat_member_moderation")]
        indexes = [models.Index(fields=("chat", "banned", "expires_at"), name="sg_chat_moderation_idx")]


class ChannelComment(models.Model):
    """A discussion belonging to exactly one channel publication."""
    post = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="channel_comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="channel_comments")
    client_id = models.UUIDField()
    request_digest = models.CharField(max_length=64, blank=True, default="", editable=False)
    text = models.TextField(max_length=4096, blank=True)
    search_key = models.TextField(blank=True, default="", editable=False)
    reply_to = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="replies")
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("id",)
        constraints = [
            models.UniqueConstraint(fields=("post", "author", "client_id"), name="sg_comment_send_once"),
        ]
        indexes = [models.Index(fields=("post", "is_deleted", "id"), name="sg_comment_post_visible_idx")]

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or {"text", "is_deleted"}.intersection(fields):
            self.search_key = "" if self.is_deleted else community_search_key(self.text)
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {"search_key"}
        super().save(*args, **kwargs)


class ChannelCommentReaction(models.Model):
    comment = models.ForeignKey(ChannelComment, on_delete=models.CASCADE, related_name="reactions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="comment_reactions")
    emoji = models.CharField(max_length=8, choices=MessageReaction.Emoji.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("comment", "user", "emoji"), name="sg_comment_user_emoji")]


class ChannelCommentAttachment(models.Model):
    comment = models.ForeignKey(ChannelComment, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=comment_attachment_path)
    kind = models.CharField(max_length=16, choices=[("image", "Изображение"), ("video", "Видео")])
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=127)
    size = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("pk",)



class ChatFolderShareLink(models.Model):
    """An independently revocable capability for explicitly selected communities."""

    folder = models.ForeignKey(ChatFolder, on_delete=models.CASCADE, related_name="share_links")
    token = models.UUIDField(default=uuid4, unique=True, editable=False)
    name = models.CharField(max_length=64, blank=True, default="")
    chat_ids = models.JSONField(default=list, blank=True)
    # A public chat must not acquire private access just by changing visibility.
    private_chat_ids = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ("pk",)


class ChatFolderShareSubscription(models.Model):
    folder = models.ForeignKey(ChatFolder, on_delete=models.CASCADE, related_name="followed_links")
    link = models.ForeignKey(ChatFolderShareLink, on_delete=models.CASCADE, related_name="subscriptions")
    seen_chat_ids = models.JSONField(default=list, blank=True)
    joined_chat_ids = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("folder", "link"), name="sg_folder_one_link_subscription")]
