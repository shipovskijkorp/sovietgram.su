from pathlib import Path

from django.db import transaction
from django.db.models import BigIntegerField, Case, Count, F, Max, Q, Value, When
from django.urls import reverse
from django.utils import timezone

from apps.accounts.privacy import privacy_allows

from .platform_community import community_url, scope_active
from .chat_links import chat_url, direct_key

from .markdown import render_message_markdown
from .todos import task_payload
from .folder_rules import keep_in_archive_for_folder
from .community_permissions import has_admin_right
from .models import (
    Chat,
    ChannelComment,
    ChatParticipant,
    Contact,
    Message,
    MessageAttachment,
    MessageReaction,
    PinnedMessage,
    VoiceMessagePlayback,
)


@transaction.atomic
def get_or_create_direct_chat(first_user, second_user):
    if first_user.pk == second_user.pk:
        key = direct_key(first_user.pk, second_user.pk)
        chat, created = Chat.objects.get_or_create(
            direct_key=key,
            defaults={
                "type": Chat.Type.PRIVATE,
                "auto_delete_seconds": int(
                    getattr(first_user, "default_auto_delete_seconds", 0) or 0
                ),
            },
        )
        if created:
            ChatParticipant.objects.create(
                chat=chat,
                user=first_user,
                role=ChatParticipant.Role.MEMBER,
            )
        return chat

    key = direct_key(first_user.pk, second_user.pk)
    chat, created = Chat.objects.get_or_create(
        direct_key=key,
        defaults={
            "type": Chat.Type.PRIVATE,
            "auto_delete_seconds": int(
                getattr(first_user, "default_auto_delete_seconds", 0) or 0
            ),
        },
    )
    if created:
        ChatParticipant.objects.bulk_create(
            [
                ChatParticipant(
                    chat=chat,
                    user=first_user,
                    role=ChatParticipant.Role.MEMBER,
                ),
                ChatParticipant(
                    chat=chat,
                    user=second_user,
                    role=ChatParticipant.Role.MEMBER,
                ),
            ]
        )
    return chat


def other_user_for_chat(chat, current_user):
    return next(
        (participant for participant in chat.participants.all() if participant.pk != current_user.pk),
        current_user,
    )


def mark_chat_read(chat, user, message=None):
    if message is None:
        message = chat.messages.filter(is_deleted=False).order_by("-id").first()
    if message is None:
        return
    if message.chat_id != chat.pk:
        return
    # A late request from a second tab must never move the cursor backwards.
    ChatParticipant.objects.filter(
        chat=chat, user=user, read_through_id__lt=message.pk,
    ).filter(
        Q(last_read_message__isnull=True) | Q(last_read_message_id__lt=message.pk)
    ).update(last_read_message=message, read_through_id=message.pk)


def touch_chat(chat):
    Chat.objects.filter(pk=chat.pk).update(updated_at=timezone.now())


def set_membership_archived(membership, archived):
    """A folder change removes the old folder's pin, not its notification or read settings."""
    if membership.is_archived == archived:
        return False
    membership.is_archived = archived
    membership.is_pinned = False
    membership.pin_order = 0
    membership.save(update_fields=["is_archived", "is_pinned", "pin_order"])
    return True


def set_membership_pinned(membership, pinned):
    """Call under the account and membership row locks."""
    if membership.is_pinned == pinned:
        return False
    membership.is_pinned = pinned
    membership.pin_order = (
        (ChatParticipant.objects.filter(
            user_id=membership.user_id, is_archived=membership.is_archived,
            is_hidden=False, is_pinned=True,
        ).aggregate(position=Max("pin_order"))["position"] or 0) + 1
        if pinned else 0
    )
    membership.save(update_fields=["is_pinned", "pin_order"])
    return True


def invited_membership_defaults(inviter, invitee, known_contact=None):
    """Auto-archive only unsolicited additions, not a voluntary join."""
    if not invitee.archive_unknown_chats or inviter.pk == invitee.pk:
        return {}
    if known_contact is None:
        known_contact = Contact.objects.filter(owner=invitee, user=inviter).exists()
    return {} if known_contact else {"is_archived": True, "is_muted": True}


def apply_archive_rules_on_new_message(chat, message, *, preserve_sender_state=False):
    """Mirror Telegram archive behavior for a newly delivered message."""
    sender = message.sender
    had_previous_messages = chat.messages.filter(
        is_deleted=False,
    ).exclude(pk=message.pk).exists()

    memberships = list(
        ChatParticipant.objects.filter(chat=chat)
        .select_related("user")
    )
    for membership in memberships:
        if membership.user_id == sender.pk:
            # Reopening or sending into a locally deleted chat makes it visible
            # again, but still does not pull the sender's own archived chat out.
            if membership.is_hidden and not preserve_sender_state:
                ChatParticipant.objects.filter(pk=membership.pk).update(
                    is_hidden=False,
                )
            continue

        if membership.is_hidden:
            ChatParticipant.objects.filter(pk=membership.pk).update(
                is_hidden=False,
            )
            membership.is_hidden = False

        user = membership.user

        # Telegram's "Archive and Mute New Chats from Unknown Users".
        if (
            chat.type == Chat.Type.PRIVATE
            and user.archive_unknown_chats
            and not had_previous_messages
            and not Contact.objects.filter(owner=user, user=sender).exists()
        ):
            ChatParticipant.objects.filter(pk=membership.pk).update(
                is_archived=True,
                is_pinned=Case(When(is_archived=False, then=Value(False)), default=F("is_pinned")),
                pin_order=Case(When(is_archived=False, then=Value(0)), default=F("pin_order"), output_field=BigIntegerField()),
                is_muted=True,
                muted_until=None,
            )
            continue

        # Muted chats stay archived. Unmuted chats return to the main list on
        # incoming messages unless "Always Keep Archived" is enabled.
        if (
            membership.is_archived
            and not membership.notifications_muted
            and not user.keep_archived_chats
            and not keep_in_archive_for_folder(membership)
        ):
            # Recheck the live state so a concurrent mute/keep-archive
            # preference change is not overwritten by the old snapshot.
            ChatParticipant.objects.filter(
                pk=membership.pk, is_archived=True, user__keep_archived_chats=False,
            ).filter(
                Q(is_muted=False) | Q(muted_until__lte=timezone.now())
            ).update(is_archived=False, is_pinned=False, pin_order=0)


def attachment_kind(uploaded):
    content_type = (getattr(uploaded, "content_type", "") or "").lower()
    if content_type.startswith("image/"):
        return MessageAttachment.Kind.IMAGE
    if content_type.startswith("video/"):
        return MessageAttachment.Kind.VIDEO
    if content_type.startswith("audio/"):
        return MessageAttachment.Kind.AUDIO
    return MessageAttachment.Kind.FILE


def clone_attachments(source_message, target_message):
    for attachment in source_message.attachments.all():
        attachment.file.open("rb")
        try:
            clone = MessageAttachment(
                message=target_message,
                kind=attachment.kind,
                original_name=attachment.original_name,
                mime_type=attachment.mime_type,
                size=attachment.size,
                duration_ms=attachment.duration_ms,
                waveform=list(attachment.waveform or []),
                is_spoiler=attachment.is_spoiler,
            )
            clone.file.save(
                Path(attachment.original_name).name or "file",
                attachment.file,
                save=False,
            )
            clone.save()
        finally:
            attachment.file.close()


def delete_message_content(message):
    PinnedMessage.objects.filter(message=message).delete()
    message.hidden_for_users.all().delete()
    for attachment in list(message.attachments.all()):
        if attachment.file:
            attachment.file.delete(save=False)
        attachment.delete()
    message.text = ""
    message.special_type = Message.SpecialType.NONE
    message.special_data = {}
    message.is_deleted = True
    message.edited_at = None
    message.save(
        update_fields=(
            "text",
            "special_type",
            "special_data",
            "is_deleted",
            "edited_at",
            "updated_at",
        )
    )
    # Mark the message deleted before removing reactions so concurrent
    # requests cannot recreate a reaction on a soft-deleted message.
    message.reactions.all().delete()
    message.channel_comments.all().delete()


def visible_chat_attachments(chat, membership):
    """Use the same visibility rules in all shared media surfaces."""
    if membership.is_hidden:
        return MessageAttachment.objects.none()
    query = MessageAttachment.objects.filter(
        Q(message__expires_at__isnull=True) | Q(message__expires_at__gt=timezone.now()),
        message__chat=chat,
        message__is_deleted=False,
        message_id__gt=membership.cleared_before_message_id,
    ).exclude(message__hidden_for_users__user_id=membership.user_id)
    if (
        chat.type != Chat.Type.PRIVATE
        and not chat.history_visible_to_new_members
        and not membership.can_see_pre_join_history
    ):
        query = query.filter(message__created_at__gte=membership.joined_at)
    return query.order_by("-pk")


def shared_attachment_payload(attachment, chat, viewer=None, *, address=None):
    address = address or chat_url(chat, viewer)
    return {
        "id": attachment.pk,
        "kind": attachment.kind,
        "is_spoiler": attachment.is_spoiler,
        "name": attachment.original_name,
        "size": attachment.size,
        "url": attachment_url(attachment),
        "thumbnail_url": community_url(reverse("messenger:thumbnail_attachment", args=[attachment.pk]), chat.pk)
            if attachment.kind in {MessageAttachment.Kind.IMAGE, MessageAttachment.Kind.STICKER} else "",
        "download_url": "" if chat.protect_content else community_url(
            reverse("messenger:download_attachment", args=[attachment.pk]), chat.pk
        ),
        "created_at": timezone.localtime(attachment.created_at).strftime("%d.%m.%Y %H:%M"),
        "message_url": community_url(
            f"{address}?message={attachment.message_id}#message-{attachment.message_id}", chat.pk
        ),
    }


def attachment_url(attachment):
    name = "download_attachment" if attachment.kind == MessageAttachment.Kind.FILE else "view_attachment"
    url = reverse(f"messenger:{name}", args=[attachment.pk])
    return community_url(url, attachment.message.chat_id) if scope_active() else url


def serialize_special_content(message, current_user):
    data = message.special_data or {}
    special_type = message.special_type or ""
    if not special_type:
        return None

    if special_type == Message.SpecialType.POLL:
        options = data.get("options") or []
        selected_indexes = []
        voter_ids = set()
        for index, option in enumerate(options):
            voters = set()
            for value in option.get("voters") or []:
                try:
                    voters.add(int(value))
                except (TypeError, ValueError):
                    continue
            voter_ids.update(voters)
            if current_user.pk in voters:
                selected_indexes.append(index)

        total_voters = max(1, len(voter_ids))
        anonymous = bool(data.get("anonymous", True))
        voter_names = {}
        if not anonymous and voter_ids:
            voter_names = {
                user.pk: user.display_name
                for user in message.chat.participants.filter(pk__in=voter_ids)
            }
        quiz = bool(data.get("quiz"))
        reveal_quiz = bool(selected_indexes) or message.sender_id == current_user.pk
        correct_index = data.get("correct_option")
        closed = bool(data.get("closed", False))
        can_close = message.sender_id == current_user.pk
        if not can_close and not closed and message.chat.type != Chat.Type.PRIVATE:
            membership = ChatParticipant.objects.filter(chat=message.chat, user=current_user).first()
            can_close = has_admin_right(membership, "edit_messages")
        serialized_options = []
        for index, option in enumerate(options):
            voters = option.get("voters") or []
            votes = len(voters)
            serialized_options.append(
                {
                    "index": index,
                    "text": str(option.get("text", ""))[:100],
                    "votes": votes,
                    "percent": round((votes / total_voters) * 100) if votes else 0,
                    "selected": index in selected_indexes,
                    "correct": bool(
                        quiz
                        and reveal_quiz
                        and isinstance(correct_index, int)
                        and index == correct_index
                    ),
                    "voter_names": (
                        [
                            voter_names.get(int(user_id), "Пользователь")
                            for user_id in voters
                            if str(user_id).isdigit()
                        ]
                        if not anonymous
                        else []
                    ),
                }
            )
        return {
            "type": "poll",
            "question": str(data.get("question", ""))[:255],
            "anonymous": anonymous,
            "multiple": bool(data.get("multiple", False)) and not quiz,
            "quiz": quiz,
            "closed": closed,
            "can_close": can_close and not closed,
            "can_vote": not closed and not (quiz and selected_indexes),
            "total_voters": len(voter_ids),
            "selected_indexes": selected_indexes,
            "options": serialized_options,
            "explanation": (
                str(data.get("explanation", ""))[:500]
                if quiz and reveal_quiz
                else ""
            ),
            "action_url": reverse(
                "messenger:special_message_action",
                args=[message.chat_id, message.pk],
            ),
        }

    if special_type == Message.SpecialType.TODO:
        is_author = message.sender_id == current_user.pk
        tasks = []
        today = timezone.localdate()
        for index, task in enumerate(data.get("tasks") or []):
            tasks.append(
                {
                    "index": index,
                    "text": str(task.get("text", ""))[:160],
                    "done": bool(task.get("done", False)),
                    **task_payload(task, today),
                }
            )
        return {
            "type": "todo",
            "completed": sum(task["done"] for task in tasks),
            "total": len(tasks),
            "can_edit_due": is_author,
            "title": str(data.get("title", ""))[:255],
            "tasks": tasks,
            "allow_others_add": bool(data.get("allow_others_add", False)),
            "allow_others_mark": bool(data.get("allow_others_mark", True)),
            "can_add": is_author or bool(data.get("allow_others_add", False)),
            "can_toggle": is_author or bool(data.get("allow_others_mark", True)),
            "action_url": reverse(
                "messenger:special_message_action",
                args=[message.chat_id, message.pk],
            ),
        }

    if special_type == Message.SpecialType.ARTICLE:
        can_edit = message.sender_id == current_user.pk
        if not can_edit and message.chat.type != Chat.Type.PRIVATE:
            member = ChatParticipant.objects.filter(chat=message.chat, user=current_user).first()
            can_edit = has_admin_right(member, "edit_messages")
        return {
            "type": "article",
            "title": str(data.get("title", ""))[:200],
            "subtitle": str(data.get("subtitle", ""))[:300],
            "body": str(data.get("body", ""))[:40000],
            "format": str(data.get("format", "sovietgram-markdown-v1"))[:64],
            "can_edit": can_edit,
            "action_url": reverse(
                "messenger:special_message_action",
                args=[message.chat_id, message.pk],
            ),
        }

    if special_type == Message.SpecialType.LOCATION:
        return {
            "type": "location",
            "label": str(data.get("label", ""))[:120],
            "latitude": data.get("latitude"),
            "longitude": data.get("longitude"),
        }

    return None


def visible_forward_username(message, viewer):
    """Honor the original sender's *current* privacy rules for every viewer."""
    username = message.forwarded_from_username
    if not username or not message.forwarded_from_id:
        return ""
    origin = message.forwarded_from
    if origin is None or not privacy_allows(origin.sender, viewer, "forwards"):
        return ""
    # Resolve the origin's current username: a recycled old username must
    # never link a forwarded message to a different account.
    return origin.sender.username


def serialize_reactions(message, current_user):
    if message.is_deleted:
        return []
    counts = {}
    selected = set()
    for reaction in message.reactions.all():
        counts[reaction.emoji] = counts.get(reaction.emoji, 0) + 1
        if reaction.user_id == current_user.pk:
            selected.add(reaction.emoji)
    return [
        {"emoji": emoji, "count": counts[emoji], "selected": emoji in selected}
        for emoji in MessageReaction.Emoji.values if emoji in counts
    ]


def discussion_counts(post_ids):
    ids = set(post_ids)
    if not ids:
        return {}
    counts = dict(
        ChannelComment.objects.filter(post_id__in=ids, is_deleted=False)
        .order_by().values("post_id").annotate(total=Count("pk")).values_list("post_id", "total")
    )
    return {pk: counts.get(pk, 0) for pk in ids}


def serialize_message(message, current_user, other_last_read_id=0, pinned_ids=None):
    pinned_ids = pinned_ids or set()
    reply = message.reply_to
    reply_data = None
    if reply is not None:
        reply_data = {
            "id": reply.pk,
            "sender_name": reply.sender.display_name,
            "preview": reply.preview[:180],
            "is_deleted": reply.is_deleted,
        }
        quote = message.reply_quote_text
        if quote:
            reply_data["quote"] = quote

    attachments = []
    if not message.is_deleted:
        attachment_items = list(message.attachments.all())
        listened_ids = set()
        voice_ids = [
            attachment.pk
            for attachment in attachment_items
            if attachment.kind in {MessageAttachment.Kind.VOICE, MessageAttachment.Kind.VIDEO_NOTE}
        ]
        if voice_ids:
            listened_ids = set(
                VoiceMessagePlayback.objects.filter(
                    user=current_user,
                    attachment_id__in=voice_ids,
                ).values_list("attachment_id", flat=True)
            )
        attachments = [
            {
                "id": attachment.pk,
                "kind": attachment.kind,
                "is_spoiler": attachment.is_spoiler,
                "name": attachment.original_name,
                "url": attachment_url(attachment),
                "size": attachment.size,
                "mime_type": attachment.mime_type,
                "duration_ms": int(attachment.duration_ms or 0),
                "waveform": list(attachment.waveform or []),
                "listened": (
                    True
                    if message.sender_id == current_user.pk
                    else attachment.pk in listened_ids
                ),
                "mark_played_url": (
                    reverse("messenger:mark_voice_played", args=[attachment.pk])
                    if attachment.kind in {MessageAttachment.Kind.VOICE, MessageAttachment.Kind.VIDEO_NOTE}
                    else ""
                ),
            }
            for attachment in attachment_items
        ]

    is_own = message.sender_id == current_user.pk
    forwarded_username = visible_forward_username(message, current_user)
    return {
        "id": message.pk,
        "text": "" if message.is_deleted else message.text,
        "markdown_html": (
            render_message_markdown(message.text, f"message-{message.pk}")
            if not message.is_deleted and not message.special_type else ""
        ),
        "sender_id": message.sender_id,
        "sender_name": message.sender.display_name,
        "sender_username": message.sender.username,
        "show_group_author": message.chat.type == Chat.Type.GROUP and not message.is_deleted,
        "sender_title": (message.sender_title if not message.is_deleted and
                         (message.chat.type == Chat.Type.GROUP or message.signature_name) else ""),
        "is_own": is_own,
        "silent": message.silent,
        "is_deleted": message.is_deleted,
        "is_edited": bool(message.edited_at) and not message.is_deleted,
        "is_read": bool(is_own and message.pk <= other_last_read_id),
        "is_pinned": message.pk in pinned_ids,
        "created_at": message.created_at.isoformat(),
        "updated_at": message.updated_at.isoformat(),
        "revision": message.sync_revision,
        "time": timezone.localtime(message.created_at).strftime("%H:%M"),
        "reply": reply_data,
        "forwarded": {
            "name": message.forwarded_from_name,
            "username": forwarded_username,
            "profile_url": (
                reverse(
                    "accounts:public_profile",
                    args=[forwarded_username],
                )
                if forwarded_username
                else ""
            ),
        } if message.forwarded_from_name else None,
        "signature_name": message.signature_name,
        "special": (
            None
            if message.is_deleted
            else serialize_special_content(message, current_user)
        ),
        "attachments": attachments,
        "reaction_version": message.reaction_version,
        "reactions": serialize_reactions(message, current_user),
        "urls": {
            "discussion": reverse("messenger:channel_discussion", args=[message.chat_id, message.pk])
                if message.chat.type == Chat.Type.CHANNEL and not message.is_deleted else "",
            "reaction": reverse("messenger:message_reaction", args=[message.chat_id, message.pk]),
            "reactors": reverse("messenger:message_reactors", args=[message.chat_id, message.pk]),
            "edit": reverse("messenger:edit_message", args=[message.chat_id, message.pk]),
            "delete": reverse("messenger:delete_message", args=[message.chat_id, message.pk]),
            "forward": reverse("messenger:forward_message", args=[message.chat_id, message.pk]),
            "pin": reverse("messenger:pin_message", args=[message.chat_id, message.pk]),
            "readers": reverse("messenger:message_readers", args=[message.chat_id, message.pk])
                if is_own and message.chat.type == Chat.Type.GROUP and not message.is_deleted else "",
        },
    }


def serialize_pins(chat):
    pins = (
        PinnedMessage.objects.filter(chat=chat, message__is_deleted=False)
        .select_related("message", "message__sender")
        .order_by("-pinned_at", "-id")[:8]
    )
    return [
        {
            "id": pin.pk,
            "message_id": pin.message_id,
            "sender_name": pin.message.sender.display_name,
            "preview": pin.message.preview[:180],
        }
        for pin in pins
    ]



def purge_expired_messages(limit=100):
    if limit <= 0:
        return 0
    now = timezone.now()
    expired = list(
        Message.objects.filter(
            expires_at__isnull=False,
            expires_at__lte=now,
        ).order_by("expires_at", "id").values_list("pk", "chat_id")[:limit]
    )
    deleted = 0
    for message_id, chat_id in expired:
        with transaction.atomic():
            # Use the same chat-before-message lock order as chat mutations.
            # Recheck after acquiring the lock: a concurrent cleanup may
            # already have removed the candidate.
            if not Chat.objects.select_for_update().filter(pk=chat_id).first():
                continue
            message = Message.objects.select_for_update().filter(
                pk=message_id, chat_id=chat_id, expires_at__lte=now,
            ).first()
            if message is None:
                continue
            delete_message_content(message)
            message.delete()
            deleted += 1
    return deleted
