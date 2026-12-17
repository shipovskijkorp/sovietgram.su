"""Authenticated account-scoped folder CRUD and explicit membership management."""
import json
from unicodedata import category

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from . import views
from .folder_rules import (
    CATEGORIES, FOLDER_COLORS, FOLDER_ICONS, MAX_CHATS, MAX_FOLDERS,
    decorate_folder_categories, folder_unread_counts, matching_chats,
)
from .models import ChatFolder, ChatParticipant
from .ratelimit import rate_limit


LIST_RULES = ("categories", "excluded_chat_ids")
FLAG_RULES = ("exclude_muted", "exclude_read", "exclude_archived")
MAX_NAME_LENGTH = ChatFolder._meta.get_field("name").max_length
SUGGESTIONS = (
    {
        "key": "unread", "name": "Непрочитанные", "icon": "🆕",
        "description": "Непрочитанные чаты вне архива с включёнными уведомлениями.",
        "categories": list(CATEGORIES), "exclude_read": True, "exclude_muted": True, "exclude_archived": True,
    },
    {
        "key": "personal", "name": "Личные", "icon": "👤",
        "description": "Личные переписки без групп и каналов.",
        "categories": ["contacts", "noncontacts"],
    },
)


def suggested_folders(rows):
    if len(rows) >= MAX_FOLDERS:
        return []
    names = {row.name.casefold() for row in rows}
    suggestions = ({**{
        "color": None, "included": [], "excluded": [], "exclude_read": False,
        "exclude_muted": False, "exclude_archived": False,
    }, **item} for item in SUGGESTIONS)
    return [
        item for item in suggestions if item["name"].casefold() not in names and not any(
            set(row.categories) == set(item["categories"])
            and not (row.included_chat_ids or row.excluded_chat_ids or row.pinned_chat_ids)
            and all(getattr(row, flag) == item[flag] for flag in FLAG_RULES)
            for row in rows
        )
    ]


def has_share_links(folder):
    return folder.share_links.exists()


def uses_explicit_list(folder):
    return bool(folder.imported_source_id or has_share_links(folder))


def adds_automatic_rules(folder, config):
    return any(set(config[key]) - set(getattr(folder, key)) for key in LIST_RULES) or any(
        config[key] and not getattr(folder, key) for key in FLAG_RULES
    )


def change_positions(rows):
    changed = []
    for position, row in enumerate(rows):
        if row.position != position:
            row.position = position
            row.revision += 1
            changed.append(row)
    if changed:
        ChatFolder.objects.bulk_update(changed, ["position", "revision"])


def validate_order(value):
    if not isinstance(value, list) or len(value) > MAX_FOLDERS or any(
        type(pk) is not int or not 0 < pk <= 9223372036854775807 for pk in value
    ) or len(value) != len(set(value)):
        raise ValueError("Некорректный порядок папок.")
    return value


def error(message, status=400):
    return JsonResponse({"ok": False, "error": message}, status=status)


def serialize(folder, allowed):
    return {
        "id": folder.pk, "name": folder.name, "revision": folder.revision, "position": folder.position,
        "icon": folder.icon, "color": folder.color,
        "imported": bool(folder.imported_source_id), "has_share_links": has_share_links(folder),
        "categories": folder.categories,
        "included": [pk for pk in dict.fromkeys(folder.included_chat_ids + folder.pinned_chat_ids)
                     if pk in allowed and pk not in folder.excluded_chat_ids],
        "excluded": [pk for pk in folder.excluded_chat_ids if pk in allowed],
        "pinned": [pk for pk in folder.pinned_chat_ids if pk in allowed and pk not in folder.excluded_chat_ids],
        "exclude_muted": folder.exclude_muted, "exclude_read": folder.exclude_read,
        "exclude_archived": folder.exclude_archived,
    }


def parse_ids(value, allowed):
    if not isinstance(value, list) or len(value) > MAX_CHATS:
        raise ValueError("В списке может быть не более 200 чатов.")
    if any(type(pk) is not int or pk not in allowed for pk in value):
        raise ValueError("Один из выбранных чатов недоступен.")
    return list(dict.fromkeys(value))


def parse_config(payload, allowed, folder=None):
    name = payload.get("name")
    if (
        not isinstance(name, str) or not 1 <= len(name.strip()) <= MAX_NAME_LENGTH
        or any(category(c) in {"Cc", "Cs"} for c in name)
    ):
        raise ValueError(f"Название папки должно содержать от 1 до {MAX_NAME_LENGTH} символов.")
    categories = payload.get("categories")
    if not isinstance(categories, list) or any(not isinstance(c, str) or c not in CATEGORIES for c in categories):
        raise ValueError("Некорректные категории.")
    included = parse_ids(payload.get("included"), allowed)
    excluded = parse_ids(payload.get("excluded"), allowed)
    if set(included) & set(excluded):
        raise ValueError("Чат нельзя одновременно включить и исключить.")
    icon = payload.get("icon", folder.icon if folder else "")
    if not isinstance(icon, str) or icon not in FOLDER_ICONS:
        raise ValueError("Выберите доступный значок папки.")
    color = payload.get("color", folder.color if folder else None)
    if color is not None and (type(color) is not int or color not in FOLDER_COLORS):
        raise ValueError("Выберите доступный цвет папки.")
    flags = {}
    for key in FLAG_RULES:
        value = payload.get(key)
        if type(value) is not bool:
            raise ValueError("Некорректные фильтры.")
        flags[key] = value
    return {"name": name.strip(), "icon": icon, "color": color, "categories": list(dict.fromkeys(categories)),
            "included_chat_ids": included, "excluded_chat_ids": excluded, **flags}


@login_required
@require_http_methods(["GET", "POST"])
@rate_limit("chat_folders")
def chat_folders(request):
    if request.method == "GET":
        if request.GET.get("account_id", str(request.user.pk)) != str(request.user.pk):
            return error("Аккаунт изменился. Обновите страницу.", 409)
        from .folder_sharing import eligible_share_chats, folder_leave_options, folders_with_pending_updates

        chats = views._prepare_sidebar_chats(request.user, False) + views._prepare_sidebar_chats(request.user, True)
        decorate_folder_categories(chats, request.user, include_mentions=True)
        by_id = {chat.pk: chat for chat in chats}
        eligible = {chat.pk for chat in eligible_share_chats(request.user.pk, by_id.keys())}
        rows = list(ChatFolder.objects.filter(owner=request.user).prefetch_related("share_links", "followed_links"))
        pending_updates = folders_with_pending_updates(request.user.pk, rows)
        folders = []
        for folder in rows:
            item = serialize(folder, by_id)
            loud, muted = folder_unread_counts(matching_chats(folder, chats))
            updates_url = (reverse("messenger:folder_share_updates", args=[folder.pk])
                           if item["imported"] else "")
            item.update(
                unread=loud + muted, unread_count=loud, unread_muted_count=muted,
                has_share_updates=folder.pk in pending_updates, updates_url=updates_url,
                leave_chats=[{"id": pk, "name": by_id[pk].display_name_ui, "suggested": suggested}
                             for pk, suggested in folder_leave_options(folder).items() if pk in by_id]
                if item["imported"] else [],
            )
            folders.append(item)
        response = JsonResponse({
            "ok": True, "account_id": request.user.pk, "folders": folders,
            "icons": FOLDER_ICONS, "colors": FOLDER_COLORS, "categories": CATEGORIES,
            "max_folders": MAX_FOLDERS, "max_name_length": MAX_NAME_LENGTH,
            "suggested": suggested_folders(rows), "show_tags": request.user.show_folder_tags,
            "chats": [{"id": chat.pk, "name": chat.display_name_ui, "can_share_folder": chat.pk in eligible,
                       "category": chat.folder_category_ui, "archived": chat.is_archived_ui,
                       "muted": chat.is_muted_ui, "unread": chat.has_unread_ui,
                       "mentioned": chat.has_unread_mention_ui}
                      for chat in chats],
        })
        response["Cache-Control"] = "private, no-store"
        return response

    if request.POST.get("account_id") != str(request.user.pk):
        return error("Аккаунт изменился. Обновите страницу.", 409)
    action = request.POST.get("action", "")
    try:
        payload = json.loads(request.POST.get("payload", "{}"))
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, TypeError):
        return error("Некорректные данные папки.")
    if action == "show_tags":
        enabled = payload.get("enabled")
        if type(enabled) is not bool:
            return error("Некорректное значение настройки меток.")
        get_user_model().objects.filter(pk=request.user.pk).update(show_folder_tags=enabled)
        return JsonResponse({"ok": True, "show_tags": enabled})
    with transaction.atomic():
        get_user_model().objects.select_for_update().only("id").get(pk=request.user.pk)
        rows = list(ChatFolder.objects.select_for_update().filter(owner=request.user))
        allowed = set(ChatParticipant.objects.filter(
            user=request.user, is_hidden=False,
        ).values_list("chat_id", flat=True))
        if action == "reorder":
            try:
                order = validate_order(payload.get("order"))
                previous = validate_order(payload.get("previous_order"))
            except ValueError as exc:
                return error(str(exc))
            by_id = {row.pk: row for row in rows}
            if previous != list(by_id):
                return error("Порядок папок уже изменился. Обновите список.", 409)
            if set(order) != set(by_id):
                return error("Некорректный порядок папок.")
            rows = [by_id[pk] for pk in order]
            change_positions(rows)
            return JsonResponse({"ok": True, "folders": [serialize(row, allowed) for row in rows]})

        folder = None
        if action != "create":
            pk = payload.get("id")
            folder = next((row for row in rows if type(pk) is int and row.pk == pk), None)
            if folder is None:
                return error("Папка недоступна.", 404)
            if type(payload.get("revision")) is not int or payload["revision"] != folder.revision:
                return error("Папка уже изменена. Обновите список.", 409)
        try:
            if action == "create":
                if len(rows) >= MAX_FOLDERS:
                    return error("Можно создать до 20 папок.")
                config = parse_config(payload, allowed)
                if any(row.name.casefold() == config["name"].casefold() for row in rows):
                    return error("Папка с таким названием уже существует.")
                folder = ChatFolder.objects.create(
                    owner=request.user, position=rows[-1].position + 1 if rows else 0, **config,
                )
            elif action == "edit":
                config = parse_config(payload, allowed, folder)
                if adds_automatic_rules(folder, config) and uses_explicit_list(folder):
                    return error("Для общей папки можно выбрать только конкретные чаты.")
                if any(row.pk != folder.pk and row.name.casefold() == config["name"].casefold() for row in rows):
                    return error("Папка с таким названием уже существует.")
                for key, value in config.items():
                    setattr(folder, key, value)
                folder.pinned_chat_ids = [pk for pk in folder.pinned_chat_ids if pk in folder.included_chat_ids]
                folder.revision += 1
                folder.save(update_fields=[*config, "pinned_chat_ids", "revision"])
            elif action == "delete":
                leave_ids = parse_ids(payload.get("leave_chat_ids", []), allowed)
                if leave_ids:
                    from .folder_sharing import leave_folder_chats
                    # A stale/invalid selection must not leave some communities
                    # before failing to remove the folder.
                    with transaction.atomic():
                        leave_folder_chats(folder, request.user.pk, leave_ids)
                rows.remove(folder)
                folder.delete()
                change_positions(rows)
                return JsonResponse({"ok": True, "deleted": payload["id"]})
            elif action in ("move_up", "move_down"):
                index = rows.index(folder)
                other = index + (-1 if action == "move_up" else 1)
                if 0 <= other < len(rows):
                    rows[index], rows[other] = rows[other], rows[index]
                    change_positions(rows)
            elif action == "membership":
                chat_id = payload.get("chat_id")
                mode = payload.get("mode")
                if type(chat_id) is not int or chat_id not in allowed or mode not in ("auto", "include", "exclude"):
                    return error("Некорректное действие с чатом.")
                included = [pk for pk in folder.included_chat_ids if pk != chat_id and pk in allowed]
                excluded = [pk for pk in folder.excluded_chat_ids if pk != chat_id and pk in allowed]
                if mode == "include":
                    included.append(chat_id)
                elif mode == "exclude" and not uses_explicit_list(folder):
                    excluded.append(chat_id)
                pins = [pk for pk in folder.pinned_chat_ids if pk in allowed
                        and (pk != chat_id or mode == "include")]
                if len(set(included) | set(pins)) > MAX_CHATS or len(excluded) > MAX_CHATS:
                    return error("Достигнут предел в 200 чатов.")
                folder.included_chat_ids, folder.excluded_chat_ids, folder.pinned_chat_ids = included, excluded, pins
                folder.revision += 1
                folder.save(update_fields=["included_chat_ids", "excluded_chat_ids", "pinned_chat_ids", "revision"])
            else:
                return error("Неизвестное действие.")
        except ValueError as exc:
            return error(str(exc))
        return JsonResponse({"ok": True, "folder": serialize(folder, allowed)})
