"""Owner-equivalent moderation, scoped to one community and the real admin.

A grant does not add a participant, borrow the owner's identity, or affect
ordinary requests from another tab. It is valid only in this login session.
"""
from contextvars import ContextVar
from functools import wraps
from secrets import token_urlsafe
from time import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_POST

from apps.administration.models import PlatformAudit
from apps.administration.permissions import check_locked_actor, panel_permission

from .models import Chat, ChatParticipant, MessageAttachment

SESSION_KEY = "platform_community_access"
MODE_PARAM = "platform_mode"
TTL = 30 * 60
COLLECTIVE = (Chat.Type.GROUP, Chat.Type.CHANNEL)
_scope = ContextVar("platform_community_scope", default=None)


def scoped_chat(user, chat_id):
    scope = _scope.get()
    if scope and user.pk == scope[0] and chat_id == scope[1].pk:
        return scope[1]
    return None


def owner_access(chat, user):
    return chat.type in COLLECTIVE and scoped_chat(user, chat.pk) is not None


def scoped_member(chat, user):
    if owner_access(chat, user):
        # A view of permissions, never a persisted membership or another user.
        return ChatParticipant(chat=chat, user=user, role=ChatParticipant.Role.OWNER)
    return None


def scope_active():
    return _scope.get() is not None


def community_url(url, chat_id):
    scope = _scope.get()
    if not scope or chat_id != scope[1].pk:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    return urlunsplit(parts._replace(query=urlencode([*query, (MODE_PARAM, scope[2])])))


def _audit(user, chat_id, chat_label, action, reason):
    PlatformAudit.objects.create(
        actor=user, actor_label=(user.display_name or user.username)[:180],
        action=action, target_kind="community", target_id=chat_id,
        target_label=chat_label[:180], reason=reason,
    )


@panel_permission("communities")
@require_POST
@transaction.atomic
def enter(request, chat_id):
    user = request.user
    check_locked_actor(request, user, "communities")
    if request.POST.get("account_id") != str(user.pk):
        return JsonResponse({"ok": False, "error": "Аккаунт изменился."}, status=409)
    reason = " ".join(request.POST.get("reason", "").split())
    if not reason or len(reason) > 300:
        return JsonResponse({"ok": False, "error": "Укажите причину (до 300 символов)."}, status=400)
    if not 0 < chat_id <= 9223372036854775807:
        raise Http404
    chat = get_object_or_404(Chat, pk=chat_id, type__in=COLLECTIVE)
    token = token_urlsafe(24)
    request.session[SESSION_KEY] = {
        "token": token, "actor": user.pk, "chat": chat.pk, "reason": reason,
        "until": int(time()) + TTL,
    }
    _audit(user, chat.pk, chat.title or chat.get_type_display(), "community_access", reason)
    response = redirect(reverse("messenger:chat", args=[chat.pk]) + "?" + urlencode({MODE_PARAM: token}))
    response["Referrer-Policy"] = "no-referrer"
    return response


@login_required
@require_POST
def leave(request, chat_id):
    grant = request.session.get(SESSION_KEY)
    if (grant and grant["actor"] == request.user.pk and grant["chat"] == chat_id
            and constant_time_compare(grant["token"], request.POST.get(MODE_PARAM, ""))):
        request.session.pop(SESSION_KEY, None)
    return redirect("administration:communities")


# Scope only endpoints concerned with the chosen group/channel. In particular,
# no account lookups, personal chats, background delivery or bulk export.
CHAT_ENDPOINTS = frozenset({
    "chat", "community_profile", "community_settings", "community_statistics",
    "community_invite_action", "invite_qr", "community_join_request_action",
    "community_moderation", "community_profile_update", "community_member_action",
    "community_member_candidates", "community_profile_action", "send_message",
    "send_special_message", "poll_messages", "message_history", "history_target",
    "chat_gallery", "search_messages", "mention_candidates", "markdown_preview",
    "read_messages", "channel_post_views", "save_draft", "typing", "chat_action",
    "edit_message", "message_reaction", "message_reactors", "channel_discussion",
    "discussion_action", "comment_media", "delete_message", "pin_message",
    "special_message_action", "message_readers", "scheduled_messages",
})
ATTACHMENT_ENDPOINTS = frozenset({
    "view_attachment", "thumbnail_attachment", "download_attachment", "mark_voice_played",
})
PASSIVE = frozenset({"read_messages", "save_draft", "typing", "mark_voice_played"})


def scoped_view(view, name):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        marker = request.headers.get("X-SG-Platform-Mode")
        if marker is None:
            marker = request.GET.get(MODE_PARAM)
        if marker is None:
            return view(request, *args, **kwargs)

        if name not in CHAT_ENDPOINTS | ATTACHMENT_ENDPOINTS:
            return JsonResponse({"ok": False, "error": "Действие недоступно в режиме администратора."}, status=403)
        grant = request.session.get(SESSION_KEY)
        if (not grant or grant["until"] <= time() or grant["actor"] != request.user.pk
                or not constant_time_compare(grant["token"], marker)):
            raise PermissionDenied("Режим администратора завершён.")
        check_locked_actor(request, request.user, "communities")
        chat_id = grant["chat"]
        if name in ATTACHMENT_ENDPOINTS:
            if not 0 < kwargs["attachment_id"] <= 9223372036854775807:
                raise Http404
            if not MessageAttachment.objects.filter(pk=kwargs["attachment_id"], message__chat_id=chat_id).exists():
                raise Http404
        elif kwargs.get("chat_id") != chat_id:
            raise Http404

        chat = get_object_or_404(Chat, pk=chat_id, type__in=COLLECTIVE)
        chat_label = chat.title or chat.get_type_display()
        context = _scope.set((request.user.pk, chat, marker))
        try:
            if request.method == "POST" and name in PASSIVE:
                # The inspector must not acquire read receipts, views, typing,
                # playback or drafts, even if they already have a membership.
                response = JsonResponse({"ok": True, "account_id": request.user.pk,
                                         "counts": {}, "own_last_read_id": 0, "listened": True})
            elif name == "scheduled_messages":
                response = JsonResponse({"ok": True, "items": []}) if request.method == "GET" else JsonResponse(
                    {"ok": False, "error": "В режиме администратора доступна только немедленная отправка."},
                    status=403,
                )
            elif request.method == "POST" and name != "channel_post_views":
                with transaction.atomic():
                    response = view(request, *args, **kwargs)
                    if 200 <= response.status_code < 300 or response.status_code == 302:
                        _audit(request.user, chat_id, chat_label, name, grant["reason"])
            else:
                response = view(request, *args, **kwargs)
                if name == "download_attachment" and response.status_code == 200:
                    _audit(request.user, chat_id, chat_label, name, grant["reason"])
            add_never_cache_headers(response)
            response["Referrer-Policy"] = "same-origin" if name == "chat" else "no-referrer"
            response["X-Robots-Tag"] = "noindex, nofollow"
            return response
        finally:
            _scope.reset(context)
    return wrapped
