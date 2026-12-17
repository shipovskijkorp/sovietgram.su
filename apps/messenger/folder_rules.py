"""Shared folder matching semantics for sidebar, search and archive delivery."""
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from .markdown import mentioned_usernames
from .notifications import unread_messages
from .models import Chat, ChatFolder, Contact

CATEGORIES = ("contacts", "noncontacts", "groups", "channels", "saved")
MAX_FOLDERS = 20
MAX_CHATS = 200
FOLDER_ICONS = ("", "📁", "💬", "👤", "👥", "📢", "⭐", "🆕", "✅", "💼", "🎮", "💡", "🔔", "🔖", "🏠")
FOLDER_COLORS = tuple(range(7))


def requested_folder(user, raw):
    if raw in (None, ""):
        return None
    try:
        pk = int(raw)
        if not 0 < pk <= 9223372036854775807:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise Http404 from None
    folder = ChatFolder.objects.filter(owner=user, pk=pk).first()
    if folder is None:
        raise Http404
    return folder


def category_for_chat(chat, user_id, contact_ids):
    if chat.type == Chat.Type.GROUP:
        return "groups"
    if chat.type == Chat.Type.CHANNEL:
        return "channels"
    if chat.direct_key == f"self:{user_id}":
        return "saved"
    # Use the existing prefetch cache for decorated sidebar chats.
    peer = next((item for item in chat.participants.all() if item.pk != user_id), None)
    return "contacts" if peer and peer.pk in contact_ids else "noncontacts"


def matches_folder(folder, chat_id, category, archived, muted, unread, mentioned=False):
    # Telegram Desktop checks exclusions first; pinned peers are explicit includes
    # even when an automatic rule no longer matches them.
    if chat_id in folder.excluded_chat_ids:
        return False
    if chat_id in folder.included_chat_ids or chat_id in folder.pinned_chat_ids:
        return True
    return (
        category in folder.categories
        and not (folder.exclude_archived and archived)
        and not (folder.exclude_muted and muted and (archived or not mentioned))
        and not (folder.exclude_read and not (unread or mentioned))
    )


def decorate_folder_categories(chats, user, *, include_mentions=False):
    contact_ids = set(Contact.objects.filter(owner=user).values_list("user_id", flat=True))
    candidates = {chat.pk for chat in chats
                  if include_mentions and chat.has_unread_ui and chat.is_muted_ui and not chat.is_archived_ui}
    mentions = set()
    if candidates:
        rows = (unread_messages(user, timezone.now()).filter(
            Q(text__contains="@") | Q(reply_to__sender_id=user.pk), chat_id__in=candidates,
        ).order_by().values_list("chat_id", "text", "reply_to__sender_id").iterator())
        username = user.username.casefold()
        for chat_id, text, reply_sender_id in rows:
            if chat_id in mentions:
                continue
            if reply_sender_id == user.pk or (
                username in text.casefold() and username in mentioned_usernames(text)
            ):
                mentions.add(chat_id)
                if mentions == candidates:
                    break
    for chat in chats:
        chat.folder_category_ui = category_for_chat(chat, user.pk, contact_ids)
        chat.has_unread_mention_ui = chat.pk in mentions


def matching_chats(folder, chats):
    return [
        chat for chat in chats if matches_folder(
            folder, chat.pk, chat.folder_category_ui, chat.is_archived_ui,
            chat.is_muted_ui, chat.has_unread_ui, getattr(chat, "has_unread_mention_ui", False),
        )
    ]


def folder_unread_counts(chats):
    """Count unread conversations once each, separating muted badge state."""
    loud = muted = 0
    for chat in chats:
        if chat.has_unread_ui:
            if chat.is_muted_ui:
                muted += 1
            else:
                loud += 1
    return loud, muted


def keep_in_archive_for_folder(membership):
    user = membership.user
    if not user.keep_folder_chats_archived:
        return False
    folders = list(ChatFolder.objects.filter(owner=user))
    if not folders:
        return False
    contact_ids = set(Contact.objects.filter(owner=user).values_list("user_id", flat=True))
    category = category_for_chat(membership.chat, user.pk, contact_ids)
    # Called for newly delivered incoming messages. The chat is unread now.
    return any(matches_folder(
        folder, membership.chat_id, category, True, membership.notifications_muted, True,
    ) for folder in folders)
