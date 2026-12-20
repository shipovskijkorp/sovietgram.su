"""Credential recovery and email ownership changes.

Bearer tokens are random, stored only as digests, purpose-bound and consumed
in the same transaction as the credential update. The database enforces the
per-account resend cooldown across Gunicorn workers.
"""
import hashlib
import logging
import re
import secrets
from datetime import timedelta
from ipaddress import ip_address
from smtplib import SMTPRecipientsRefused, SMTPResponseException

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import HASH_SESSION_KEY, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from .models import AccountSecurityRequest, SecurityEvent, User
from .identity import OLD, lock_identity_namespace, normalize, proposed_email, reserve, unavailable
from .security_events import record_event
from .lifecycle import delete_user_account
from .multiaccount import remove_current_account
from .privacy import account_expired_for_inactivity
from .two_factor import verify_factor_locked

logger = logging.getLogger(__name__)
RESET = AccountSecurityRequest.Purpose.PASSWORD_RESET
CHANGE = AccountSecurityRequest.Purpose.EMAIL_CHANGE
COOLDOWN = timedelta(seconds=120)
LIFETIME = {RESET: timedelta(hours=1), CHANGE: timedelta(hours=24)}
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
RESET_RESEND_SESSION = "sovietgram_password_reset_resend"


class RecoveryForm(forms.Form):
    email = forms.EmailField(
        label="Электронная почта", max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}),
    )


class FactorConfirmedForm:
    def configure_factor(self, user):
        if not user.two_factor_enabled:
            self.fields["otp"].widget = forms.HiddenInput()

    def configure_account(self, user):
        self.fields["account_id"].initial = user.pk


class EmailChangeForm(RecoveryForm, FactorConfirmedForm):
    email = forms.EmailField(
        label="Новая или текущая неподтверждённая почта", max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}),
    )
    password = forms.CharField(
        label="Текущий пароль", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    account_id = forms.IntegerField(required=False, widget=forms.HiddenInput())
    otp = forms.CharField(
        label="Код двухфакторной защиты", required=False, max_length=64,
        widget=forms.PasswordInput(attrs={"autocomplete":"one-time-code"}),
    )


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _state(user):
    # Changing either credential or verification status invalidates old links.
    return salted_hmac(
        "sovietgram.account-security.state.v1",
        f"{user.pk}|{user.password}|{user.email}|{user.email_verified_at}"
        + (f"|{user.security_version}" if user.security_version else ""),
        algorithm="sha256",
    ).hexdigest()


def _eligible(user):
    return bool(
        user and user.is_active and user.has_usable_password()
        and not account_expired_for_inactivity(user)
    )


def _email_available(user, email):
    return not unavailable(email, user.pk, include_own_proposed=False) and not User.objects.exclude(pk=user.pk).filter(
        Q(email__iexact=email) | Q(username__iexact=email)
    ).exists()


def _limited(scope, key, limit, window=300):
    # Supplemental abuse control; the database cooldown remains authoritative
    # for sends even when using Django's per-process default cache.
    cache_key = "sovietgram:account-security:" + scope + ":" + hashlib.sha256(
        str(key).encode()
    ).hexdigest()
    if cache.add(cache_key, 1, timeout=window):
        return False
    try:
        return cache.incr(cache_key) > limit
    except ValueError:
        return not cache.add(cache_key, 1, timeout=window)


def _client_key(request):
    raw = request.META.get("REMOTE_ADDR", "")
    try:
        address = ip_address(raw)
        # The bundled Nginx config overwrites X-Real-IP; Gunicorn is bound
        # to loopback. Do not trust forwarded addresses from direct clients.
        if address.is_loopback:
            forwarded = request.META.get("HTTP_X_REAL_IP")
            if forwarded:
                return str(ip_address(forwarded))
        return str(address)
    except ValueError:
        return raw


def _reserve(user, purpose, email, *, requires_account_session=False):
    """Caller holds a row lock on user; all writers use the same lock order."""
    now = timezone.now()
    previous = AccountSecurityRequest.objects.filter(user=user, purpose=purpose).first()
    if previous and now - previous.issued_at < COOLDOWN:
        return None
    token = secrets.token_urlsafe(32)
    digest = _digest(token)
    AccountSecurityRequest.objects.update_or_create(
        user=user, purpose=purpose,
        defaults={
            "token_digest": digest, "email": email, "account_state": _state(user),
            "requires_account_session": requires_account_session,
            "issued_at": now, "expires_at": now + LIFETIME[purpose],
        },
    )
    return token


def _send(request, user, purpose, email, token):
    route = "accounts:password_reset_confirm" if purpose == RESET else "accounts:email_change_confirm"
    path = reverse(route, args=[token])
    origin = settings.SOVIETGRAM_PUBLIC_URL.rstrip("/")
    link = f"{origin}{path}" if origin else request.build_absolute_uri(path)
    subject, action, lifetime = (
        ("Восстановление пароля", "установить новый пароль", "1 час")
        if purpose == RESET else
        ("Подтверждение адреса почты", "подтвердить адрес", "24 часа")
    )
    try:
        count = send_mail(
            f"Sovietgram — {subject}",
            f"Для аккаунта @{user.username}: чтобы {action}, откройте ссылку:\n\n"
            f"{link}\n\nСсылка действует {lifetime} и используется один раз.\n"
            "Если вы не запрашивали это действие, проигнорируйте письмо.",
            settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False,
        )
        if count != 1:
            raise RuntimeError("SMTP backend did not accept the message")
        return True
    except Exception as exc:
        # SMTP replies may include recipient addresses; log only the code.
        code = exc.smtp_code if isinstance(exc, SMTPResponseException) else None
        if isinstance(exc, SMTPRecipientsRefused):
            code = next((reply[0] for reply in exc.recipients.values()), None)
        logger.warning(
            "Failed to send account security mail (purpose=%s, error=%s, smtp_code=%s)",
            purpose, type(exc).__name__, code if isinstance(code, int) else "-",
        )
        AccountSecurityRequest.objects.filter(
            user=user, purpose=purpose, token_digest=_digest(token),
        ).update(token_digest=None)
        return False



def reserve_password_reset(user):
    """Use the ordinary reset token and cooldown; caller locks the user."""
    if not _eligible(user) or not user.email_verified_at or not user.email or user.platform_suspended_at:
        return None
    return _reserve(user, RESET, user.email)


def send_password_reset(request, user, token):
    # Avoid mailing an already invalidated token after a concurrent change.
    current, pending = _candidate(token, RESET)
    if not pending or current.pk != user.pk:
        return False
    return _send(request, current, RESET, pending.email, token)


def _candidate(token, purpose, lock=False):
    if not TOKEN_RE.fullmatch(token):
        return None, None
    digest = _digest(token)
    match = AccountSecurityRequest.objects.filter(
        token_digest=digest, purpose=purpose,
    ).values_list("user_id", flat=True).first()
    if match is None:
        return None, None
    users = User.objects.select_for_update() if lock else User.objects
    user = users.filter(pk=match).first()
    if not _eligible(user):
        return None, None
    requests = AccountSecurityRequest.objects.select_for_update() if lock else AccountSecurityRequest.objects
    pending = requests.filter(user=user, purpose=purpose, token_digest=digest).first()
    if not pending or pending.expires_at <= timezone.now():
        return None, None
    if not constant_time_compare(pending.account_state, _state(user)):
        return None, None
    if purpose == RESET and (not user.email_verified_at or pending.email != user.email):
        return None, None
    return user, pending


def _consume(pending):
    pending.token_digest = None
    pending.save(update_fields=["token_digest"])


def _page(request, *, title, heading, description, form=None, submit="", back=None,
          back_label="Вернуться", status=200, email_settings=False, resend_id=None):
    if back is None:
        back = reverse("messenger:home") if request.user.is_authenticated else reverse("accounts:login")
    response = render(request, "accounts/account_security.html", {
        "title": title, "heading": heading, "description": description,
        "form": form, "submit": submit, "back_url": back, "back_label": back_label,
        "email_settings": email_settings,
        "resend_id": resend_id,
    }, status=status)
    # Preserve HTTPS CSRF fallback without leaking token URLs off-site.
    response["Referrer-Policy"] = "same-origin"
    return response


def _request_reset_for_email(request, email):
    if _limited("reset-ip", _client_key(request), 20):
        return
    with transaction.atomic():
        user = User.objects.select_for_update().filter(
            email__iexact=email, is_active=True, email_verified_at__isnull=False,
        ).first()
        token = reserve_password_reset(user) if user else None
    if token:
        send_password_reset(request, user, token)


@never_cache
@ensure_csrf_cookie
@sensitive_post_parameters("email")
@require_http_methods(["GET", "POST"])
def password_reset_request(request):
    form = RecoveryForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"]
        # Save the submitted address regardless of eligibility. Never put it in
        # the URL or in the resend form, and don't let a stale tab resend a
        # different address from a newer request.
        request.session[RESET_RESEND_SESSION] = {
            "id": secrets.token_urlsafe(16),
            "email": email,
            "expires_at": (timezone.now() + LIFETIME[RESET]).timestamp(),
        }
        _request_reset_for_email(request, email)
        # Identical redirect and response for unknown, inactive, unverified,
        # throttled, and SMTP-failed accounts.
        return redirect("accounts:password_reset_sent")
    return _page(request, title="Восстановление пароля", heading="Забыли пароль?",
                 description="Укажите подтверждённую почту аккаунта.",
                 form=form, submit="Отправить ссылку")


@never_cache
@ensure_csrf_cookie
@sensitive_post_parameters("resend_id")
@require_http_methods(["GET", "POST"])
def password_reset_sent(request):
    resend = request.session.get(RESET_RESEND_SESSION)
    if resend and resend["expires_at"] <= timezone.now().timestamp():
        del request.session[RESET_RESEND_SESSION]
        resend = None
    if request.method == "POST":
        if not resend or not constant_time_compare(request.POST.get("resend_id", ""), resend["id"]):
            return redirect("accounts:password_reset")
        _request_reset_for_email(request, resend["email"])
        return redirect("accounts:password_reset_sent")
    return _page(request, title="Восстановление пароля", heading="Проверьте почту",
                 description="Ссылка на сброс может прийти только на подтверждённую почту активного аккаунта. "
                 "Проверьте папку «Спам». Если письма нет, попробуйте отправить его снова через две минуты.",
                 resend_id=resend["id"] if resend else None,
                 back=reverse("accounts:password_reset"),
                 back_label="Указать другой адрес" if resend else "Указать адрес почты")


@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def password_reset_confirm(request, token):
    with transaction.atomic():
        user, pending = _candidate(token, RESET, lock=request.method == "POST")
        if pending:
            form = SetPasswordForm(user, request.POST if request.method == "POST" else None)
            if request.method == "POST" and form.is_valid():
                if user.password_change_required and user.check_password(form.cleaned_data["new_password1"]):
                    form.add_error("new_password1", "Новый пароль должен отличаться от временного.")
                else:
                    user = form.save(commit=False)
                    user.password_change_required = False
                    user.save(update_fields=["password", "password_change_required"])
                    record_event(request, user, SecurityEvent.Kind.RESET)
                    _consume(pending)
                    # Password-derived hashes invalidate sessions and saved slots.
                    messages.success(request, "Пароль изменён. Войдите с новым паролем.")
                    if request.user.is_authenticated and request.user.pk != user.pk:
                        return redirect("accounts:add_account")
                    return redirect("accounts:login")
            return _page(request, title="Новый пароль", heading="Установите новый пароль",
                         description="После смены пароля прежние сеансы аккаунта завершатся.",
                         form=form, submit="Сохранить пароль",
                         back=reverse("accounts:password_reset"), back_label="Запросить новую ссылку")
    return _invalid(request, RESET)


@login_required
@never_cache
@ensure_csrf_cookie
@sensitive_post_parameters("password", "otp")
@require_http_methods(["GET", "POST"])
def email_change_request(request):
    proposal = proposed_email(request.user)
    form = EmailChangeForm(
        request.POST if request.method == "POST" else None,
        initial={"email": proposal.value if proposal else
                 request.user.email if not request.user.email_verified_at else ""},
    )
    if proposal:
        form.fields["email"].disabled = True
    form.configure_factor(request.user)
    form.configure_account(request.user)
    if request.method == "POST" and form.is_valid():
        email = form.cleaned_data["email"].strip().lower()
        token = None
        actor = form.cleaned_data.get("account_id")
        if actor is not None and actor != request.user.pk:
            form.add_error(None, "Аккаунт изменился. Откройте настройки заново.")
        elif _limited("change-user", request.user.pk, 10):
            form.add_error(None, "Слишком много попыток. Повторите позже.")
        else:
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=request.user.pk)
                current_proposal = proposed_email(user)
                if not constant_time_compare(
                    str(request.session.get(HASH_SESSION_KEY, "")), user.get_session_auth_hash(),
                ):
                    form.add_error(None, "Настройки аккаунта изменились. Войдите заново.")
                elif (proposal and not current_proposal) or (
                    current_proposal and normalize(email) != normalize(current_proposal.value)
                ):
                    form.add_error("email", "Назначенный адрес изменился. Откройте настройки заново.")
                elif not _eligible(user) or not user.check_password(form.cleaned_data["password"]):
                    form.add_error("password", "Неверный пароль.")
                elif user.email_verified_at and email == user.email.casefold():
                    form.add_error("email", "Этот адрес уже подтверждён.")
                elif not _email_available(user, email):
                    form.add_error("email", "Этот адрес недоступен.")
                elif not verify_factor_locked(user, form.cleaned_data.get("otp")):
                    form.add_error("otp", "Нужен действительный код двухфакторной защиты.")
                else:
                    token = _reserve(user, CHANGE, email, requires_account_session=bool(current_proposal))
                    if not token:
                        form.add_error(None, "Подождите две минуты перед повторной отправкой.")
            if token:
                if _send(request, user, CHANGE, email, token):
                    messages.success(request, "Ссылка отправлена. Текущий адрес сохранится до подтверждения.")
                    return redirect("accounts:email_change")
                form.add_error(None, "Не удалось отправить письмо. Повторите через две минуты.")
    return _page(request, title="Электронная почта", heading="Подтвердить или изменить почту",
                 description=f"Текущий адрес: {request.user.email}. "
                 + ("Новый адрес назначен администрацией. Проверьте его перед подтверждением. "
                    if proposal else "")
                 + "Введите пароль. Новый адрес начнёт действовать только после подтверждения.",
                 form=form, submit="Отправить ссылку",
                 back=f"{reverse('messenger:home')}?settings=privacy", back_label="Назад к настройкам",
                 email_settings=True)


@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def email_change_confirm(request, token):
    old_email = None
    try:
        with transaction.atomic():
            if request.method == "POST":
                lock_identity_namespace()
            user, pending = _candidate(token, CHANGE, lock=request.method == "POST")
            if not pending:
                return _invalid(request, CHANGE)
            proposal = proposed_email(user)
            if pending.requires_account_session != bool(proposal) or (
                proposal and normalize(pending.email) != normalize(proposal.value)
            ):
                return _invalid(request, CHANGE)
            if proposal and (request.user.pk != user.pk or not constant_time_compare(
                str(request.session.get(HASH_SESSION_KEY, "")), user.get_session_auth_hash(),
            )):
                return _page(
                    request, title="Подтверждение почты", heading="Сначала войдите в свой аккаунт",
                    description="Войдите в аккаунт, для которого назначен адрес, и снова откройте ссылку.",
                    back=reverse("accounts:add_account" if request.user.is_authenticated else "accounts:login"),
                    status=403,
                )
            if not _email_available(user, pending.email):
                return _invalid(request, CHANGE)
            if request.method == "GET":
                # Email scanners must not consume the link or change credentials.
                return _page(request, title="Подтверждение почты", heading="Подтвердить адрес?",
                             description=f"Подтвердите адрес {pending.email} для @{user.username}.",
                             form=forms.Form(), submit="Подтвердить почту")
            if user.email_verified_at and user.email.casefold() != pending.email.casefold():
                old_email = user.email
            if proposal:
                proposal.delete()
                if normalize(user.email) != normalize(pending.email):
                    reserve(user, user.email, OLD)
            previous_email = user.email if user.email.casefold() != pending.email.casefold() else ""
            user.email = pending.email
            user.email_verified_at = timezone.now()
            user.email_verification_sent_at = None
            user.save(update_fields=["email", "email_verified_at", "email_verification_sent_at"])
            record_event(request, user, SecurityEvent.Kind.EMAIL,
                         previous_email=previous_email, new_email=user.email)
            _consume(pending)
    except (IntegrityError, ValidationError):
        # Another account may have claimed the address since issuance.
        return _invalid(request, CHANGE)
    if old_email:
        try:
            send_mail(
                "Sovietgram — адрес почты изменён",
                f"Адрес почты аккаунта @{user.username} был изменён. "
                "Если это сделали не вы, обратитесь к администрации.",
                settings.DEFAULT_FROM_EMAIL, [old_email], fail_silently=False,
            )
        except Exception:
            logger.warning("Failed to send email-change security alert")
    messages.success(request, "Почта подтверждена.")
    if request.user.is_authenticated and request.user.pk == user.pk:
        return redirect(f"{reverse('messenger:home')}?settings=privacy")
    if request.user.is_authenticated:
        return redirect("accounts:add_account")
    return redirect("accounts:login")


def _invalid(request, purpose):
    back = reverse("accounts:password_reset" if purpose == RESET else "accounts:email_change")
    return _page(request, title="Недействительная ссылка", heading="Ссылка недействительна",
                 description="Ссылка уже использована, устарела или настройки аккаунта изменились. "
                 "Запросите новую ссылку.", back=back, back_label="Запросить новую ссылку",
                 status=400 if request.method == "POST" else 200)


class DeleteAccountForm(forms.Form, FactorConfirmedForm):
    account_id = forms.IntegerField(widget=forms.HiddenInput())
    username = forms.CharField(
        label="Введите имя пользователя для подтверждения", max_length=150,
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
    )
    password = forms.CharField(
        label="Текущий пароль", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )
    otp = forms.CharField(
        label="Код двухфакторной защиты", required=False, max_length=64,
        widget=forms.PasswordInput(attrs={"autocomplete":"one-time-code"}),
    )
    confirm = forms.BooleanField(
        label="Я понимаю, что удаление необратимо.", required=True,
    )


@login_required
@never_cache
@ensure_csrf_cookie
@sensitive_post_parameters("password", "otp")
@require_http_methods(["GET", "POST"])
def delete_account(request):
    """Explicit, password-confirmed use of the existing account lifecycle."""
    form = DeleteAccountForm(
        request.POST if request.method == "POST" else None,
        initial={"account_id": request.user.pk},
    )
    form.configure_factor(request.user)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["account_id"] != request.user.pk:
            form.add_error(None, "Аккаунт изменился. Откройте настройки заново.")
        elif _limited("delete-account", request.user.pk, 5):
            form.add_error(None, "Слишком много попыток. Повторите через пять минут.")
        else:
            deleted = False
            with transaction.atomic():
                user = User.objects.select_for_update().filter(pk=request.user.pk).first()
                if not user or not user.is_active:
                    form.add_error(None, "Аккаунт недоступен.")
                elif user.platform_role or user.is_staff or user.is_superuser:
                    form.add_error(None, "Сначала необходимо снять административные полномочия.")
                elif form.cleaned_data["username"] != user.username:
                    form.add_error("username", "Имя пользователя не совпадает.")
                elif not user.check_password(form.cleaned_data["password"]):
                    form.add_error("password", "Неверный пароль.")
                elif not verify_factor_locked(user, form.cleaned_data.get("otp")):
                    form.add_error("otp", "Нужен действительный код двухфакторной защиты.")
                else:
                    delete_user_account(user)
                    deleted = True
            if deleted:
                # Keep other valid accounts in this browser, but remove the
                # deleted account's slot. Other sessions cannot authenticate.
                switched = remove_current_account(request)
                if switched is not None:
                    messages.success(request, "Аккаунт удалён. Выполнено переключение на другой аккаунт.")
                    return redirect("messenger:home")
                logout(request)
                messages.success(request, "Аккаунт удалён.")
                return redirect("accounts:login")
    return _page(
        request, title="Удаление аккаунта", heading="Удалить аккаунт навсегда?",
        description=(
            f"@{request.user.username}: профиль, избранное, личные переписки "
            "и их вложения будут удалены у обоих собеседников. Ваши сообщения "
            "в группах и каналах будут удалены. Если в вашем сообществе есть "
            "другие участники, права владельца будут переданы им; пустые "
            "сообщества будут удалены. Восстановить данные нельзя."
        ),
        form=form, submit="Удалить аккаунт навсегда",
        back=f"{reverse('messenger:home')}?settings=privacy",
        back_label="Отмена — вернуться к настройкам",
    )
