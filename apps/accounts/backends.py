from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db import transaction

from .identity import alias_owner_id, identifier_key, normalize
from .lifecycle import delete_user_account
from .privacy import account_expired_for_inactivity
from .two_factor import verify_factor_locked


class EmailOrUsernameBackend(ModelBackend):
    """Password plus TOTP/recovery code when required."""

    def user_can_authenticate(self, user):
        return super().user_can_authenticate(user) and not user.platform_suspended_at

    def authenticate(self, request, username=None, password=None, otp=None, **kwargs):
        # The Django authentication API always requires both factors.
        with transaction.atomic():
            user = self._password_user(username, password, **kwargs)
            if user is None or (user.two_factor_enabled and not verify_factor_locked(user, otp)):
                return None
            return user

    def check_first_factor(self, username, password):
        """For the staged web login only; never returns an authenticated session."""
        with transaction.atomic():
            return self._password_user(username, password)

    def _password_user(self, username, password, **kwargs):
        UserModel = get_user_model()
        identifier = username or kwargs.get(UserModel.USERNAME_FIELD)
        if not identifier or password is None:
            return None
        user = UserModel._default_manager.filter(username__iexact=identifier).first()
        if user is None:
            user = UserModel._default_manager.filter(email__iexact=identifier).first()
        user_id = user.pk if user is not None else alias_owner_id(identifier)
        if user_id is None:
            UserModel().set_password(password)
            return None
        user = UserModel._default_manager.select_for_update().filter(pk=user_id).first()
        if user is None or not user.check_password(password):
            return None
        old_identifier = normalize(identifier) not in {normalize(user.username), normalize(user.email)}
        if old_identifier and alias_owner_id(identifier) != user.pk:
            return None
        if account_expired_for_inactivity(user):
            delete_user_account(user)
            return None
        if not self.user_can_authenticate(user):
            return None
        user.login_identifier_key = identifier_key(identifier)
        user.used_old_identifier = old_identifier
        return user
