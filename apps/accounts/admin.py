from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminUserCreationForm

from .models import User
from .forms import SovietgramAdminAuthenticationForm
from .identity import lock_identity_namespace, unavailable

admin.site.login_form = SovietgramAdminAuthenticationForm
admin.site.login_template = "accounts/login.html"


class SovietgramAdminUserCreationForm(AdminUserCreationForm):
    def clean_username(self):
        username = super().clean_username()
        # The Django admin change-form handler wraps POSTs in a transaction.
        lock_identity_namespace()
        if unavailable(username) or User.objects.filter(email__iexact=username).exists():
            raise forms.ValidationError("Этот логин недоступен.")
        return username


@admin.register(User)
class SovietgramUserAdmin(UserAdmin):
    add_form = SovietgramAdminUserCreationForm
    fieldsets = UserAdmin.fieldsets + (
        ("Профиль Sovietgram", {"fields": ("bio", "avatar", "last_seen_at")}),
        ("Настройки Sovietgram", {"fields": ("theme", "enter_to_send")}),
    )
    readonly_fields = ("last_seen_at",)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "username", "email") if obj is not None else fields

    def save_model(self, request, obj, form, change):
        # An admin form opened before enrollment must not restore stale 2FA
        # credentials, replay counters, password hashes or security versions.
        if not change:
            return super().save_model(request, obj, form, change)
        writable = {field.name for field in obj._meta.concrete_fields if not field.primary_key and field.editable}
        fields = writable.intersection(form.changed_data) - {"password"}
        if User.objects.filter(pk=obj.pk, platform_suspended_at__isnull=False).exists():
            fields.discard("is_active")
        if fields:
            obj.save(update_fields=fields)
