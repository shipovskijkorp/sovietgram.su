"""Explicit public-community snapshots. Never share private chats or invite tokens."""
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from . import views
from .folder_rules import MAX_CHATS, MAX_FOLDERS, decorate_folder_categories, matching_chats
from .membership_statistics import Source, join_public_membership
from .models import Chat, ChatFolder, ChatMemberModeration, ChatParticipant
from .ratelimit import rate_limit

MAX_SHARED_CHATS = 30
MAX_ID = 9223372036854775807


def active_users():
    return get_user_model().objects.filter(is_active=True, platform_suspended_at__isnull=True)


def public_communities(owner_id, viewer_id=None):
    membership = ChatParticipant.objects.filter(chat_id=OuterRef("pk"), user_id=owner_id, is_hidden=False)
    user_ids = {owner_id} if viewer_id is None else {owner_id, viewer_id}
    bans = ChatMemberModeration.objects.filter(chat_id=OuterRef("pk"), user_id__in=user_ids, banned=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    return Chat.objects.filter(type__in=(Chat.Type.GROUP, Chat.Type.CHANNEL),
                               platform_public_restricted=False).exclude(username__isnull=True).exclude(username="").filter(
        Exists(membership)).exclude(Exists(bans))


def candidates(folder, owner):
    chats = views._prepare_sidebar_chats(owner, False) + views._prepare_sidebar_chats(owner, True)
    decorate_folder_categories(chats, owner)
    matched = matching_chats(folder, chats)
    return list(public_communities(owner.pk).filter(pk__in=[chat.pk for chat in matched]).order_by("title", "pk"))


def shared_items(folder, viewer):
    joined = ChatParticipant.objects.filter(chat_id=OuterRef("pk"), user=viewer, is_hidden=False)
    return list(public_communities(folder.owner_id, viewer.pk).filter(pk__in=folder.shared_chat_ids)
                .annotate(joined=Exists(joined)).order_by("title", "pk"))


def selected_ids(request):
    raw = request.POST.getlist("chat_ids")
    if not raw or len(raw) > MAX_SHARED_CHATS:
        raise ValueError("Выберите от 1 до 30 сообществ.")
    try:
        ids = [int(value) for value in raw]
        if any(not 0 < pk <= MAX_ID for pk in ids) or len(set(ids)) != len(ids):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Некорректный список сообществ.") from None
    return ids


def safe_page(request, template, context, status=200):
    response = render(request, template, context, status=status)
    # Keep form POSTs same-origin for CSRF without leaking share URLs cross-origin.
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Cache-Control"] = "private, no-store"
    return response


def owner_page(request, folder, *, error="", status=200):
    available = candidates(folder, request.user)
    path = reverse("messenger:shared_folder", args=[folder.share_token]) if folder.share_token else ""
    origin = settings.SOVIETGRAM_PUBLIC_URL
    link = (origin.rstrip("/") + path if origin else request.build_absolute_uri(path)) if path else ""
    return safe_page(request, "messenger/folder_share_manage.html", {
        "folder": folder, "available": available, "share_url": link, "error": error, "limit": MAX_SHARED_CHATS,
        "shared_count": len(shared_items(folder, request.user)) if path else 0,
    }, status)


@login_required
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
@rate_limit("folder_share_manage")
def manage_share(request, folder_id):
    folder = get_object_or_404(ChatFolder, pk=folder_id, owner=request.user)
    if not active_users().filter(pk=request.user.pk).exists():
        raise Http404
    if request.method == "GET":
        return owner_page(request, folder)
    if request.POST.get("account_id") != str(request.user.pk):
        return owner_page(request, folder, error="Аккаунт изменился. Откройте настройки заново.", status=409)
    with transaction.atomic():
        get_object_or_404(active_users().select_for_update(), pk=request.user.pk)
        folder = get_object_or_404(ChatFolder.objects.select_for_update(), pk=folder_id, owner=request.user)
        if request.POST.get("revision") != str(folder.revision):
            return owner_page(request, folder, error="Папка изменилась. Проверьте выбор.", status=409)
        action = request.POST.get("action")
        if action == "publish":
            try:
                ids = selected_ids(request)
                if not set(ids).issubset({chat.pk for chat in candidates(folder, request.user)}):
                    raise ValueError("Одно из выбранных сообществ больше недоступно.")
            except ValueError as exc:
                return owner_page(request, folder, error=str(exc), status=400)
            folder.share_token = uuid4()
            folder.shared_chat_ids = ids
            folder.shared_name = folder.name
        elif action == "revoke":
            folder.share_token = None
            folder.shared_chat_ids = []
            folder.shared_name = ""
        else:
            return owner_page(request, folder, error="Неизвестное действие.", status=400)
        folder.revision += 1
        folder.save(update_fields=["share_token", "shared_chat_ids", "shared_name", "revision"])
    return redirect("messenger:folder_share_manage", folder_id=folder.pk)


def source_folders():
    return ChatFolder.objects.filter(owner__is_active=True, owner__platform_suspended_at__isnull=True)


def imported_folder(source, user):
    return ChatFolder.objects.filter(owner=user, imported_source_id=source.pk).first()


def import_page(request, source, *, error="", status=200):
    own = source.owner_id == request.user.pk
    installed = imported_folder(source, request.user)
    items = shared_items(source, request.user)
    for chat in items:
        chat.in_folder = bool(installed and chat.joined and chat.pk in installed.included_chat_ids and chat.pk not in installed.excluded_chat_ids)
    return safe_page(request, "messenger/shared_folder.html", {
        "source": source, "items": items, "has_updates": any(not chat.in_folder for chat in items),
        "own": own, "installed": installed, "error": error,
    }, status)


def copy_name(rows, original):
    names = {row.name.casefold() for row in rows}
    if original.casefold() not in names:
        return original
    for index in range(2, MAX_FOLDERS + 2):
        suffix = f" ({index})"
        name = original[:32-len(suffix)] + suffix
        if name.casefold() not in names:
            return name
    raise ValueError("Нет свободного названия папки.")


@login_required
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
@rate_limit("shared_folder")
def shared_folder(request, token):
    source = get_object_or_404(source_folders(), share_token=token)
    if not active_users().filter(pk=request.user.pk).exists():
        raise Http404
    if request.method == "GET":
        return import_page(request, source)
    if request.POST.get("account_id") != str(request.user.pk):
        return import_page(request, source, error="Аккаунт изменился. Откройте ссылку заново.", status=409)
    action = request.POST.get("action")
    if action not in {"import", "update"}:
        return import_page(request, source, error="Неизвестное действие.", status=400)
    if source.owner_id == request.user.pk:
        return redirect(reverse("messenger:home") + "?folder=" + str(source.pk))
    try:
        ids = selected_ids(request)
    except ValueError as exc:
        return import_page(request, source, error=str(exc), status=400)
    with transaction.atomic():
        # Serialize folder writes for both accounts, in deterministic order.
        user_ids = sorted({source.owner_id, request.user.pk})
        if list(active_users().select_for_update(no_key=True).filter(pk__in=user_ids).order_by("pk")
                .values_list("pk", flat=True)) != user_ids:
            raise Http404
        source = get_object_or_404(ChatFolder.objects.select_for_update(), pk=source.pk, share_token=token)
        rows = list(ChatFolder.objects.select_for_update().filter(owner=request.user))
        installed = next((row for row in rows if row.imported_source_id == source.pk), None)
        if installed and action == "import":
            return redirect(reverse("messenger:home") + "?folder=" + str(installed.pk))
        if not installed and action == "update":
            return import_page(request, source, error="Сначала импортируйте папку.", status=409)
        if not installed and len(rows) >= MAX_FOLDERS:
            return import_page(request, source, error="Достигнут лимит в 20 папок.", status=400)
        if not set(ids).issubset(set(source.shared_chat_ids)):
            return import_page(request, source, error="Список сообществ изменился.", status=409)
        # Lock selected chats before rechecking public visibility and bans.
        locked = list(Chat.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        allowed = {chat.pk for chat in shared_items(source, request.user)}
        if not set(ids).issubset(allowed) or len(locked) != len(ids):
            return import_page(request, source, error="Одно из сообществ больше недоступно. Проверьте выбор.", status=409)
        included = list(dict.fromkeys([*(installed.included_chat_ids if installed else []), *ids]))
        if len(included) > MAX_CHATS:
            return import_page(request, source, error="В папке не может быть больше 200 явных включений.", status=400)
        for chat in locked:
            join_public_membership(chat, request.user, Source.FOLDER)
        if installed:
            installed.included_chat_ids = included
            installed.excluded_chat_ids = [pk for pk in installed.excluded_chat_ids if pk not in ids]
            installed.revision += 1
            installed.save(update_fields=["included_chat_ids", "excluded_chat_ids", "revision"])
            folder = installed
        else:
            folder = ChatFolder.objects.create(
                owner=request.user, name=copy_name(rows, source.shared_name), position=len(rows),
                included_chat_ids=included, imported_source_id=source.pk,
            )
    return redirect(reverse("messenger:home") + "?folder=" + str(folder.pk))
