"""Privileged account history and audited recovery operations."""
from urllib.parse import urlencode
from django import forms
from django.contrib import messages
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.account_security import _limited, reserve_password_reset, send_password_reset
from apps.accounts.models import SecurityEvent, User
from apps.accounts.privacy import account_expired_for_inactivity
from apps.accounts.security_events import LOGIN_HISTORY, PASSWORD_KINDS, record_event
from apps.accounts.two_factor import verify_factor_locked

from .permissions import check_locked_actor, panel_permission
from .views import _user_panel, log, ordinary, post_reason, valid_id


PASSWORD_MODES = ("temporary", "permanent")


class ResetForm(forms.Form):
    action = forms.ChoiceField(choices=(
        ("email", "Ссылка на почту"), ("temporary", "Временный пароль"), ("permanent", "Постоянный пароль"),
    ))
    reason = forms.CharField(label="Причина", max_length=300)
    actor_password = forms.CharField(
        label="Ваш текущий пароль", strip=False, max_length=4096,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    otp = forms.CharField(
        label="Ваш код 2FA", max_length=64,
        widget=forms.PasswordInput(attrs={"autocomplete": "one-time-code"}),
    )
    temporary_password = forms.CharField(
        label="Новый пароль пользователя", required=False, strip=False, max_length=4096,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean(self):
        data = super().clean()
        if data.get("action") in PASSWORD_MODES and not data.get("temporary_password"):
            self.add_error("temporary_password", "Введите новый пароль.")
        return data


def _can_inspect(actor, target):
    return actor.pk != target.pk and ordinary(target)


def _active_target(target):
    return target.is_active and not target.platform_suspended_at and not account_expired_for_inactivity(target)


def _can_send_reset(target):
    return bool(_active_target(target) and target.email_verified_at and target.email and target.has_usable_password())


SECURITY_TABS = (
    ("logins", "Входы за 90 дней"),
    ("email", "История почты"),
    ("password", "История паролей"),
)


def _security_section(request):
    section = request.GET.get("section")
    return section if section in dict(SECURITY_TABS) else "logins"


def _security_url(request, pk, *, keep_page=False, anchor="account-security"):
    params = {}
    section = _security_section(request)
    if section != "logins":
        params["section"] = section
    page = request.GET.get("page", "")
    if keep_page and len(page) <= 8 and page.isascii() and page.isdecimal():
        params["page"] = page
    query = "?" + urlencode(params) if params else ""
    return reverse("administration:user_detail", args=[pk]) + query + "#" + anchor


def _device_summary(device):
    if not device:
        return "Не указано"
    value = device.casefold()
    browser = next((name for token, name in (
        ("edg/", "Edge"), ("edga/", "Edge"), ("edgios/", "Edge"), ("opr/", "Opera"), ("samsungbrowser/", "Samsung Internet"),
        ("firefox/", "Firefox"), ("fxios/", "Firefox"), ("chrome/", "Chrome"),
        ("crios/", "Chrome"), ("safari/", "Safari"),
    ) if token in value), None)
    if browser is None:
        return device if len(device) <= 60 else "Неизвестный браузер"
    system = next((name for token, name in (
        ("android", "Android"), ("iphone", "iOS"), ("ipad", "iPadOS"),
        ("windows", "Windows"), ("macintosh", "macOS"), ("linux", "Linux"),
    ) if token in value), None)
    return f"{browser} · {system}" if system else browser


def account_security_context(request, target, *, form=None):
    if not _can_inspect(request.user, target):
        return None
    section = _security_section(request)
    events = SecurityEvent.objects.filter(user=target).order_by("-created_at", "-pk")
    if section == "logins":
        events = events.filter(kind=SecurityEvent.Kind.LOGIN, created_at__gte=timezone.now() - LOGIN_HISTORY)
    elif section == "email":
        events = events.filter(kind=SecurityEvent.Kind.EMAIL)
    else:
        events = events.filter(kind__in=PASSWORD_KINDS)
    current_page = Paginator(events, 12).get_page(request.GET.get("page"))
    if section == "logins":
        for row in current_page:
            row.device_summary = _device_summary(row.device)
    mode = form.data.get("action") if form is not None else None
    return {
        "section": section,
        "tabs": SECURITY_TABS,
        "can_send_reset": _can_send_reset(target),
        "can_set_password": _active_target(target),
        "email_form": form if form is not None and mode not in PASSWORD_MODES else ResetForm(auto_id="id_email_%s"),
        "temporary_form": form if mode == "temporary" else ResetForm(auto_id="id_temporary_%s"),
        "permanent_form": form if mode == "permanent" else ResetForm(auto_id="id_permanent_%s"),
        "events": current_page,
    }


@panel_permission("users")
@require_GET
def user_security(request, pk):
    valid_id(pk)
    target = get_object_or_404(User, pk=pk)
    if not _can_inspect(request.user, target):
        raise PermissionDenied
    return redirect(_security_url(request, pk, keep_page=True))


@panel_permission("users")
@require_POST
@csrf_protect
@sensitive_post_parameters("actor_password", "otp", "temporary_password")
def user_password_reset(request, pk):
    valid_id(pk)
    if post_reason(request) is None:
        return HttpResponseBadRequest("Укажите причину и проверьте активный аккаунт.")
    mode = request.POST.get("action")
    form = ResetForm(request.POST, auto_id=f"id_{mode if mode in PASSWORD_MODES else 'email'}_%s")
    token = None
    with transaction.atomic():
        locked = {user.pk: user for user in User.objects.select_for_update()
                  .filter(pk__in={pk, request.user.pk}).order_by("pk")}
        actor, target = locked.get(request.user.pk), locked.get(pk)
        if not actor or not target:
            raise Http404
        check_locked_actor(request, actor, "users")
        if not _can_inspect(actor, target):
            raise PermissionDenied
        if form.is_valid():
            action = form.cleaned_data["action"]
            if action in PASSWORD_MODES and not _active_target(target):
                form.add_error(None, "Новый пароль можно задать только для активного аккаунта.")
            elif action == "email" and not _can_send_reset(target):
                form.add_error(None, "У аккаунта нет доступной подтверждённой почты для восстановления.")
            elif _limited("staff-password-reset", actor.pk, 10):
                form.add_error(None, "Слишком много попыток. Повторите позже.")
            elif not actor.check_password(form.cleaned_data["actor_password"]):
                form.add_error("actor_password", "Неверный пароль.")
            else:
                if action in PASSWORD_MODES:
                    password = form.cleaned_data["temporary_password"]
                    try:
                        validate_password(password, target)
                        if target.check_password(password):
                            raise ValidationError("Новый пароль должен отличаться от текущего.")
                    except ValidationError as error:
                        form.add_error("temporary_password", error)
                if not form.errors:
                    if not verify_factor_locked(actor, form.cleaned_data["otp"]):
                        form.add_error("otp", "Введите действительный новый код 2FA.")
                    elif action == "email":
                        token = reserve_password_reset(target)
                        if token:
                            log(actor, "password_reset_link_requested", "user", target.pk, target.username,
                                form.cleaned_data["reason"])
                        else:
                            form.add_error(None, "Подождите две минуты перед повторной отправкой.")
                    else:
                        temporary = action == "temporary"
                        target.set_password(password)
                        target.password_change_required = temporary
                        target.security_version += 1
                        target.save(update_fields=["password", "password_change_required", "security_version"])
                        record_event(request, target, SecurityEvent.Kind.ADMIN_RESET, show_device=False)
                        audit_action = "temporary_password_set" if temporary else "permanent_password_set"
                        log(actor, audit_action, "user", target.pk, target.username,
                            form.cleaned_data["reason"])
                        message = "Временный пароль установлен." if temporary else "Постоянный пароль установлен."
                        messages.success(request, f"{message} Прежние сеансы завершены.",
                                         extra_tags="account-security-notice")
                        return redirect(_security_url(request, pk, anchor="account-security-reset"))

    if token:
        if send_password_reset(request, target, token):
            messages.success(request, "Ссылка отправлена на подтверждённую почту пользователя.",
                             extra_tags="account-security-notice")
        else:
            messages.error(request, "Не удалось отправить ссылку. Проверьте настройки почты и повторите позже.",
                           extra_tags="account-security-notice")
        return redirect(_security_url(request, pk, anchor="account-security-reset"))
    return _user_panel(request, target, reset_form=form, status_code=400)
