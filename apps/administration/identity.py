"""Platform account identity edits; never edits passwords or approves email."""
from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q

from apps.accounts.identity import (
    DISPLAY_NAME, OLD, PROPOSED, normalize, proposed_email, reserve, unavailable,
)
from apps.accounts.models import AccountIdentityReservation, User
from apps.messenger.models import Chat


class AccountIdentityForm(forms.Form):
    display_name = forms.CharField(label="Новое имя", required=False, max_length=150,
                                   widget=forms.TextInput(attrs={"autocomplete": "off"}))
    username = forms.CharField(
        label="Новый @ID", required=False, max_length=151,
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
    )
    email = forms.EmailField(label="Новая почта", required=False, max_length=254,
                             widget=forms.EmailInput(attrs={"autocomplete": "off"}))
    reason = forms.CharField(label="Причина (необязательно)", required=False, max_length=300,
                             widget=forms.TextInput(attrs={"autocomplete": "off"}))

    def clean_username(self):
        username = self.cleaned_data["username"]
        if username:
            username = User.normalize_username(username.removeprefix("@"))
            if not username:
                raise ValidationError("Введите новый @ID.")
            User._meta.get_field("username").clean(username, None)
        return username

    def clean_email(self):
        return self.cleaned_data["email"].lower()


def change_identity(user, form):
    """Apply validated fields to a locked ordinary account; caller is atomic."""
    name = form.cleaned_data["display_name"]
    username = form.cleaned_data["username"]
    email = form.cleaned_data["email"]
    changed = []
    fields = []
    if not (username or email or name):
        form.add_error(None, "Укажите хотя бы одно изменение.")
        return changed

    users = User.objects.exclude(pk=user.pk)

    if username and username != user.username:
        if (
            unavailable(username, user.pk)
            or users.filter(Q(username__iexact=username) | Q(email__iexact=username)).exists()
            or Chat.objects.filter(username__iexact=username).exists()
            or normalize(username) in {normalize(user.email), normalize(email)}
            or unavailable(user.username, user.pk)
        ):
            form.add_error("username", "Этот @ID недоступен.")
    proposal = proposed_email(user) if email else None
    if email and normalize(email) != normalize(user.email) and (
        (unavailable(email) and not (proposal and normalize(proposal.value) == normalize(email)))
        or users.filter(Q(email__iexact=email) | Q(username__iexact=email)).exists()
        or Chat.objects.filter(username__iexact=email).exists()
        or normalize(email) == normalize(username or user.username)
    ):
        form.add_error("email", "Этот адрес недоступен.")
    if form.errors:
        return changed

    if name and name != user.display_name:
        reserve(user, user.display_name, DISPLAY_NAME)
        user.first_name, user.last_name = name, ""
        fields.extend(("first_name", "last_name"))
        changed.append("имя")

    if username and username != user.username:
        if normalize(username) != normalize(user.username):
            reserve(user, user.username, OLD)
        user.username = username
        fields.append("username")
        changed.append("@ID")

    if email and normalize(email) != normalize(user.email):
        if not proposal or normalize(proposal.value) != normalize(email):
            AccountIdentityReservation.objects.filter(user=user, kind=PROPOSED).delete()
            reserve(user, email, PROPOSED)
            changed.append("запрос на смену почты")
    elif email and proposal:
        # State the current verified address to withdraw a mistaken nomination.
        proposal.delete()
        changed.append("отмена смены почты")

    if changed:
        # Invalidate outstanding sign-ins and credential links. No password,
        # role, or 2FA enrollment changes. The former verified email is kept
        # until the owner of the account confirms the new one.
        user.security_version += 1
        user.save(update_fields=[*fields, "security_version"])
    else:
        form.add_error(None, "Новых изменений нет.")
    return changed
