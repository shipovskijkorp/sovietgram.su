"""Privileged account history and audited recovery operations."""
from django import forms
from django.contrib import messages
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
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
from .views import log, ordinary, page, panel, post_reason, valid_id


class ResetForm(forms.Form):
    action = forms.ChoiceField(choices=(("email", "Ссылка на почту"), ("temporary", "Временный пароль")))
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
        label="Временный пароль пользователя", required=False, strip=False, max_length=4096,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean(self):
        data = super().clean()
        if data.get("action") == "temporary" and not data.get("temporary_password"):
            self.add_error("temporary_password", "Введите временный пароль.")
        return data


def _can_inspect(actor, target):
    return actor.pk != target.pk and ordinary(target)


def _active_target(target):
    return target.is_active and not target.platform_suspended_at and not account_expired_for_inactivity(target)


def _can_send_reset(target):
    return bool(_active_target(target) and target.email_verified_at and target.email and target.has_usable_password())


def _can_set_temporary(target):
    return _active_target(target) and target.two_factor_enabled


def _security_panel(request, target, *, form=None, status=200):
    section = request.GET.get("section", "logins")
    if section not in ("logins", "email", "password"):
        section = "logins"
    events = SecurityEvent.objects.filter(user=target).order_by("-created_at", "-pk")
    if section == "logins":
        events = events.filter(kind=SecurityEvent.Kind.LOGIN, created_at__gte=timezone.now() - LOGIN_HISTORY)
    elif section == "email":
        events = events.filter(kind=SecurityEvent.Kind.EMAIL)
    else:
        events = events.filter(kind__in=PASSWORD_KINDS)
    return panel(
        request, "user_security", target=target, status_code=status, section=section,
        can_send_reset=_can_send_reset(target), can_set_temporary=_can_set_temporary(target),
        email_form=form if form is not None and form.data.get("action") != "temporary"
                   else ResetForm(auto_id="id_email_%s"),
        temporary_form=form if form is not None and form.data.get("action") == "temporary"
                        else ResetForm(auto_id="id_temporary_%s"),
        rows=page(request, events),
    )


@panel_permission("users")
@require_GET
def user_security(request, pk):
    valid_id(pk)
    target = get_object_or_404(User, pk=pk)
    if not _can_inspect(request.user, target):
        raise PermissionDenied
    return _security_panel(request, target)


@panel_permission("users")
@require_POST
@csrf_protect
@sensitive_post_parameters("actor_password", "otp", "temporary_password")
def user_password_reset(request, pk):
    valid_id(pk)
    if post_reason(request) is None:
        return HttpResponseBadRequest("Укажите причину и проверьте активный аккаунт.")
    form = ResetForm(request.POST, auto_id=(
        "id_temporary_%s" if request.POST.get("action") == "temporary" else "id_email_%s"
    ))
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
            if action == "temporary" and not _can_set_temporary(target):
                form.add_error(None, "Временный пароль доступен только для активного аккаунта с 2FA.")
            elif action == "email" and not _can_send_reset(target):
                form.add_error(None, "У аккаунта нет доступной подтверждённой почты для восстановления.")
            elif _limited("staff-password-reset", actor.pk, 10):
                form.add_error(None, "Слишком много попыток. Повторите позже.")
            elif not actor.check_password(form.cleaned_data["actor_password"]):
                form.add_error("actor_password", "Неверный пароль.")
            else:
                if action == "temporary":
                    password = form.cleaned_data["temporary_password"]
                    try:
                        validate_password(password, target)
                        if target.check_password(password):
                            raise ValidationError("Временный пароль должен отличаться от текущего.")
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
                        target.set_password(password)
                        target.password_change_required = True
                        target.security_version += 1
                        target.save(update_fields=["password", "password_change_required", "security_version"])
                        record_event(request, target, SecurityEvent.Kind.ADMIN_RESET, show_device=False)
                        log(actor, "temporary_password_set", "user", target.pk, target.username,
                            form.cleaned_data["reason"])
                        messages.success(request, "Временный пароль установлен. Прежние сеансы завершены.")
                        return redirect("administration:user_security", pk=pk)

    if token:
        if send_password_reset(request, target, token):
            messages.success(request, "Ссылка отправлена на подтверждённую почту пользователя.")
        else:
            messages.error(request, "Не удалось отправить ссылку. Проверьте настройки почты и повторите позже.")
        return redirect("administration:user_security", pk=pk)
    return _security_panel(request, target, form=form, status=400)
