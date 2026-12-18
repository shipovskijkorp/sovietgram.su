"""Private, expiring aliases for replacements initiated by platform staff."""
import hashlib
import unicodedata
from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections
from django.utils import timezone

from .models import AccountIdentityReservation

RESERVATION_PERIOD = timedelta(days=30)
OLD = AccountIdentityReservation.Kind.OLD
PROPOSED = AccountIdentityReservation.Kind.PROPOSED
DISPLAY_NAME = AccountIdentityReservation.Kind.DISPLAY_NAME


def normalize(value):
    return unicodedata.normalize("NFKC", value or "").strip().casefold()


def lock_identity_namespace(*, using=DEFAULT_DB_ALIAS):
    """Serialize claims spanning users, communities, and temporary aliases.

    In a PostgreSQL write transaction acquire this lock before user or chat
    row locks. SQLite serializes writes itself. Ordinary login and reads
    do not need this lock.
    """
    connection = connections[using]
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [0x5347, 0x4944])


def _active(**filters):
    return AccountIdentityReservation.objects.filter(expires_at__gt=timezone.now(), **filters)


def identifier_key(value):
    return hashlib.sha256(normalize(value).encode()).hexdigest()


def unavailable(value, owner_id=None, *, include_own_proposed=True):
    rows = _active(key=identifier_key(value), kind__in=(OLD, PROPOSED))
    if owner_id is not None:
        # The account can reclaim its own historical identifiers, but cannot
        # use its pending email as a public handle.
        own_kinds = (OLD,) if include_own_proposed else (OLD, PROPOSED)
        rows = rows.exclude(user_id=owner_id, kind__in=own_kinds)
    return rows.exists()


def alias_owner_id(value):
    return alias_owner_for_key(identifier_key(value))


def alias_owner_for_key(key):
    return _active(key=key, kind=OLD).values_list("user_id", flat=True).first()


def proposed_email(user):
    return _active(user=user, kind=PROPOSED).first()


def reserve(user, value, kind):
    key = identifier_key(value)
    if kind == DISPLAY_NAME:
        # Display names have never been unique or valid for login. Retain the
        # account's previous name privately without claiming a public address.
        key = f"name:{user.pk}:{key}"
    # Do not replace a live hold belonging to a different account.
    if _active(key=key).exclude(user=user).exists():
        raise ValidationError("Этот адрес зарезервирован.")
    return AccountIdentityReservation.objects.update_or_create(
        key=key, defaults={
            "user": user, "value": value, "kind": kind,
            "expires_at": timezone.now() + RESERVATION_PERIOD,
        },
    )[0]


def show_login_notices(request, user, used_old_identifier):
    if used_old_identifier:
        messages.warning(
            request, "Вы вошли по прежнему логину или адресу почты. "
            "Старые данные действуют для входа только 30 дней после смены. "
            "Используйте актуальный логин или подтверждённую почту.",
        )
    if proposed_email(user):
        messages.warning(
            request, "Администрация назначила новый адрес почты. "
            "Проверьте его и подтвердите в настройках безопасности.",
        )
