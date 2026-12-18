"""Eligibility for adding someone to a group without an invite link."""
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.accounts.comrades import accepted_comrade_ids
from apps.accounts.models import UserBlock

from .models import Chat, ChatParticipant, Message


GROUP_ADD_REQUIRED = "В группу можно добавить товарища или человека, с которым уже есть личная переписка."


def _direct_correspondents(actor):
    sent = Message.objects.filter(chat_id=OuterRef("chat_id"), is_deleted=False).filter(
        Q(sender_id=actor.pk) | Q(sender_id=OuterRef("user_id")),
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
    )
    own_chats = ChatParticipant.objects.filter(user=actor).values("chat_id")
    return ChatParticipant.objects.filter(
        chat_id__in=own_chats, chat__type=Chat.Type.PRIVATE, chat__direct_key__isnull=False,
    ).exclude(user=actor).filter(Exists(sent))


def group_add_candidates(actor, users, *, comrade_ids=None):
    """Filter before any search limit, without returning any DM contents."""
    if comrade_ids is None:
        comrade_ids = accepted_comrade_ids(actor)
    correspondents = _direct_correspondents(actor).filter(user_id=OuterRef("pk"))
    blocks = UserBlock.objects.filter(
        Q(blocker_id=actor.pk, blocked_id=OuterRef("pk"))
        | Q(blocked_id=actor.pk, blocker_id=OuterRef("pk"))
    )
    return users.filter(
        Q(pk__in=comrade_ids) | Q(Exists(correspondents)),
        is_active=True,
        platform_suspended_at__isnull=True,
    ).exclude(pk=actor.pk).filter(~Exists(blocks))
