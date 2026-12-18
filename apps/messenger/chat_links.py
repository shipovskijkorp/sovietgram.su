"""User-facing chat links; numeric routes remain stable for API and legacy URLs."""
from django.urls import reverse
from django.utils.text import slugify

from .models import Chat


def direct_key(viewer_id, other_id):
    return f"self:{viewer_id}" if viewer_id == other_id else ":".join(
        map(str, sorted((viewer_id, other_id)))
    )


def chat_url(chat, viewer=None, *, peer=None):
    if chat.type == Chat.Type.PRIVATE and viewer is not None:
        if chat.direct_key == direct_key(viewer.pk, viewer.pk):
            return reverse("messenger:direct_address", args=[viewer.username])
        if peer is None:
            peer = next((person for person in chat.participants.all() if person.pk != viewer.pk), None)
        if (peer and peer.is_active and not peer.platform_suspended_at and peer.username not in {".", ".."}
                and chat.direct_key == direct_key(viewer.pk, peer.pk)):
            return reverse("messenger:direct_address", args=[peer.username])
    if chat.type in {Chat.Type.GROUP, Chat.Type.CHANNEL}:
        route = "messenger:group_address" if chat.type == Chat.Type.GROUP else "messenger:channel_address"
        if chat.username and not chat.platform_public_restricted:
            return reverse(route, args=[chat.username])
        # Tilde is never allowed in a public @ID. Keep name-less communities
        # addressable without making their internal links public or joinable.
        label = slugify(chat.title or "", allow_unicode=True)[:40].rstrip("-_") if not chat.platform_public_restricted else ""
        return reverse(route, args=[f"{label or chat.type}~{chat.pk}"])
    return reverse("messenger:chat", args=[chat.pk])
