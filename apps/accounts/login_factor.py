"""Session-bound second step for the public web login and account adding."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import login
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .backends import EmailOrUsernameBackend
from .forms import LoginFactorForm
from .identity import alias_owner_for_key, identifier_key, show_login_notices
from .models import SecurityEvent, User
from .multiaccount import add_authenticated_account, remember_current_account
from .privacy import account_expired_for_inactivity, remember_session_device
from .security_events import record_event
from .two_factor import verify_factor_locked

PENDING_LOGIN = "sovietgram_pending_login_v1"
LOGIN_FACTOR_TTL = timedelta(minutes=5)
BACKEND = "apps.accounts.backends.EmailOrUsernameBackend"


def clear_login_factor(request):
    request.session.pop(PENDING_LOGIN, None)


def _current_id(request):
    return str(request.user.pk) if request.user.is_authenticated else None


def begin_login_factor(request, user, success_url, *, adding=False):
    # No password or OTP is retained; the hash invalidates the challenge
    # if credentials or the account security version change.
    request.session.cycle_key()
    request.session[PENDING_LOGIN] = {
        "user_id": user.pk,
        "auth_hash": user.get_session_auth_hash(),
        "created": timezone.now().timestamp(),
        "current_id": _current_id(request),
        "adding": adding,
        "identifier_key": getattr(user, "login_identifier_key", None),
        "success_url": success_url,
    }
    return redirect("accounts:login_factor")


def _restart(request, *, expired=False):
    clear_login_factor(request)
    if expired:
        messages.error(request, "Срок подтверждения истёк. Войдите повторно.")
    return redirect("accounts:add_account" if request.user.is_authenticated else "accounts:login")


def _using_old_identifier(user, pending):
    key = pending.get("identifier_key")
    return bool(key and key not in {identifier_key(user.username), identifier_key(user.email)})


def _valid_user(user, pending, now):
    return (
        user is not None
        and EmailOrUsernameBackend().user_can_authenticate(user)
        and user.two_factor_enabled
        and not account_expired_for_inactivity(user, now)
        and constant_time_compare(user.get_session_auth_hash(), pending["auth_hash"])
        and (not _using_old_identifier(user, pending)
             or alias_owner_for_key(pending["identifier_key"]) == user.pk)
    )


@never_cache
@sensitive_post_parameters("otp")
@csrf_protect
@require_http_methods(["GET", "POST"])
def login_factor(request):
    pending = request.session.get(PENDING_LOGIN)
    if not pending:
        return _restart(request)
    now = timezone.now()
    age = now.timestamp() - pending["created"]
    if (
        age < 0 or age >= LOGIN_FACTOR_TTL.total_seconds()
        or pending["current_id"] != _current_id(request)
        or pending["adding"] != request.user.is_authenticated
    ):
        return _restart(request, expired=True)

    form = LoginFactorForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        # Check current account state and consume the factor under the same
        # row lock used by normal authentication (replay and attempt limits).
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=pending["user_id"]).first()
            if not _valid_user(user, pending, now):
                return _restart(request, expired=True)
            verified = verify_factor_locked(user, form.cleaned_data["otp"], now=now)
            if verified:
                clear_login_factor(request)
                if pending["adding"]:
                    if add_authenticated_account(request, user, BACKEND) is None:
                        return _restart(request, expired=True)
                    messages.success(request, f"Аккаунт @{user.username} добавлен.")
                else:
                    login(request, user, backend=BACKEND)
                    remember_current_account(request)
                remember_session_device(request)
                record_event(request, user, SecurityEvent.Kind.LOGIN)
                show_login_notices(request, user, _using_old_identifier(user, pending))
                return redirect(pending["success_url"])
        form.add_error("otp", "Неверный код или превышен лимит попыток.")
    else:
        user = User.objects.filter(pk=pending["user_id"]).first()
        if not _valid_user(user, pending, now):
            return _restart(request, expired=True)

    return render(request, "accounts/login_factor.html", {
        "form": form,
        "adding": pending["adding"],
    })
