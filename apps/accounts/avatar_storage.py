"""Cleanup and current-avatar payload for profile photos."""
from django.db import transaction

from .models import AvatarHistory, User


def delete_unused_avatar(name, storage):
    if not name or storage is None:
        return

    def cleanup():
        # Legacy archive files still belong to the user and remain exportable.
        if not User.objects.filter(avatar=name).exists() and not AvatarHistory.objects.filter(image=name).exists():
            storage.delete(name)

    transaction.on_commit(cleanup, robust=True)


def current_photo_payload(user, *, visible=True):
    if not visible or not user.avatar:
        return []
    return [{"id": "current", "url": user.avatar_url, "current": True}]
