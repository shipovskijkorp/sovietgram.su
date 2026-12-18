import json
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from PIL import Image, UnidentifiedImageError

from apps.accounts.identity import unavailable

from .models import Chat


MAX_ATTACHMENTS = 10
MAX_FILE_SIZE = 25 * 1024 * 1024
MAX_TOTAL_SIZE = 100 * 1024 * 1024
MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".mp4", ".webm", ".mov", ".m4v",
}
AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".wav", ".flac", ".opus",
}
VOICE_EXTENSIONS = {".webm", ".ogg", ".oga", ".opus", ".m4a"}
AUDIO_CONTENT_TYPES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/x-m4a",
    "audio/aac",
    "audio/x-aac",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/flac",
    "audio/x-flac",
    "audio/opus",
}
VOICE_CONTENT_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/opus",
    "audio/mp4",
    "video/webm",
    "application/octet-stream",
}
MAX_VOICE_DURATION_MS = 100 * 60 * 1000
MAX_VIDEO_NOTE_DURATION_MS = 60 * 1000
VIDEO_NOTE_CONTENT_TYPES = {".webm": "video/webm", ".mp4": "video/mp4"}
MAX_VOICE_WAVEFORM_SAMPLES = 96
IMAGE_FORMATS = {
    ".png": {"PNG"},
    ".jpg": {"JPEG"},
    ".jpeg": {"JPEG"},
    ".webp": {"WEBP"},
}
# GIF is allowed in messages, not in profile/community avatars.
MESSAGE_IMAGE_FORMATS = {**IMAGE_FORMATS, ".gif": {"GIF"}}
MEDIA_CONTENT_TYPES = {
    ".gif": {"image/gif"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".webp": {"image/webp"},
    ".mp4": {"video/mp4"},
    ".webm": {"video/webm"},
    ".mov": {"video/quicktime"},
    ".m4v": {"video/x-m4v", "video/mp4"},
}
MAX_IMAGE_DIMENSION = 12_000
MAX_IMAGE_PIXELS = 40_000_000
MAX_GIF_DIMENSION = 4096
MAX_GIF_FRAME_PIXELS = 4_000_000
MAX_GIF_FRAMES = 300
MAX_GIF_TOTAL_PIXELS = 80_000_000


def _validate_gif_frames(image):
    # Decode actual frames, not just the GIF header. Cap decompressed work
    # before loading each frame, and do not scan an unbounded n_frames.
    total_pixels = 0
    for index in range(MAX_GIF_FRAMES + 1):
        try:
            image.seek(index)
        except EOFError:
            if index == 0:
                raise forms.ValidationError("GIF не содержит кадров.")
            return
        width, height = image.size
        pixels = width * height
        total_pixels += pixels
        if (
            index >= MAX_GIF_FRAMES
            or width > MAX_GIF_DIMENSION or height > MAX_GIF_DIMENSION
            or pixels > MAX_GIF_FRAME_PIXELS
            or total_pixels > MAX_GIF_TOTAL_PIXELS
        ):
            raise forms.ValidationError(
                "GIF слишком сложный: максимум 300 кадров, 4096 пикселей по стороне, "
                "4 мегапикселя на кадр и 80 мегапикселей суммарно."
            )
        image.load()


def _validate_inline_image(uploaded, extension):
    original_position = uploaded.tell() if hasattr(uploaded, "tell") else 0
    try:
        with Image.open(uploaded) as image:
            width, height = image.size
            image_format = (image.format or "").upper()
            if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
                raise forms.ValidationError(
                    f"Сторона изображения не должна превышать {MAX_IMAGE_DIMENSION} пикселей."
                )
            if width * height > MAX_IMAGE_PIXELS:
                raise forms.ValidationError(
                    f"Изображение не должно превышать {MAX_IMAGE_PIXELS // 1_000_000} мегапикселей."
                )
            if image_format not in MESSAGE_IMAGE_FORMATS.get(extension, set()):
                raise forms.ValidationError(
                    "Расширение изображения не соответствует его реальному формату."
                )
            if extension == ".gif":
                _validate_gif_frames(image)
            else:
                image.verify()
    except forms.ValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, EOFError, SyntaxError, Image.DecompressionBombError):
        raise forms.ValidationError("Файл не является корректным поддерживаемым изображением.")
    finally:
        if hasattr(uploaded, "seek"):
            uploaded.seek(original_position)


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_file_clean(item, initial) for item in data]
        result = single_file_clean(data, initial)
        return [result] if result else []


class MessageForm(forms.Form):
    MODE_MEDIA = "media"
    MODE_FILE = "file"
    MODE_AUDIO = "audio"
    MODE_VOICE = "voice"
    MODE_VIDEO_NOTE = "video_note"

    text = forms.CharField(required=False, max_length=4096, strip=False)
    silent = forms.BooleanField(required=False)
    compress_images = forms.BooleanField(required=False)
    media_spoiler = forms.BooleanField(required=False)
    sticker_id = forms.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    reply_to = forms.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    reply_quote = forms.CharField(required=False, max_length=1024, strip=False)
    attachment_mode = forms.ChoiceField(
        required=False,
        choices=(
            (MODE_MEDIA, "Медиа"),
            (MODE_FILE, "Файл"),
            (MODE_AUDIO, "Музыка"),
            (MODE_VOICE, "Голосовое сообщение"),
            (MODE_VIDEO_NOTE, "Видеокружок"),
        ),
        initial=MODE_MEDIA,
    )
    attachments = MultipleFileField(required=False)
    voice_duration_ms = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=MAX_VOICE_DURATION_MS,
    )
    voice_waveform = forms.CharField(required=False, max_length=4096)
    video_note_duration_ms = forms.IntegerField(required=False, min_value=200,
                                               max_value=MAX_VIDEO_NOTE_DURATION_MS)

    def clean_text(self):
        text = self.cleaned_data.get("text", "")
        # Preserve indentation and Markdown hard breaks, but reject whitespace-only text.
        return text if text.strip() else ""

    def clean_attachment_mode(self):
        return self.cleaned_data.get("attachment_mode") or self.MODE_MEDIA

    def clean_attachments(self):
        files = self.cleaned_data.get("attachments") or []
        if len(files) > MAX_ATTACHMENTS:
            raise forms.ValidationError(
                f"За раз можно отправить не больше {MAX_ATTACHMENTS} файлов."
            )

        mode = self.cleaned_data.get("attachment_mode") or self.MODE_MEDIA
        recording = mode in (self.MODE_VOICE, self.MODE_VIDEO_NOTE)
        file_limit = MAX_FILE_SIZE if recording else settings.SOVIETGRAM_MAX_FILE_MIB * 1024 * 1024
        total_limit = MAX_TOTAL_SIZE if recording else settings.SOVIETGRAM_MAX_TOTAL_MIB * 1024 * 1024
        total_size = 0
        for uploaded in files:
            extension = Path(uploaded.name).suffix.lower()
            content_type = (getattr(uploaded, "content_type", "") or "").lower()
            # Enforce size limits before decoding untrusted images.
            if uploaded.size > file_limit:
                raise forms.ValidationError(f"Один файл должен быть не больше {file_limit // (1024 * 1024)} МБ.")
            total_size += uploaded.size
            if total_size > total_limit:
                raise forms.ValidationError(
                    f"Общий размер вложений должен быть не больше {total_limit // (1024 * 1024)} МБ."
                )
            if extension == ".gif" or content_type == "image/gif":
                if extension != ".gif":
                    raise forms.ValidationError("Расширение GIF не соответствует MIME-типу.")
                if mode == self.MODE_FILE:
                    _validate_inline_image(uploaded, extension)
            if mode == self.MODE_MEDIA:
                if extension not in MEDIA_EXTENSIONS:
                    raise forms.ValidationError(
                        "В режиме медиа можно отправлять только изображения и видео."
                    )
                allowed_content_types = MEDIA_CONTENT_TYPES.get(extension, set())
                if content_type not in allowed_content_types:
                    raise forms.ValidationError(
                        "MIME-тип файла не соответствует его расширению."
                    )
                if extension in MESSAGE_IMAGE_FORMATS:
                    _validate_inline_image(uploaded, extension)
            elif mode == self.MODE_AUDIO:
                if extension not in AUDIO_EXTENSIONS:
                    raise forms.ValidationError(
                        "В разделе «Музыка» поддерживаются MP3, M4A, AAC, OGG, WAV, FLAC и OPUS."
                    )
                if content_type and content_type.split(";", 1)[0] not in AUDIO_CONTENT_TYPES:
                    raise forms.ValidationError(
                        "Выбранный файл не распознан как аудио."
                    )
            elif mode == self.MODE_VIDEO_NOTE:
                expected = VIDEO_NOTE_CONTENT_TYPES.get(extension)
                if expected is None or content_type.split(";", 1)[0].strip() != expected:
                    raise forms.ValidationError("Видеокружок должен быть записан в WebM или MP4.")
                # Reject obvious non-video input. This is a bounded container
                # signature check, not a codec parser or verified media duration.
                try:
                    uploaded.seek(0)
                    header = uploaded.read(16)
                finally:
                    uploaded.seek(0)
                valid = (header.startswith(bytes.fromhex("1a45dfa3")) if extension == ".webm"
                         else len(header) >= 12 and header[4:8] == b"ftyp")
                if not valid:
                    raise forms.ValidationError("Файл не распознан как видеозапись.")
            elif mode == self.MODE_VOICE:
                normalized_type = content_type.split(";", 1)[0]
                if extension not in VOICE_EXTENSIONS:
                    raise forms.ValidationError(
                        "Голосовое сообщение должно быть записано в WebM/Opus, OGG/Opus или M4A."
                    )
                if normalized_type and normalized_type not in VOICE_CONTENT_TYPES:
                    raise forms.ValidationError(
                        "Файл не распознан как голосовое сообщение."
                    )
        return files

    def clean_voice_waveform(self):
        raw = (self.cleaned_data.get("voice_waveform") or "").strip()
        if not raw:
            return []
        try:
            values = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            raise forms.ValidationError("Некорректная форма волны голосового сообщения.")
        if not isinstance(values, list):
            raise forms.ValidationError("Некорректная форма волны голосового сообщения.")

        cleaned = []
        for value in values[:MAX_VOICE_WAVEFORM_SAMPLES]:
            try:
                number = int(round(float(value)))
            except (TypeError, ValueError, OverflowError):
                # Extremely large/non-finite samples must not crash a send.
                continue
            cleaned.append(max(0, min(100, number)))
        return cleaned

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("attachment_mode") or self.MODE_MEDIA
        attachments = cleaned.get("attachments") or []

        if cleaned.get("media_spoiler") and (mode != self.MODE_MEDIA or not attachments or cleaned.get("sticker_id")):
            raise forms.ValidationError("Спойлер доступен только для фотографий и видео.")

        if cleaned.get("sticker_id"):
            if mode != self.MODE_MEDIA or attachments or cleaned.get("text"):
                raise forms.ValidationError("Стикер отправляется отдельным сообщением.")
            return cleaned

        if mode == self.MODE_VOICE:
            if len(attachments) != 1:
                raise forms.ValidationError(
                    "Одно голосовое сообщение должно содержать ровно одну запись."
                )
            duration = int(cleaned.get("voice_duration_ms") or 0)
            if duration < 200:
                raise forms.ValidationError("Голосовое сообщение слишком короткое.")
            cleaned["text"] = ""
        elif mode == self.MODE_VIDEO_NOTE:
            if len(attachments) != 1 or cleaned.get("text"):
                raise forms.ValidationError("Видеокружок отправляется отдельно, без подписи.")
            if not cleaned.get("video_note_duration_ms"):
                raise forms.ValidationError("Укажите длительность видеокружка (до 60 секунд).")
        elif not cleaned.get("text") and not attachments:
            raise forms.ValidationError("Введите сообщение или прикрепите файл.")

        return cleaned


class EditMessageForm(forms.Form):
    text = forms.CharField(required=False, max_length=4096, strip=False)

    def clean_text(self):
        text = self.cleaned_data.get("text", "")
        # Preserve indentation and Markdown hard breaks, but reject whitespace-only text.
        return text if text.strip() else ""


class CommunityForm(forms.Form):
    VISIBILITY_PUBLIC = "public"
    VISIBILITY_PRIVATE = "private"

    type = forms.ChoiceField(
        choices=((Chat.Type.GROUP, "Группа"), (Chat.Type.CHANNEL, "Канал")),
    )
    visibility = forms.ChoiceField(
        required=False,
        choices=((VISIBILITY_PUBLIC, "Публичный"), (VISIBILITY_PRIVATE, "Частный")),
        initial=VISIBILITY_PUBLIC,
    )
    avatar = forms.ImageField(required=False)
    title = forms.CharField(
        label="Название",
        max_length=120,
        widget=forms.TextInput(attrs={"placeholder": "Например, Совет разработчиков"}),
    )
    username = forms.CharField(
        label="Адрес",
        required=False,
        max_length=64,
        widget=forms.TextInput(attrs={"placeholder": "bez_probela"}),
    )
    description = forms.CharField(
        label="Описание",
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "О чём здесь говорят"}),
    )
    members = forms.CharField(
        label="Участники",
        required=False,
        widget=forms.TextInput(
            attrs={"placeholder": "@ivan, @maria — только для группы"}
        ),
    )

    def clean_avatar(self):
        avatar = self.cleaned_data.get("avatar")
        if avatar is None:
            return None
        if avatar.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Аватар должен быть не больше 5 МБ.")
        extension = Path(avatar.name).suffix.lower()
        if extension not in IMAGE_FORMATS:
            raise forms.ValidationError("Поддерживаются PNG, JPEG и WebP.")
        content_type = (getattr(avatar, "content_type", "") or "").lower()
        if content_type not in MEDIA_CONTENT_TYPES.get(extension, set()):
            raise forms.ValidationError("MIME-тип аватара не соответствует расширению.")
        _validate_inline_image(avatar, extension)
        return avatar

    def clean_username(self):
        username = self.cleaned_data.get("username", "").strip().lstrip("@").lower()
        if not username:
            return ""
        if len(username) < 5 or not username.replace("_", "").isalnum():
            raise forms.ValidationError(
                "Адрес: минимум 5 символов, только буквы, цифры и подчёркивание."
            )
        User = get_user_model()
        if unavailable(username):
            raise forms.ValidationError("Этот адрес недоступен.")
        if Chat.objects.filter(type=self.cleaned_data.get("type"), private_address=username.casefold()).exists():
            raise forms.ValidationError("Этот адрес уже занят другим чатом.")
        if Chat.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("Этот адрес уже занят другим чатом.")
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("Этот адрес уже занят пользователем.")
        return username

    def clean_members(self):
        raw = self.cleaned_data.get("members", "")
        usernames = []
        for item in raw.replace(";", ",").split(","):
            username = item.strip().lstrip("@")
            if username and username.lower() not in [u.lower() for u in usernames]:
                usernames.append(username)
        return usernames[:100]

    def clean(self):
        cleaned = super().clean()
        chat_type = cleaned.get("type")
        visibility = cleaned.get("visibility") or self.VISIBILITY_PUBLIC
        username = cleaned.get("username")
        if chat_type == Chat.Type.GROUP and not cleaned.get("members"):
            self.add_error("members", "Выберите хотя бы одного участника.")
        if chat_type == Chat.Type.CHANNEL:
            cleaned["members"] = []
            if visibility == self.VISIBILITY_PUBLIC and not username:
                self.add_error("username", "У публичного канала должен быть @адрес.")
            if visibility == self.VISIBILITY_PRIVATE:
                cleaned["username"] = ""
        return cleaned
