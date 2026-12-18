"""Resolve a public address without granting membership or changing a chat."""
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from apps.accounts.privacy import is_blocked_between, privacy_allows

from .chat_links import direct_key
from .community_permissions import is_banned
from .models import Chat, ChatParticipant
from .platform_community import MODE_PARAM, scoped_view
from .services import get_or_create_direct_chat
from .views import chat_detail

display_chat = scoped_view(chat_detail, "chat")


def _lookup_address(queryset, address):
    exact = queryset.filter(username=address).first()
    if exact is not None:
        return exact
    matches = list(queryset.filter(username__iexact=address)[:2])
    if len(matches) != 1:
        raise Http404
    return matches[0]


def _positive_id(value):
    if len(value) <= 19 and value.isascii() and value.isdecimal() and 0 < int(value) <= 9223372036854775807:
        return int(value)
    return None


def _platform_mode(request):
    return MODE_PARAM in request.GET or "X-SG-Platform-Mode" in request.headers


@login_required
@never_cache
@require_GET
def direct_address(request, address):
    if not 0 < len(address) <= 150 or _platform_mode(request):
        raise Http404
    try:
        target = _lookup_address(
            get_user_model().objects.filter(is_active=True, platform_suspended_at__isnull=True), address,
        )
    except Http404:
        legacy_id = _positive_id(address)
        if legacy_id and not request.path_info.endswith("/"):
            url = reverse("messenger:chat", args=[legacy_id])
            if request.GET:
                url += "?" + request.GET.urlencode()
            return redirect(url)
        raise
    viewer = request.user
    if target.pk == viewer.pk:
        # A recipient may open a message link that the other participant copied.
        # Its @ID is then the recipient's own; resolve only within that account's
        # visible private chats, and let chat_detail enforce message visibility.
        focus = _positive_id(request.GET.get("message", ""))
        if focus:
            shared_chat = ChatParticipant.objects.filter(
                user=viewer, is_hidden=False, chat__type=Chat.Type.PRIVATE, chat__messages__pk=focus,
            ).values_list("chat_id", flat=True).first()
            if shared_chat is not None:
                return display_chat(request, chat_id=shared_chat)
        saved = get_or_create_direct_chat(viewer, viewer)
        return display_chat(request, chat_id=saved.pk)
    existing = ChatParticipant.objects.filter(
        user=viewer, is_hidden=False, chat__type=Chat.Type.PRIVATE,
        chat__direct_key=direct_key(viewer.pk, target.pk), chat__participants=target,
    ).values_list("chat_id", flat=True).first()
    if existing is not None:
        return display_chat(request, chat_id=existing)

    allowed = not is_blocked_between(viewer, target) and privacy_allows(target, viewer, "messages")
    return render(request, "messenger/chat_address.html", {
        "address": target.username, "name": target.display_name, "type_label": "Личная переписка",
        "action_url": reverse("messenger:start_chat", args=[target.username]) if allowed else "",
        "action_text": "Начать переписку", "unavailable_text": "Написать этому пользователю сейчас нельзя.",
    })


@login_required
@never_cache
@require_GET
def community_address(request, address, chat_type):
    if not 0 < len(address) <= 64:
        raise Http404
    chats = Chat.objects.filter(type=chat_type)
    if "~" in address:
        raise Http404
    try:
        chat = _lookup_address(chats.filter(platform_public_restricted=False), address)
    except Http404:
        chat = chats.filter(Q(username__isnull=True) | Q(username=""), private_address=address.casefold()).first()
        if chat is None:
            raise Http404
        if _platform_mode(request):
            return display_chat(request, chat_id=chat.pk)
        if is_banned(chat, request.user.pk) or not ChatParticipant.objects.filter(
            chat=chat, user=request.user, is_hidden=False,
        ).exists():
            raise Http404
        return display_chat(request, chat_id=chat.pk)
    if _platform_mode(request):
        return display_chat(request, chat_id=chat.pk)
    if is_banned(chat, request.user.pk):
        raise Http404
    if ChatParticipant.objects.filter(chat=chat, user=request.user, is_hidden=False).exists():
        return display_chat(request, chat_id=chat.pk)
    focus_id = _positive_id(request.GET.get("message", ""))
    return render(request, "messenger/chat_address.html", {
        "address": chat.username, "name": chat.title or chat.get_type_display(), "type_label": chat.get_type_display(),
        "description": chat.description, "action_url": reverse("messenger:join_public_chat", args=[chat.username]),
        "action_text": "Подписаться" if chat.type == Chat.Type.CHANNEL else "Вступить в группу",
        "focus_id": focus_id,
    })
