"""Scoped folder invitations. Never export private conversations or community invite tokens."""
from collections import defaultdict

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.accounts.share_qr import _card
from .community_permissions import has_admin_right
from .folder_rules import MAX_CHATS, MAX_FOLDERS
from .membership_statistics import Source, join_public_membership, leave_collective
from .models import Chat, ChatFolder, ChatFolderShareLink, ChatFolderShareSubscription, ChatMemberModeration, ChatParticipant
from .ratelimit import rate_limit

MAX_LINKS = 100
MAX_ID = 9223372036854775807
COMMUNITY_TYPES = (Chat.Type.GROUP, Chat.Type.CHANNEL)
RULE_FIELDS = ("categories", "excluded_chat_ids", "exclude_muted", "exclude_read", "exclude_archived")


def active_users():
    return get_user_model().objects.filter(is_active=True, platform_suspended_at__isnull=True)


def source_is_explicit(folder):
    return not any(getattr(folder, field) for field in RULE_FIELDS)


def visible_communities(chat_ids, user_ids):
    bans = ChatMemberModeration.objects.filter(chat_id=OuterRef("pk"), user_id__in=user_ids, banned=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    return Chat.objects.filter(pk__in=chat_ids, type__in=COMMUNITY_TYPES, platform_public_restricted=False).exclude(Exists(bans))


def _eligible(owner_id, chats):
    memberships = {row.chat_id: row for row in ChatParticipant.objects.filter(
        user_id=owner_id, is_hidden=False, chat_id__in=[chat.pk for chat in chats])}
    return [chat for chat in chats if chat.pk in memberships and
            (chat.username or has_admin_right(memberships[chat.pk], "invite_users"))]


def eligible_share_chats(owner_id, chat_ids):
    return _eligible(owner_id, list(visible_communities(chat_ids, [owner_id]).order_by("title", "pk")))


def candidates(folder):
    ids = set(folder.included_chat_ids) | set(folder.pinned_chat_ids)
    return eligible_share_chats(folder.owner_id, ids.difference(folder.excluded_chat_ids))


def displayed_items(links_with_ids, viewer_id):
    """Resolve allowed titles only after validating the exact original grant."""
    all_ids = {pk for _, ids in links_with_ids for pk in ids}
    owner_ids = {link.folder.owner_id for link, _ in links_with_ids}
    if not all_ids:
        return []
    chats = list(visible_communities(all_ids, [viewer_id]).order_by("title", "pk"))
    allowed = defaultdict(set)
    all_memberships = ChatParticipant.objects.filter(
        chat_id__in=all_ids, user_id__in=owner_ids | {viewer_id}, is_hidden=False)
    owners = {(member.chat_id, member.user_id): member for member in all_memberships}
    owner_bans = set(ChatMemberModeration.objects.filter(chat_id__in=all_ids, user_id__in=owner_ids, banned=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())).values_list("chat_id", "user_id"))
    by_id = {chat.pk: chat for chat in chats}
    for link, ids in links_with_ids:
        owner_id = link.folder.owner_id
        for pk in ids:
            chat = by_id.get(pk)
            membership = owners.get((pk, owner_id))
            if chat is None or membership is None or (pk, owner_id) in owner_bans:
                continue
            if (not chat.username and
                    (pk not in link.private_chat_ids or not has_admin_right(membership, "invite_users"))):
                continue
            allowed[pk].add(link.pk)
    items = []
    for chat in chats:
        if allowed[chat.pk]:
            chat.joined = (chat.pk, viewer_id) in owners
            chat.allowed_link_ids = allowed[chat.pk]
            items.append(chat)
    return items


def selected_ids(request):
    raw = request.POST.getlist("chat_ids")
    if not raw or len(raw) > MAX_CHATS:
        raise ValueError(f"Выберите от 1 до {MAX_CHATS} сообществ.")
    try:
        ids = [int(value) for value in raw]
        if any(not 0 < pk <= MAX_ID for pk in ids) or len(set(ids)) != len(ids):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Некорректный список сообществ.") from None
    return ids


def dialog_request(request):
    return request.headers.get("X-Folder-Share-Dialog") == "1"


def check_dialog_account(request):
    if dialog_request(request) and request.headers.get("X-Folder-Share-Account") != str(request.user.pk):
        raise Http404


def safe_page(request, template, context, status=200):
    if dialog_request(request):
        template = "messenger/_" + template.removeprefix("messenger/").removesuffix(".html") + "_body.html"
        context = {**context, "share_dialog": True}
    response = render(request, template, context, status=status)
    if dialog_request(request):
        response["X-Folder-Share-Dialog"] = "fragment"
    # Keep form POSTs same-origin for CSRF without leaking share URLs cross-origin.
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Cache-Control"] = "private, no-store"
    return response


def share_path(link):
    return reverse("messenger:shared_folder", args=[link.token])


def manager_url(folder, link=None, extra=""):
    path = reverse("messenger:folder_share_manage", args=[folder.pk])
    return f"{path}?link={link.pk}{extra}" if link else path


def owner_link(folder, raw):
    if not raw:
        return None
    try:
        pk = int(raw)
        if not 0 < pk <= MAX_ID:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise Http404 from None
    return get_object_or_404(folder.share_links.all(), pk=pk)


def owner_page(request, folder, link=None, *, error="", status=200):
    explicit = source_is_explicit(folder)
    available = candidates(folder) if explicit or link else []
    links = list(folder.share_links.all())
    share_url = ""
    if link:
        origin = settings.SOVIETGRAM_PUBLIC_URL
        path = share_path(link)
        share_url = origin.rstrip("/") + path if origin else request.build_absolute_uri(path)
    chosen = {chat.pk for chat in available if link and chat.pk in link.chat_ids
              and (chat.username or chat.pk in link.private_chat_ids)}
    unavailable_count = len(link.chat_ids) - len(chosen) if link else 0
    if request.method == "POST" and request.POST.get("action") in ("create", "publish", "edit"):
        chosen = set(request.POST.getlist("chat_ids"))
    for chat in available:
        chat.selected = chat.pk in chosen or str(chat.pk) in chosen
    return safe_page(request, "messenger/folder_share_manage.html", {
        "folder": folder, "available": available, "links": links, "selected_link": link,
        "share_url": share_url, "explicit": explicit, "can_create": len(links) < MAX_LINKS and explicit,
        "error": error, "unavailable_count": unavailable_count,
    }, status)


@login_required
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
@rate_limit("folder_share_manage")
def manage_share(request, folder_id):
    check_dialog_account(request)
    folder = get_object_or_404(ChatFolder, pk=folder_id, owner=request.user)
    if not active_users().filter(pk=request.user.pk).exists():
        raise Http404
    if request.method == "GET":
        link = owner_link(folder, request.GET.get("link"))
        if request.GET.get("qr") == "1" and link:
            return _card(request, title=folder.name, path=share_path(link),
                         note="Код открывает выбранную ссылку-приглашение в папку.")
        return owner_page(request, folder, link)
    if request.POST.get("account_id") != str(request.user.pk):
        return owner_page(request, folder, error="Аккаунт изменился. Откройте настройки заново.", status=409)
    with transaction.atomic():
        get_object_or_404(active_users().select_for_update(no_key=True), pk=request.user.pk)
        folder = get_object_or_404(ChatFolder.objects.select_for_update(), pk=folder_id, owner=request.user)
        link = owner_link(folder, request.POST.get("link_id"))
        if request.POST.get("revision") != str(folder.revision):
            return owner_page(request, folder, link, error="Папка изменилась. Проверьте выбор.", status=409)
        action = request.POST.get("action")
        try:
            if action == "revoke" and link:
                if folder.share_token == link.token:
                    # Do not let a rollback to the old code resurrect a revoked legacy token.
                    folder.share_token = None
                    folder.shared_chat_ids = []
                    folder.shared_name = ""
                link.delete()
                link = None
            elif (action in ("create", "publish") and not link) or (action in ("edit", "rename") and link):
                name = request.POST.get("name", "").strip()
                if len(name) > 64:
                    raise ValueError("Название ссылки должно быть не длиннее 64 символов.")
                fields = {"name": name}
                if action != "rename":
                    if not source_is_explicit(folder):
                        raise ValueError("Перед публикацией уберите фильтры и исключения из папки.")
                    if not link and folder.share_links.count() >= MAX_LINKS:
                        raise ValueError(f"В папке может быть не больше {MAX_LINKS} ссылок.")
                    ids = selected_ids(request)
                    list(Chat.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
                    chat_ids = (set(folder.included_chat_ids) | set(folder.pinned_chat_ids)).difference(folder.excluded_chat_ids)
                    available = {chat.pk: chat for chat in eligible_share_chats(folder.owner_id, chat_ids.intersection(ids))}
                    if not set(ids).issubset(available):
                        raise ValueError("Одно из выбранных сообществ больше недоступно.")
                    fields.update(chat_ids=ids, private_chat_ids=[pk for pk in ids if not available[pk].username])
                if link:
                    if action == "edit" and folder.share_token == link.token:
                        folder.share_token, folder.shared_name, folder.shared_chat_ids = None, "", []
                    for key, value in fields.items():
                        setattr(link, key, value)
                    link.save(update_fields=list(fields))
                else:
                    link = folder.share_links.create(**fields)
            else:
                raise ValueError("Неизвестное действие.")
        except ValueError as exc:
            return owner_page(request, folder, link, error=str(exc), status=400)
        folder.revision += 1
        folder.save(update_fields=["share_token", "shared_chat_ids", "shared_name", "revision"])
    return redirect(manager_url(folder, link))


def shared_links():
    return ChatFolderShareLink.objects.select_related("folder").filter(
        folder__owner__is_active=True, folder__owner__platform_suspended_at__isnull=True)


def imported_folder(source_id, user):
    return ChatFolder.objects.filter(owner=user, imported_source_id=source_id).first()


def resolve_import(links_with_ids, user_id, installed):
    items = displayed_items(links_with_ids, user_id)
    included = set(installed.included_chat_ids) | set(installed.pinned_chat_ids) if installed else set()
    excluded = set(installed.excluded_chat_ids) if installed else set()
    for chat in items:
        chat.in_folder = chat.joined and chat.pk in included and chat.pk not in excluded
    return items


def import_page(request, source, links_with_ids, installed, *, link=None, updates=False, error="", status=200):
    own = not updates and source.owner_id == request.user.pk
    items = resolve_import(links_with_ids, request.user.pk, installed)
    if updates:
        items = [chat for chat in items if not chat.in_folder]
    return safe_page(request, "messenger/shared_folder.html", {
        "source": source, "link": link, "items": items, "has_updates": any(not chat.in_folder for chat in items),
        "own": own, "installed": installed, "updates": updates, "error": error,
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


def lock_accounts(*ids):
    user_ids = sorted(set(ids))
    if list(active_users().select_for_update(no_key=True).filter(pk__in=user_ids).order_by("pk")
            .values_list("pk", flat=True)) != user_ids:
        raise Http404


def folder_location(folder):
    return reverse("messenger:home") + "?folder=" + str(folder.pk)


def apply_selection(user, installed, items, ids):
    chat_by_id = {chat.pk: chat for chat in items}
    if not set(ids).issubset(chat_by_id):
        raise ValueError("Одно из сообществ больше недоступно. Проверьте выбор.")
    included = list(dict.fromkeys([*installed.included_chat_ids, *ids]))
    if len(included) > MAX_CHATS:
        raise ValueError(f"В папке не может быть больше {MAX_CHATS} явных включений.")
    joined = set()
    for pk in ids:
        _, created = join_public_membership(chat_by_id[pk], user, Source.FOLDER)
        if created:
            joined.add(pk)
    if ids:
        installed.included_chat_ids = included
        installed.excluded_chat_ids = [pk for pk in installed.excluded_chat_ids if pk not in ids]
        installed.revision += 1
        installed.save(update_fields=["included_chat_ids", "excluded_chat_ids", "revision"])
    return joined


def store_subscription(subscription, seen, joined):
    subscription.seen_chat_ids = sorted(set(seen))
    subscription.joined_chat_ids = sorted(set(subscription.joined_chat_ids) | set(joined))[:MAX_CHATS]
    subscription.save()


@login_required
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
@rate_limit("shared_folder")
def shared_folder(request, token):
    check_dialog_account(request)
    link = get_object_or_404(shared_links(), token=token)
    source = link.folder
    if not active_users().filter(pk=request.user.pk).exists():
        raise Http404
    installed = imported_folder(source.pk, request.user)

    def page(*, error="", status=200):
        return import_page(request, source, [(link, link.chat_ids)], installed, link=link, error=error, status=status)

    if request.method == "GET":
        return page()
    if request.POST.get("account_id") != str(request.user.pk):
        return page(error="Аккаунт изменился. Откройте ссылку заново.", status=409)
    action = request.POST.get("action")
    if action not in {"import", "update", "follow"}:
        return page(error="Неизвестное действие.", status=400)
    if source.owner_id == request.user.pk:
        return redirect(folder_location(source))
    try:
        ids = [] if action == "follow" else selected_ids(request)
    except ValueError as exc:
        return page(error=str(exc), status=400)
    with transaction.atomic():
        lock_accounts(source.owner_id, request.user.pk)
        source = get_object_or_404(ChatFolder.objects.select_for_update(), pk=source.pk)
        link = get_object_or_404(source.share_links.all(), token=token)
        rows = list(ChatFolder.objects.select_for_update().filter(owner=request.user))
        installed = next((row for row in rows if row.imported_source_id == source.pk), None)
        if not installed and action != "import":
            return page(error="Сначала добавьте папку.", status=409)
        if not installed and len(rows) >= MAX_FOLDERS:
            return page(error=f"Достигнут лимит в {MAX_FOLDERS} папок.", status=400)
        if not set(ids).issubset(link.chat_ids):
            return page(error="Список сообществ изменился.", status=409)
        list(Chat.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        # Recheck visibility and rights under chat locks; serialize with moderation and access changes.
        items = displayed_items([(link, link.chat_ids)], request.user.pk)
        if not set(ids).issubset({chat.pk for chat in items}):
            return page(error="Одно из сообществ больше недоступно. Проверьте выбор.", status=409)
        if not installed:
            installed = ChatFolder.objects.create(
                owner=request.user, name=copy_name(rows, source.name), position=len(rows),
                icon=source.icon, color=source.color, imported_source_id=source.pk,
            )
        try:
            joined = apply_selection(request.user, installed, items, ids)
        except ValueError as exc:
            return page(error=str(exc), status=400)
        sub, _ = ChatFolderShareSubscription.objects.get_or_create(folder=installed, link=link)
        store_subscription(sub, link.chat_ids, joined)
    return redirect(folder_location(installed))


def followed_subscriptions(folders):
    return ChatFolderShareSubscription.objects.filter(
        folder_id__in=[folder.pk for folder in folders], link__folder__owner__is_active=True,
        link__folder__owner__platform_suspended_at__isnull=True,
    ).select_related("link__folder").order_by("pk")


def pending_by_link(subscriptions):
    return [(sub.link, set(sub.link.chat_ids) - set(sub.seen_chat_ids)) for sub in subscriptions]


def folders_with_pending_updates(user_id, folders):
    folders = [folder for folder in folders if folder.imported_source_id is not None]
    if not folders:
        return set()
    by_folder = defaultdict(list)
    for sub in followed_subscriptions(folders):
        by_folder[sub.folder_id].append(sub)
    missing = {}
    link_owner_folders = {}
    for folder_id, subs in by_folder.items():
        for link, ids in pending_by_link(subs):
            if ids:
                missing.setdefault(link.pk, (link, ids))[1].update(ids)
                link_owner_folders[link.pk] = folder_id
    by_id = {folder.pk: folder for folder in folders}
    result = set()
    for chat in displayed_items(list(missing.values()), user_id):
        for link_id in chat.allowed_link_ids:
            folder = by_id[link_owner_folders[link_id]]
            if (not chat.joined or chat.pk in folder.excluded_chat_ids or
                    (chat.pk not in folder.included_chat_ids and chat.pk not in folder.pinned_chat_ids)):
                result.add(folder.pk)
    return result


@login_required
@never_cache
@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
@rate_limit("shared_folder")
def folder_updates(request, folder_id):
    check_dialog_account(request)
    installed = get_object_or_404(ChatFolder, pk=folder_id, owner=request.user, imported_source_id__isnull=False)
    if not active_users().filter(pk=request.user.pk).exists():
        raise Http404
    subscriptions = list(followed_subscriptions([installed]))

    def page(*, error="", status=200):
        return import_page(request, installed, pending_by_link(subscriptions), installed,
                           updates=True, error=error, status=status)

    if request.method == "GET":
        return page()
    if request.POST.get("account_id") != str(request.user.pk):
        return page(error="Аккаунт изменился. Откройте папку заново.", status=409)
    action = request.POST.get("action")
    if action not in {"update", "hide"}:
        return page(error="Неизвестное действие.", status=400)
    try:
        ids = [] if action == "hide" else selected_ids(request)
        revision = int(request.POST.get("revision", "0"))
    except ValueError as exc:
        return page(error=str(exc), status=400)
    with transaction.atomic():
        owner_ids = {sub.link.folder.owner_id for sub in subscriptions}
        lock_accounts(request.user.pk, *owner_ids)
        installed = get_object_or_404(ChatFolder.objects.select_for_update(), pk=folder_id, owner=request.user,
                                      imported_source_id__isnull=False)
        subscriptions = list(followed_subscriptions([installed]))
        if revision != installed.revision or any(sub.link.folder.owner_id not in owner_ids for sub in subscriptions):
            return page(error="Список обновлений изменился. Проверьте выбор.", status=409)
        # Re-check all offered chats before acknowledging hidden/addition choices.
        pending = pending_by_link(subscriptions)
        list(Chat.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        items = resolve_import(pending, request.user.pk, installed)
        try:
            joined = apply_selection(request.user, installed, items, ids)
        except ValueError as exc:
            return page(error=str(exc), status=409)
        # Store only chats seen on this form; don't clear newly added chats after a stale preview.
        try:
            offered = {int(pk) for pk in request.POST.getlist("offered_ids")}
        except (ValueError, OverflowError):
            offered = set(ids)
        ack = offered.intersection(chat.pk for chat in items) | set(ids)
        for sub in subscriptions:
            available_ids = set(sub.link.chat_ids)
            store_subscription(sub, (set(sub.seen_chat_ids) | ack).intersection(available_ids), joined.intersection(available_ids))
    if dialog_request(request):
        response = JsonResponse({"folder_url": folder_location(installed)})
        response["X-Folder-Share-Dialog"] = "complete"
        return response
    return redirect(folder_location(installed))


def folder_leave_options(folder):
    if folder.imported_source_id is None:
        return {}
    joined = {pk for sub in folder.followed_links.all() for pk in sub.joined_chat_ids}
    candidates = set(folder.included_chat_ids) | set(folder.pinned_chat_ids)
    members = ChatParticipant.objects.filter(
        chat_id__in=candidates.difference(folder.excluded_chat_ids), user_id=folder.owner_id,
        is_hidden=False, chat__type__in=COMMUNITY_TYPES,
    ).exclude(role=ChatParticipant.Role.OWNER)
    return {pk: pk in joined for pk in members.values_list("chat_id", flat=True)}


def leave_folder_chats(folder, user_id, ids):
    # Caller holds the user/folder locks; reject the whole request before any leaves.
    if not ids:
        return
    if folder.owner_id != user_id or folder.imported_source_id is None:
        raise ValueError("Папка недоступна.")
    list(Chat.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if not set(ids).issubset(folder_leave_options(folder)):
        raise ValueError("Некоторые чаты больше нельзя покинуть из этой папки.")
    for pk in sorted(ids):
        leave_collective(pk, user_id)
