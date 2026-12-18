from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Comradeship, User, UserBlock, default_comrade_permissions

PERMISSION_LABELS = {
    "everyone": "Все",
    "mutual_comrades": "Общие товарищи",
    "shared_groups": "Общие группы",
    "shared_channels": "Общие каналы",
}

ACTION_LABELS = {
    "request": "Заявка отправлена.",
    "accept": "Заявка принята.",
    "decline": "Заявка отклонена.",
    "cancel": "Заявка отозвана.",
    "remove": "Товарищ удалён.",
}


def comrade_permissions(user):
    raw = user.comrade_permissions
    return {
        key: raw[key] if isinstance(raw, dict) and type(raw.get(key)) is bool else default
        for key, default in default_comrade_permissions().items()
    }


def update_comrade_permissions(user, values):
    if not isinstance(values, dict) or set(values) != PERMISSION_LABELS.keys() or any(
        type(value) is not bool for value in values.values()
    ):
        raise ValueError("Укажите допустимые настройки заявок.")
    values = dict(values)
    if values["everyone"]:
        values = default_comrade_permissions()
    User.objects.filter(pk=user.pk).update(comrade_permissions=values)
    user.comrade_permissions = values
    return values


def _clear_aliases(user, other):
    from apps.messenger.models import Contact

    Contact.objects.filter(Q(owner=user, user=other) | Q(owner=other, user=user)).delete()


def _pair_ids(user, other):
    return min(user.pk, other.pk), max(user.pk, other.pk)


def _pair_rows(user, other):
    first, second = _pair_ids(user, other)
    return Comradeship.objects.filter(first_id=first, second_id=second)


def blocked_peer_ids(user):
    return {
        blocked if blocker == user.pk else blocker
        for blocker, blocked in UserBlock.objects.filter(
            Q(blocker_id=user.pk) | Q(blocked_id=user.pk)
        ).values_list("blocker_id", "blocked_id")
    }


def comrade_rows(user):
    return Comradeship.objects.filter(
        Q(first=user, second__is_active=True) | Q(second=user, first__is_active=True)
    )


def accepted_comrade_ids(user):
    if not getattr(user, "pk", None):
        return set()
    return {
        second if first == user.pk else first
        for first, second in comrade_rows(user).filter(accepted_at__isnull=False).values_list("first_id", "second_id")
    } - blocked_peer_ids(user)


def are_comrades(user, other):
    if not getattr(user, "pk", None) or not getattr(other, "pk", None) or user.pk == other.pk:
        return False
    if not user.is_active or not other.is_active:
        return False
    from .privacy import is_blocked_between

    return _pair_rows(user, other).filter(accepted_at__isnull=False).exists() and not is_blocked_between(user, other)


def row_state(user, row):
    if row.accepted_at is not None:
        return "accepted"
    is_sender = (row.first_id == user.pk) == row.requested_by_first
    return "outgoing" if is_sender else "incoming"


def comrade_state(user, other):
    from .privacy import is_blocked_between

    if not getattr(user, "pk", None) or user.pk == other.pk or is_blocked_between(user, other):
        return "unavailable"
    row = _pair_rows(user, other).first()
    return row_state(user, row) if row else "none"


def may_request_comradeship(sender, recipient):
    from .privacy import is_blocked_between

    if sender.pk == recipient.pk or not sender.is_active or not recipient.is_active or is_blocked_between(sender, recipient):
        return False
    permissions = comrade_permissions(recipient)
    if permissions["everyone"]:
        return True
    if permissions["mutual_comrades"] and accepted_comrade_ids(sender) & accepted_comrade_ids(recipient):
        return True
    from apps.messenger.models import Chat, ChatParticipant, ChatMemberModeration

    kinds = []
    if permissions["shared_groups"]:
        kinds.append(Chat.Type.GROUP)
    if permissions["shared_channels"]:
        kinds.append(Chat.Type.CHANNEL)
    if not kinds:
        return False

    def active_community_ids(user):
        active_bans = ChatMemberModeration.objects.filter(user=user, banned=True).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        )
        return ChatParticipant.objects.filter(user=user, is_hidden=False, chat__type__in=kinds).exclude(
            chat_id__in=active_bans.values("chat_id")
        ).values("chat_id")

    return active_community_ids(sender).filter(chat_id__in=active_community_ids(recipient)).exists()


def _lock_users(user, other):
    return {entry.pk: entry for entry in User.objects.select_for_update().filter(
        pk__in=(user.pk, other.pk), is_active=True
    ).order_by("pk")}


@transaction.atomic
def change_comradeship(user, other, action):
    from .privacy import is_blocked_between

    if user.pk == other.pk:
        raise ValueError("Действие недоступно.")
    locked = _lock_users(user, other)
    if len(locked) != 2 or is_blocked_between(user, other):
        raise ValueError("Действие недоступно.")
    user, other = locked[user.pk], locked[other.pk]
    rows = _pair_rows(user, other)
    row = rows.first()
    state = row_state(user, row) if row else "none"
    if action == "request" and state == "none":
        if not may_request_comradeship(user, other):
            raise ValueError("Не удалось отправить заявку.")
        first, second = _pair_ids(user, other)
        Comradeship.objects.create(first_id=first, second_id=second, requested_by_first=user.pk == first)
        return "outgoing"
    if action == "accept" and state == "incoming":
        rows.update(accepted_at=timezone.now())
        return "accepted"
    if (action, state) in {("decline", "incoming"), ("cancel", "outgoing"), ("remove", "accepted")}:
        rows.delete()
        if action == "remove":
            _clear_aliases(user, other)
        return "none"
    raise ValueError("Заявка или связь уже изменилась. Обновите список.")


@transaction.atomic
def block_comrade_pair(user, other):
    _lock_users(user, other)
    UserBlock.objects.get_or_create(blocker=user, blocked=other)
    _pair_rows(user, other).delete()
    _clear_aliases(user, other)
