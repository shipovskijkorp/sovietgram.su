import json
import logging
import mimetypes
import re
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import HASH_SESSION_KEY, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from apps.messenger.chat_links import chat_url

from .email_verification import (
    confirm_verification,
    get_pending_verification,
    reserve_resend,
    send_verification_email,
)
from .forms import (
    PasswordLoginForm,
    FactorPasswordChangeForm,
    OverlayProfileForm,
    ProfileForm,
    RegisterForm,
    UserSettingsForm,
)
from .models import SecurityEvent, User, UserBlock
from .avatar_storage import current_photo_payload, delete_unused_avatar
from .emoji_status import visible_status
from .security_events import record_event
from .two_factor import verify_factor_locked
from .login_factor import begin_login_factor, clear_login_factor
from .identity import lock_identity_namespace, show_login_notices
from .multiaccount import (
    activate_account,
    add_authenticated_account,
    remember_current_account,
    remove_current_account,
)
from .comrades import (
    block_comrade_pair, comrade_permissions, comrade_state, may_request_comradeship,
    update_comrade_permissions,
)
from .privacy import (
    AUTO_DELETE_CHOICES,
    INACTIVITY_CHOICES,
    active_sessions_payload,
    auto_delete_label,
    blocked_users_payload,
    inactivity_label,
    is_blocked_between,
    privacy_allows,
    privacy_rule_payload,
    remember_session_device,
    set_privacy_rule,
    terminate_sessions,
)


logger = logging.getLogger(__name__)


def _save_registration(form):
    if not form.is_valid():
        return None
    user = form.save(commit=False)
    if settings.SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION:
        user.is_active = False
        user.email_verification_sent_at = timezone.now()
    with transaction.atomic():
        lock_identity_namespace()
        for field in ("username", "email"):
            try:
                getattr(form, f"clean_{field}")()
            except ValidationError as error:
                form.add_error(field, error)
        if form.errors:
            return None
        user.save()
    return user


def _send_registration_confirmation(request, user):
    """Send only after the registration and identifier claims have committed."""
    request.session["pending_verification_email"] = user.email
    try:
        send_verification_email(request, user)
        messages.success(request, "Письмо для подтверждения отправлено.")
    except Exception:
        logger.exception("Failed to send Sovietgram registration confirmation")
        messages.error(
            request,
            "Не удалось отправить письмо. Повторите отправку на странице подтверждения.",
        )
    return user


@require_GET
def verification_pending(request):
    response = render(
        request, "accounts/verification_pending.html",
        {"pending_email": request.session.get("pending_verification_email", "")},
    )
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def resend_verification(request):
    email = (request.POST.get("email") or "").strip().lower()
    # Do not reveal whether the address is registered or already activated.
    user = reserve_resend(email)
    if user is not None:
        try:
            send_verification_email(request, user)
        except Exception:
            logger.exception("Failed to resend Sovietgram verification email")
    messages.info(
        request,
        "Если адрес ожидает подтверждения, письмо будет отправлено. "
        "Повторная отправка доступна через две минуты.",
    )
    return redirect("accounts:verification_pending")


@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def verify_email(request, token):
    user = get_pending_verification(token)
    if request.method == "POST" and user is not None:
        if confirm_verification(token, request=request):
            request.session.pop("pending_verification_email", None)
            messages.success(
                request,
                "Почта подтверждена! Теперь войдите в аккаунт.",
            )
            if request.user.is_authenticated:
                return redirect("accounts:add_account")
            return redirect("accounts:login")
        user = None

    response = render(
        request, "accounts/verify_email.html",
        {"valid_token": user is not None, "token": token},
        status=200 if request.method == "GET" else 400,
    )
    response["Cache-Control"] = "no-store"
    # Keep same-origin Referer available for Django's HTTPS CSRF fallback,
    # while never sending the one-time token URL to external sites.
    response["Referrer-Policy"] = "same-origin"
    return response


def _subscriber_label(count):
    count = int(count or 0)
    mod10 = count % 10
    mod100 = count % 100
    if mod10 == 1 and mod100 != 11:
        word = "подписчик"
    elif mod10 in {2, 3, 4} and mod100 not in {12, 13, 14}:
        word = "подписчика"
    else:
        word = "подписчиков"
    return f"{count} {word}"


def _personal_channel_payload(channel, viewer=None):
    # Telegram only allows a creator-owned public broadcast channel here.
    # Do not expose legacy/private selections in a public profile payload.
    if channel is None or not channel.username:
        return None

    last_message = (
        channel.messages.filter(is_deleted=False)
        .select_related("sender")
        .prefetch_related("attachments")
        .order_by("-id")
        .first()
    )
    if last_message:
        created = timezone.localtime(last_message.created_at)
        if created.date() == timezone.localdate():
            last_message_time = f"{created:%H:%M}"
        else:
            last_message_time = f"{created:%d.%m.%Y}"
        preview = last_message.preview
    else:
        last_message_time = ""
        preview = channel.description.strip() or "Публикаций пока нет"

    subscriber_count = channel.memberships.count()

    is_member = bool(
        viewer
        and getattr(viewer, "is_authenticated", False)
        and channel.memberships.filter(user=viewer).exists()
    )
    if is_member:
        open_url = chat_url(channel, viewer)
        open_method = "get"
    elif channel.username and viewer and getattr(viewer, "is_authenticated", False):
        open_url = reverse("messenger:join_public_chat", args=[channel.username])
        open_method = "post"
    else:
        open_url = ""
        open_method = ""

    return {
        "id": channel.pk,
        "title": channel.title,
        "username": channel.username or "",
        "avatar_url": channel.avatar.url if channel.avatar else "",
        "last_message_preview": preview,
        "last_message_time": last_message_time,
        "subscriber_count": subscriber_count,
        "subscriber_text": _subscriber_label(subscriber_count),
        "open_url": open_url,
        "open_method": open_method,
    }


class SovietgramLoginView(LoginView):
    authentication_form = PasswordLoginForm
    template_name = "accounts/login.html"
    redirect_authenticated_user = True

    def dispatch(self, request, *args, **kwargs):
        clear_login_factor(request)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        if form.get_user().two_factor_enabled:
            return begin_login_factor(self.request, form.get_user(), self.get_success_url())
        response = super().form_valid(form)
        remember_current_account(self.request)
        remember_session_device(self.request)
        record_event(self.request, self.request.user, SecurityEvent.Kind.LOGIN)
        user = form.get_user()
        show_login_notices(self.request, user, getattr(user, "used_old_identifier", False))
        return response


class SovietgramLogoutView:
    @classmethod
    def as_view(cls):
        @login_required
        @require_POST
        def view(request):
            clear_login_factor(request)
            switched = remove_current_account(request)
            if switched is not None:
                messages.success(request, f"Переключено на @{switched.username}.")
                return redirect("messenger:home")
            logout(request)
            return redirect("accounts:login")

        return view


class SovietgramPasswordChangeView(LoginRequiredMixin, PasswordChangeView):
    template_name = "accounts/password_change.html"
    form_class = FactorPasswordChangeForm

    def get_success_url(self):
        return f"{reverse('messenger:home')}?settings=privacy"

    def get(self, request, *args, **kwargs):
        if request.user.password_change_required:
            response = super().get(request, *args, **kwargs)
            response["Cache-Control"] = "no-store"
            return response
        return redirect(f"{reverse('messenger:home')}?settings=password")

    def form_valid(self, form):
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=self.request.user.pk)
            actor = form.cleaned_data.get("account_id")
            if (actor is not None and actor != user.pk) or not constant_time_compare(
                str(self.request.session.get(HASH_SESSION_KEY, "")), user.get_session_auth_hash()
            ):
                form.add_error(None, "Аккаунт или его настройки безопасности изменились. Откройте страницу заново.")
            elif not user.check_password(form.cleaned_data["old_password"]):
                form.add_error("old_password", "Неверный пароль.")
            elif user.password_change_required and user.check_password(form.cleaned_data["new_password1"]):
                form.add_error("new_password1", "Новый пароль должен отличаться от временного.")
            elif user.password_change_required and not user.two_factor_enabled:
                form.add_error(None, "Для смены временного пароля используйте восстановление по почте.")
            elif not verify_factor_locked(user, form.cleaned_data.get("otp")):
                form.add_error("otp", "Нужен действительный код двухфакторной защиты.")
            else:
                user.set_password(form.cleaned_data["new_password1"])
                user.password_change_required = False
                user.save(update_fields=["password", "password_change_required"])
                record_event(self.request, user, SecurityEvent.Kind.PASSWORD)
        if form.errors:
            return self.form_invalid(form)
        update_session_auth_hash(self.request, user)
        self.request.user = user
        # Password changes rotate the Django auth hash. Refresh the saved
        # multi-account slot in the same request so switching away and back
        # never invalidates the freshly changed account.
        remember_current_account(self.request)
        if self.request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": True})
        messages.success(self.request, "Пароль изменён.")
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        if self.request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse(
                {"ok": False, "errors": form.errors.get_json_data()},
                status=400,
            )
        return super().form_invalid(form)


def register(request):
    if request.user.is_authenticated:
        return redirect("messenger:home")

    form = RegisterForm(request.POST or None)
    if request.method == "POST" and (user := _save_registration(form)):
        if settings.SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION:
            _send_registration_confirmation(request, user)
            return redirect("accounts:verification_pending")
        login(request, user, backend="apps.accounts.backends.EmailOrUsernameBackend")
        remember_current_account(request)
        remember_session_device(request)
        messages.success(request, "Учётная запись создана.")
        return redirect("messenger:home")

    return render(
        request,
        "accounts/register.html",
        {
            "form": form,
            "email_verification_required": settings.SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION,
        },
    )


@login_required
@never_cache
@sensitive_post_parameters("password", "password1", "password2", "otp")
def add_account(request):
    clear_login_factor(request)
    mode = request.POST.get("mode") or request.GET.get("mode") or "login"
    mode = "register" if mode == "register" else "login"
    backend = "apps.accounts.backends.EmailOrUsernameBackend"

    login_form = PasswordLoginForm(
        request=request,
        data=request.POST if request.method == "POST" and mode == "login" else None,
    )
    register_form = RegisterForm(
        request.POST if request.method == "POST" and mode == "register" else None
    )

    if request.method == "POST" and mode == "login" and login_form.is_valid():
        user = login_form.get_user()
        if user.two_factor_enabled:
            return begin_login_factor(request, user, reverse("messenger:home"), adding=True)
        if add_authenticated_account(request, user, backend) is None:
            messages.error(request, "Не удалось добавить аккаунт. Войдите повторно.")
            return redirect("accounts:add_account")
        remember_session_device(request)
        record_event(request, user, SecurityEvent.Kind.LOGIN)
        messages.success(request, f"Аккаунт @{user.username} добавлен.")
        show_login_notices(request, user, getattr(user, "used_old_identifier", False))
        return redirect("messenger:home")

    if request.method == "POST" and mode == "register" and (user := _save_registration(register_form)):
        if settings.SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION:
            remember_current_account(request)
            _send_registration_confirmation(request, user)
            # Preserve the authenticated account; the new, inactive account
            # must not be eligible for multi-account switching.
            return redirect("accounts:verification_pending")
        add_authenticated_account(request, user, backend)
        remember_session_device(request)
        messages.success(request, f"Аккаунт @{user.username} создан и добавлен.")
        return redirect("messenger:home")

    return render(
        request,
        "accounts/add_account.html",
        {
            "mode": mode,
            "form": login_form if mode == "login" else register_form,
            "login_form": login_form,
            "register_form": register_form,
            "email_verification_required": settings.SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION,
        },
    )


@login_required
@require_POST
def switch_account(request, user_id):
    clear_login_factor(request)
    user = activate_account(request, user_id)
    if user is None:
        messages.error(request, "Сеанс этого аккаунта истёк. Войдите в него снова.")
        return redirect("accounts:add_account")
    return redirect("messenger:home")


@login_required
@transaction.atomic
def profile(request):
    # Serialize replacement and deletion of the profile image.
    if request.method == "POST":
        lock_identity_namespace()
    profile_user = (User.objects.select_for_update().get(pk=request.user.pk)
                    if request.method == "POST" else request.user)
    if request.method == "POST":
        if not constant_time_compare(
            str(request.session.get(HASH_SESSION_KEY, "")), profile_user.get_session_auth_hash(),
        ):
            return redirect("accounts:login")
    old_avatar_name = profile_user.avatar.name if profile_user.avatar else ""
    old_avatar_storage = profile_user.avatar.storage if profile_user.avatar else None
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if wants_json and request.method == "POST":
        form = OverlayProfileForm(request.POST, request.FILES, instance=profile_user)
        if not form.is_valid():
            return JsonResponse(
                {"ok": False, "errors": form.errors.get_json_data()},
                status=400,
            )
        user = form.save(commit=False)
        # A stale profile request must never restore an old email or password.
        user.save(update_fields=[field for field in form._meta.fields if field != "email"])
        if old_avatar_name and old_avatar_name != user.avatar.name:
            delete_unused_avatar(old_avatar_name, old_avatar_storage)
        return JsonResponse(
            {
                "ok": True,
                "user_id": user.pk,
                "display_name": user.display_name,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "username": user.username,
                "bio": user.bio,
                "avatar_url": user.avatar_url if user.avatar else "",
                "profile_photos": current_photo_payload(user),
                "emoji_status": visible_status(user, user),
                "initials": user.initials,
                "birthday": user.birthday.isoformat() if user.birthday else "",
                "birthday_display": user.birthday.strftime("%d.%m.%Y") if user.birthday else "",
                "personal_channel": _personal_channel_payload(user.personal_channel, request.user),
                "profile_url": reverse("accounts:public_profile", args=[user.username]),
                "remove_avatar_url": reverse("accounts:remove_avatar"),
            }
        )

    form = ProfileForm(request.POST or None, request.FILES or None, instance=profile_user)
    if request.method == "POST" and form.is_valid():
        user = form.save(commit=False)
        # A stale profile request must never restore an old email or password.
        user.save(update_fields=[field for field in form._meta.fields if field != "email"])
        if old_avatar_name and old_avatar_name != user.avatar.name:
            delete_unused_avatar(old_avatar_name, old_avatar_storage)
        messages.success(request, "Профиль сохранён.")
        return redirect("accounts:profile")

    return render(request, "accounts/profile.html", {"form": form})


_BOOLEAN_SETTINGS = {
    "enter_to_send",
    "keep_archived_chats",
    "keep_folder_chats_archived",
    "archive_unknown_chats",
    "archive_in_main_menu",
}


def _parse_boolean_setting(value):
    normalized = str(value or "").strip().lower()
    if normalized in {"1", "true", "on", "yes"}:
        return True
    if normalized in {"0", "false", "off", "no"}:
        return False
    raise ValueError("Некорректное значение настройки.")


def _parse_id_list(raw):
    try:
        values = json.loads(raw or "[]")
    except json.JSONDecodeError:
        values = []
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


@login_required
@require_GET
def presence_heartbeat(request):
    """Keep a focused browser session online via the activity middleware."""
    response = JsonResponse({"ok": True, "account_id": request.user.pk})
    response["Cache-Control"] = "no-store"
    return response


@login_required
def settings_view(request):
    wants_json = request.headers.get("x-requested-with") == "XMLHttpRequest"

    if request.method == "GET" and wants_json:
        action = request.GET.get("action", "").strip()
        if action == "privacy_state":
            return JsonResponse(
                {
                    "ok": True,
                    "rules": privacy_rule_payload(request.user),
                    "comrade_permissions": comrade_permissions(request.user),
                    "account_id": request.user.pk,
                    "blocked": blocked_users_payload(request.user),
                    "preferences": {
                        "theme": request.user.theme,
                        "enter_to_send": request.user.enter_to_send,
                        "keep_archived_chats": request.user.keep_archived_chats,
                        "keep_folder_chats_archived": request.user.keep_folder_chats_archived,
                        "archive_unknown_chats": request.user.archive_unknown_chats,
                        "archive_in_main_menu": request.user.archive_in_main_menu,
                        "delete_after_inactive_days": request.user.delete_after_inactive_days,
                        "default_auto_delete_seconds": request.user.default_auto_delete_seconds,
                    },
                    "sessions": active_sessions_payload(
                        request.user,
                        request.session.session_key or "",
                    ),
                    "delete_after_inactive_days": request.user.delete_after_inactive_days,
                    "delete_after_inactive_label": inactivity_label(
                        request.user.delete_after_inactive_days
                    ),
                    "default_auto_delete_seconds": request.user.default_auto_delete_seconds,
                    "default_auto_delete_label": auto_delete_label(
                        request.user.default_auto_delete_seconds
                    ),
                }
            )
        return JsonResponse({"ok": False, "error": "Неизвестное действие."}, status=400)

    if request.method == "GET" and not wants_json:
        section = request.GET.get("section", "main")
        allowed = {
            "main",
            "privacy",
            "chat",
            "archive",
            "password",
            "blocked",
            "sessions",
            "privacy-rule",
            "comrade-permissions",
            "privacy-exceptions",
            "inactive",
            "auto-delete",
        }
        if section not in allowed:
            section = "main"
        return redirect(f"{reverse('messenger:home')}?settings={section}")

    if request.method == "POST" and wants_json:
        action = request.POST.get("action", "").strip()

        if action == "comrade_permissions":
            if request.POST.get("account_id") != str(request.user.pk):
                return JsonResponse({"ok": False, "error": "Аккаунт изменился. Обновите страницу."}, status=409)
            try:
                values = update_comrade_permissions(request.user, json.loads(request.POST.get("permissions", "")))
            except (ValueError, TypeError):
                return JsonResponse({"ok": False, "error": "Укажите допустимые настройки заявок."}, status=400)
            return JsonResponse({"ok": True, "comrade_permissions": values})

        if action == "privacy_rule":
            key = request.POST.get("key", "").strip()
            option = request.POST.get("option", "").strip()
            try:
                rule = set_privacy_rule(
                    request.user,
                    key,
                    option,
                    always=_parse_id_list(request.POST.get("always")),
                    never=_parse_id_list(request.POST.get("never")),
                )
            except ValueError as error:
                return JsonResponse({"ok": False, "error": str(error)}, status=400)
            return JsonResponse(
                {
                    "ok": True,
                    "key": key,
                    "rule": privacy_rule_payload(request.user)[key],
                }
            )

        if action in {"block", "unblock"}:
            if request.POST.get("account_id", str(request.user.pk)) != str(request.user.pk):
                return JsonResponse({"ok": False, "error": "Аккаунт изменился. Обновите страницу."}, status=409)
            username = request.POST.get("username", "").strip().lstrip("@")
            target = get_object_or_404(User, username__iexact=username, is_active=True)
            if target.pk == request.user.pk:
                return JsonResponse(
                    {"ok": False, "error": "Нельзя заблокировать самого себя."},
                    status=400,
                )
            if action == "block":
                block_comrade_pair(request.user, target)
            else:
                UserBlock.objects.filter(blocker=request.user, blocked=target).delete()
            return JsonResponse(
                {
                    "ok": True,
                    "blocked": blocked_users_payload(request.user),
                }
            )

        if action == "terminate_session":
            token = request.POST.get("token", "").strip()
            if not re.fullmatch(r"[0-9a-f]{24}", token):
                return JsonResponse(
                    {"ok": False, "error": "Не указан корректный идентификатор сеанса."},
                    status=400,
                )
            deleted = terminate_sessions(
                request.user,
                request.session.session_key or "",
                token=token,
            )
            if not deleted:
                return JsonResponse(
                    {"ok": False, "error": "Сеанс уже завершён или не найден."},
                    status=404,
                )
            record_event(request, request.user, SecurityEvent.Kind.SESSION_REVOKE)
            return JsonResponse(
                {
                    "ok": True,
                    "sessions": active_sessions_payload(
                        request.user,
                        request.session.session_key or "",
                    ),
                }
            )

        if action == "terminate_other_sessions":
            deleted = terminate_sessions(
                request.user,
                request.session.session_key or "",
                others=True,
            )
            if deleted:
                record_event(request, request.user, SecurityEvent.Kind.SESSIONS_REVOKE)
            return JsonResponse(
                {
                    "ok": True,
                    "sessions": active_sessions_payload(
                        request.user,
                        request.session.session_key or "",
                    ),
                }
            )

        setting = request.POST.get("setting", "").strip()
        raw_value = request.POST.get("value", "")

        if setting == "theme":
            allowed_themes = {value for value, _label in User.Theme.choices}
            if raw_value not in allowed_themes:
                return JsonResponse(
                    {"ok": False, "error": "Неизвестная тема оформления."},
                    status=400,
                )
            value = raw_value
        elif setting in _BOOLEAN_SETTINGS:
            try:
                value = _parse_boolean_setting(raw_value)
            except ValueError as error:
                return JsonResponse(
                    {"ok": False, "error": str(error)},
                    status=400,
                )
        elif setting == "delete_after_inactive_days":
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                value = 0
            if value not in INACTIVITY_CHOICES:
                return JsonResponse(
                    {"ok": False, "error": "Неизвестный срок неактивности."},
                    status=400,
                )
        elif setting == "default_auto_delete_seconds":
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                value = -1
            if value not in AUTO_DELETE_CHOICES:
                return JsonResponse(
                    {"ok": False, "error": "Неизвестный срок автоудаления."},
                    status=400,
                )
        else:
            return JsonResponse(
                {"ok": False, "error": "Неизвестная настройка."},
                status=400,
            )

        setattr(request.user, setting, value)
        request.user.save(update_fields=[setting])
        return JsonResponse(
            {
                "ok": True,
                "setting": setting,
                "value": value,
                "label": (
                    inactivity_label(value)
                    if setting == "delete_after_inactive_days"
                    else auto_delete_label(value)
                    if setting == "default_auto_delete_seconds"
                    else ""
                ),
            }
        )

    form = UserSettingsForm(request.POST or None, instance=request.user)
    if request.method == "POST":
        if form.is_valid():
            user = form.save(commit=False)
            user.save(update_fields=list(form._meta.fields))
            messages.success(request, "Настройки сохранены.")
        else:
            for field_errors in form.errors.values():
                for error in field_errors:
                    messages.error(request, error)
        return redirect(f"{reverse('messenger:home')}?settings=main")
    return redirect(f"{reverse('messenger:home')}?settings=main")


@login_required
@require_POST
def remove_avatar(request):
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=request.user.pk)
        if user.avatar:
            name, storage = user.avatar.name, user.avatar.storage
            user.avatar = ""
            user.save(update_fields=["avatar"])
            delete_unused_avatar(name, storage)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse(
            {
                "ok": True,
                "user_id": request.user.pk,
                "avatar_url": "",
                "initials": request.user.initials,
            }
        )

    messages.success(request, "Фотография профиля удалена.")
    return redirect("accounts:profile")


@require_GET
def profile_avatar(request, username):
    profile_user = get_object_or_404(
        User,
        username__iexact=username,
        is_active=True,
    )
    viewer = request.user if request.user.is_authenticated else None
    account_slots = request.session.get("sovietgram_accounts_v1", [])
    # A saved account's ID alone is not proof of an active authorization.
    # Password and security-version changes must revoke access to its private photo.
    slot_authorized = (
        viewer is not None
        and not profile_user.platform_suspended_at
        and isinstance(account_slots, list)
        and any(
            isinstance(item, dict)
            and str(item.get("user_id", "")) == str(profile_user.pk)
            and constant_time_compare(str(item.get("session_hash", "")), profile_user.get_session_auth_hash())
            for item in account_slots
        )
    )
    if (
        not profile_user.avatar
        or not (
            slot_authorized
            or privacy_allows(profile_user, viewer, "profile_photo")
        )
    ):
        raise Http404

    try:
        handle = profile_user.avatar.open("rb")
    except (FileNotFoundError, OSError, ValueError):
        raise Http404

    content_type = (
        mimetypes.guess_type(profile_user.avatar.name)[0]
        or "application/octet-stream"
    )
    response = FileResponse(handle, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@never_cache
def public_profile(request, username):
    from apps.messenger.models import Chat, ChatParticipant, Contact

    profile_user = get_object_or_404(User, username__iexact=username, is_active=True)
    viewer = request.user if request.user.is_authenticated else None
    is_self = bool(viewer and viewer.pk == profile_user.pk)
    state = comrade_state(viewer, profile_user) if viewer and not is_self else "unavailable"
    is_contact = state == "accepted"
    can_request_comrade = state == "none" and may_request_comradeship(viewer, profile_user)
    contact_alias = (
        Contact.objects.filter(owner=viewer, user=profile_user).values_list("alias", flat=True).first() or ""
        if is_contact else ""
    )

    if request.user.is_authenticated and request.headers.get("x-requested-with") != "XMLHttpRequest":
        return redirect(f"{reverse('messenger:home')}?profile={profile_user.username}")

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        last_seen_visible = privacy_allows(profile_user, viewer, "last_seen")
        exact_presence = bool(is_self or last_seen_visible)
        if exact_presence:
            if profile_user.is_online:
                status = "в сети"
            elif profile_user.last_seen_at:
                seen = timezone.localtime(profile_user.last_seen_at)
                if seen.date() == timezone.localdate():
                    status = f"был(а) сегодня в {seen:%H:%M}"
                elif seen.date() == timezone.localdate() - timedelta(days=1):
                    status = f"был(а) вчера в {seen:%H:%M}"
                else:
                    status = f"был(а) {seen:%d.%m.%Y}"
            else:
                status = "был(а) давно"
        elif profile_user.last_seen_at and timezone.now() - profile_user.last_seen_at < timedelta(days=3):
            status = "был(а) недавно"
        else:
            status = "был(а) давно"

        photo_visible = is_self or privacy_allows(profile_user, viewer, "profile_photo")
        bio_visible = is_self or privacy_allows(profile_user, viewer, "bio")
        birthday_visible = is_self or privacy_allows(profile_user, viewer, "birthday")
        blocked = bool(viewer and not is_self and is_blocked_between(viewer, profile_user))
        messages_allowed = bool(
            viewer
            and not is_self
            and not blocked
            and privacy_allows(profile_user, viewer, "messages")
        )

        direct = None
        common_groups = []
        blocked_by_me = False
        if viewer and not is_self:
            blocked_by_me = UserBlock.objects.filter(blocker=viewer, blocked=profile_user).exists()
            direct_key = ":".join(map(str, sorted((viewer.pk, profile_user.pk))))
            direct = ChatParticipant.objects.select_related("chat").filter(
                user=viewer, is_hidden=False,
                chat__type=Chat.Type.PRIVATE, chat__direct_key=direct_key,
                chat__participants=profile_user,
            ).first()
            peer_groups = ChatParticipant.objects.filter(
                user=profile_user, is_hidden=False, chat__type=Chat.Type.GROUP,
            ).values("chat_id")
            common_groups = [
                {
                    "id": membership.chat_id,
                    "title": membership.chat.title,
                    "url": chat_url(membership.chat, viewer),
                    "avatar_url": membership.chat.avatar.url if membership.chat.avatar else "",
                }
                for membership in ChatParticipant.objects.filter(
                    user=viewer, is_hidden=False, chat_id__in=peer_groups,
                ).select_related("chat").order_by("chat__title", "chat_id")
            ]

        return JsonResponse(
            {
                "ok": True,
                "id": profile_user.pk,
                "display_name": profile_user.display_name,
                "username": profile_user.username,
                "bio": profile_user.bio.strip() if bio_visible else "",
                "status": status,
                # Send UTC-aware timestamps to the browser for local formatting.
                # A hidden presence setting must never disclose exact timestamps.
                "last_seen_exact": exact_presence,
                "last_seen_at": (
                    profile_user.last_seen_at.isoformat()
                    if exact_presence and profile_user.last_seen_at
                    else ""
                ),
                "is_online": bool(profile_user.is_online) if exact_presence else False,
                "avatar_url": (
                    profile_user.avatar_url
                    if profile_user.avatar and photo_visible
                    else ""
                ),
                "profile_photos": current_photo_payload(
                    profile_user, visible=photo_visible and (is_self or not profile_user.platform_suspended_at),
                ),
                "emoji_status": visible_status(profile_user, viewer),
                "emoji_status_url": reverse("accounts:emoji_status") if is_self else "",
                "birthday": (
                    profile_user.birthday.isoformat()
                    if profile_user.birthday and birthday_visible
                    else ""
                ),
                "birthday_display": (
                    profile_user.birthday.strftime("%d.%m.%Y")
                    if profile_user.birthday and birthday_visible
                    else ""
                ),
                "personal_channel": _personal_channel_payload(
                    profile_user.personal_channel,
                    viewer,
                ),
                "initials": profile_user.initials,
                "comrade_state": state,
                "can_request_comrade": can_request_comrade,
                **{f"{action}_comrade_url": reverse(f"messenger:{action}_comrade", args=[profile_user.username])
                   if viewer and not is_self else "" for action in ("accept", "decline", "cancel")},
                "is_contact": is_contact,
                "contact_alias": contact_alias,
                "contact_name": contact_alias or profile_user.display_name,
                "rename_contact_url": reverse("messenger:rename_contact", args=[profile_user.username]) if viewer and not is_self else "",
                "is_self": is_self,
                "is_blocked": blocked,
                "blocked_by_me": blocked_by_me,
                "viewer_id": viewer.pk if viewer else None,
                "block_url": reverse("accounts:settings") if viewer and not is_self else "",
                "report_url": (
                    reverse("administration:submit_report", args=["user", profile_user.pk])
                    if viewer and not is_self else ""
                ),
                "common_groups": common_groups,
                "direct_chat": ({
                    "id": direct.chat_id,
                    "url": chat_url(direct.chat, viewer, peer=profile_user),
                    "action_url": reverse("messenger:chat_action", args=[direct.chat_id]),
                    "is_muted": direct.notifications_muted,
                    "muted_until": direct.muted_until.isoformat()
                        if direct.notifications_muted and direct.muted_until else "",
                    "protect_content": direct.chat.protect_content,
                    "auto_delete_seconds": direct.chat.auto_delete_seconds,
                } if direct else None),
                "first_name": profile_user.first_name,
                "last_name": profile_user.last_name,
                "edit_url": reverse("accounts:profile") if is_self else "",
                "owned_channels": (
                    [
                        {
                            "id": membership.chat_id,
                            "title": membership.chat.title,
                            "username": membership.chat.username or "",
                            "avatar_url": membership.chat.avatar.url if membership.chat.avatar else "",
                        }
                        for membership in profile_user.chat_memberships.select_related("chat")
                        .filter(
                            role="owner",
                            chat__type="channel",
                            chat__username__isnull=False,
                        )
                        .exclude(chat__username="")
                        .order_by("chat__title", "chat_id")
                    ]
                    if is_self
                    else []
                ),
                "start_chat_url": (
                    reverse("messenger:start_chat", args=[profile_user.username])
                    if messages_allowed
                    else ""
                ),
                "add_contact_url": (
                    reverse("messenger:add_contact", args=[profile_user.username])
                    if viewer and not is_self
                    else ""
                ),
                "remove_contact_url": (
                    reverse("messenger:remove_contact", args=[profile_user.username])
                    if viewer and not is_self
                    else ""
                ),
                "profile_url": reverse(
                    "accounts:public_profile",
                    args=[profile_user.username],
                ),
                "remove_avatar_url": reverse("accounts:remove_avatar") if is_self else "",
            }
        )

    return render(
        request,
        "accounts/public_profile.html",
        {
            "profile_user": profile_user,
            "comrade_state": state,
            "can_request_comrade": can_request_comrade,
            "is_contact": is_contact,
            "profile_emoji_status": visible_status(profile_user, viewer),
            "profile_avatar_visible": privacy_allows(
                profile_user,
                viewer,
                "profile_photo",
            ),
            "profile_bio": profile_user.bio.strip()
            if privacy_allows(profile_user, viewer, "bio") else "",
            "profile_messages_allowed": privacy_allows(
                profile_user,
                viewer,
                "messages",
            ),
        },
    )

