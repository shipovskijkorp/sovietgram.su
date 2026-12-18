"""Personal labels never replace another user's public identity."""
import unicodedata

from django.db.models import Exists, OuterRef, Q

from apps.accounts.models import Comradeship, UserBlock

from .models import Contact


def visible_aliases(owner):
    """Filter aliases inside the caller's SQL so the sidebar stays batched."""
    peer = OuterRef("user_id")
    accepted = Comradeship.objects.filter(accepted_at__isnull=False).filter(
        Q(first=owner, second_id=peer) | Q(second=owner, first_id=peer)
    )
    blocked = UserBlock.objects.filter(
        Q(blocker=owner, blocked_id=peer) | Q(blocked=owner, blocker_id=peer)
    )
    return Contact.objects.filter(owner=owner, user__is_active=True).filter(Exists(accepted), ~Exists(blocked))


def contact_aliases(owner):
    return dict(visible_aliases(owner).exclude(alias="").values_list("user_id", "alias"))


def contact_display_name(owner, user, aliases=None):
    if owner.pk == user.pk:
        return user.display_name
    if aliases is None:
        if hasattr(user, "contact_alias_ui"):
            alias = user.contact_alias_ui
        else:
            alias = visible_aliases(owner).filter(user=user).values_list("alias", flat=True).first()
    else:
        alias = aliases.get(user.pk)
    return alias or user.display_name


def normalize_alias(value):
    if any(unicodedata.category(char) in {"Cc", "Cs", "Cf"} for char in value):
        raise ValueError("Имя не должно содержать управляющие символы.")
    alias = " ".join(value.split())
    if len(alias) > 100:
        raise ValueError("Имя должно содержать не более 100 символов.")
    return alias
