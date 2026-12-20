from datetime import timedelta
from urllib.parse import urlsplit

import pyotp
from django.contrib.auth import SESSION_KEY
from django.core import mail
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.identity import PROPOSED, reserve
from apps.accounts.models import SecurityEvent, User
from apps.accounts.security_events import HISTORY_LIMIT, purge_expired_logins, record_event
from apps.accounts.two_factor import encrypt_secret, new_recovery_codes

from .models import PlatformAudit


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SOVIETGRAM_PUBLIC_URL="https://sovietgram.su",
    SOVIETGRAM_BACKGROUND_MAINTENANCE=True,
)
class AccountAccessTests(TestCase):
    password = "Demo-current-1945!"
    temporary = "Temporary-safe-2687!"
    replacement = "My-new-long-password-4911!"

    def setUp(self):
        cache.clear()
        self.actor = User.objects.create_user(
            "staffmember", "staff@example.net", self.password, platform_role="admin",
            two_factor_secret=encrypt_secret(pyotp.random_base32()),
        )
        self.actor_codes = self.with_codes(self.actor)
        self.target = User.objects.create_user(
            "ordinary", "ordinary@example.net", self.password, email_verified_at=timezone.now(),
        )
        self.peer = User.objects.create_user("other", "other@example.net", self.password)
        self.staff = Client()
        self.staff.force_login(self.actor)

    @staticmethod
    def with_codes(user):
        codes, hashes = new_recovery_codes()
        user.two_factor_secret = encrypt_secret(pyotp.random_base32())
        user.two_factor_recovery_hashes = hashes
        user.save(update_fields=["two_factor_secret", "two_factor_recovery_hashes"])
        return codes

    def history(self, target=None):
        return reverse("administration:user_detail", args=[(target or self.target).pk])

    def legacy_history(self, target=None):
        return reverse("administration:user_security", args=[(target or self.target).pk])

    def reset(self, index=0, client=None, **data):
        return (client or self.staff).post(reverse("administration:user_password_reset", args=[self.target.pk]), {
            "account_id": self.actor.pk, "reason": "Запрос владельца аккаунта",
            "actor_password": self.password, "otp": self.actor_codes[index], "action": "email",
            **data,
        })

    def link(self):
        return urlsplit(next(word for word in mail.outbox[0].body.split()
                             if word.startswith("https://sovietgram.su/"))).path

    def test_history_takes_90_days_per_account_and_separates_passwords_from_addresses(self):
        expired = SecurityEvent.objects.create(user=self.target, kind="login", device="OLD-LOGIN")
        SecurityEvent.objects.filter(pk=expired.pk).update(created_at=timezone.now() - timedelta(days=91))
        recent = SecurityEvent.objects.create(user=self.target, kind="login", device="<script>recent</script>")
        SecurityEvent.objects.filter(pk=recent.pk).update(created_at=timezone.now() - timedelta(days=89))
        SecurityEvent.objects.create(user=self.peer, kind="login", device="OTHER-ACCOUNT")
        SecurityEvent.objects.create(user=self.target, kind="email_change",
                                     previous_email="old@example.org", new_email=self.target.email)
        SecurityEvent.objects.create(user=self.target, kind="password", device="DEVICE-NOT-IN-PASSWORD-HISTORY")
        first = self.staff.get(self.history())
        self.assertContains(first, 'id="account-security"')
        self.assertContains(first, "Сброс пароля")
        self.assertContains(first, "&lt;script&gt;recent&lt;/script&gt;")
        for value in ("OLD-LOGIN", "OTHER-ACCOUNT", "old@example.org", self.target.password):
            self.assertNotContains(first, value)
        self.assertIn("no-store", first["Cache-Control"])
        self.assertContains(self.staff.get(self.history(), {"section": "email"}), "old@example.org")
        passwords = self.staff.get(self.history(), {"section": "password"})
        self.assertContains(passwords, "Изменение пароля")
        self.assertNotContains(passwords, "DEVICE-NOT-IN-PASSWORD-HISTORY")
        self.assertNotContains(passwords, self.target.password)
        self.assertEqual(purge_expired_logins(), 1)
        self.assertFalse(SecurityEvent.objects.filter(pk=expired.pk).exists())
        self.assertTrue(SecurityEvent.objects.filter(pk=recent.pk).exists())

    def test_history_fragment_preserves_permissions_and_only_renders_requested_events(self):
        SecurityEvent.objects.create(user=self.target, kind="login", device="PRIVATE-LOGIN")
        SecurityEvent.objects.create(user=self.target, kind="email_change",
                                     previous_email="old@example.org", new_email=self.target.email)
        headers = {"X-Account-Security": "events"}
        response = self.staff.get(self.history(), {"section": "email"}, headers=headers)
        self.assertContains(response, 'data-security-events="email"')
        self.assertContains(response, "old@example.org")
        for value in ("PRIVATE-LOGIN", "Сброс пароля", "csrfmiddlewaretoken", "<html"):
            self.assertNotContains(response, value)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("X-Account-Security", response["Vary"])
        self.assertEqual(Client().get(self.history(), headers=headers).status_code, 302)
        member = Client()
        member.force_login(self.peer)
        self.assertEqual(member.get(self.history(), headers=headers).status_code, 403)
        User.objects.filter(pk=self.peer.pk).update(platform_role="moderator")
        self.assertEqual(member.get(self.history(), headers=headers).status_code, 403)
        self.assertEqual(self.staff.get(self.history(self.actor), headers=headers).status_code, 403)

    def test_busy_account_keeps_full_date_window_and_credential_history(self):
        for kind in (SecurityEvent.Kind.LOGIN, SecurityEvent.Kind.PASSWORD):
            SecurityEvent.objects.bulk_create(
                [SecurityEvent(user=self.target, kind=kind) for _ in range(HISTORY_LIMIT)],
            )
        request = RequestFactory().get("/")
        record_event(request, self.target, SecurityEvent.Kind.LOGIN)
        record_event(request, self.target, SecurityEvent.Kind.PASSWORD)
        record_event(request, self.target, SecurityEvent.Kind.FACTOR_CODES)
        for kind in (SecurityEvent.Kind.LOGIN, SecurityEvent.Kind.PASSWORD):
            self.assertEqual(self.target.security_events.filter(kind=kind).count(), HISTORY_LIMIT + 1)
        self.assertContains(self.staff.get(self.history()), "page=2#account-security")

    def test_legacy_history_redirect_preserves_filter_and_page(self):
        full_url = self.history() + "?section=email&page=2#account-security"
        self.assertRedirects(
            self.staff.get(self.legacy_history(), {"section": "email", "page": 2, "extra": "//example.org"}),
            full_url,
        )

    def test_display_browser_and_system_with_original_details(self):
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/133.0 Safari/537.36 Edg/133.0"
        SecurityEvent.objects.create(user=self.target, kind="login", device=user_agent)
        response = self.staff.get(self.history())
        self.assertContains(response, "Edge · Windows")
        self.assertContains(response, "<summary>Строка браузера</summary>", html=True)
        self.assertContains(response, user_agent)

    def test_permissions_for_view_and_reset(self):
        self.assertEqual(Client().get(self.history()).status_code, 302)
        member = Client()
        member.force_login(self.peer)
        self.assertEqual(member.get(self.history()).status_code, 403)
        User.objects.filter(pk=self.peer.pk).update(platform_role="moderator")
        self.assertEqual(member.get(self.history()).status_code, 403)
        self.assertEqual(self.staff.get(self.legacy_history(self.actor)).status_code, 403)
        self.assertNotContains(self.staff.get(self.history(self.actor)), 'id="account-security"')
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.actor)
        self.assertEqual(self.reset(client=csrf).status_code, 403)
        self.assertEqual(self.reset(otp="invalid").status_code, 400)
        self.assertEqual(self.reset(actor_password="invalid").status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_link_uses_existing_flow_only_to_current_verified_email_and_cooldown(self):
        reserve(self.target, "pending@example.net", PROPOSED)
        response = self.reset(email="attacker@example.net")
        self.assertRedirects(response, self.history() + "#account-security-reset", fetch_redirect_response=False)
        next_page = self.staff.get(response.url)
        self.assertContains(next_page, "Ссылка отправлена на подтверждённую почту пользователя.", count=1)
        self.assertEqual(mail.outbox[0].to, [self.target.email])
        self.assertEqual(self.reset(1).status_code, 400)
        self.assertEqual(len(mail.outbox), 1)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.password))
        self.assertFalse(self.target.password_change_required)
        self.assertEqual(PlatformAudit.objects.filter(action="password_reset_link_requested").count(), 1)
        self.assertFalse(SecurityEvent.objects.filter(user=self.target, kind__in=("password_reset", "admin_password_reset")).exists())
        link = self.link()
        guest = Client()
        self.assertContains(guest.get(link), "Установите новый пароль")
        self.assertEqual(guest.post(link, {
            "new_password1": self.replacement, "new_password2": self.replacement,
        }).status_code, 302)
        self.assertEqual(guest.post(link, {
            "new_password1": self.replacement, "new_password2": self.replacement,
        }).status_code, 400)
        self.assertTrue(SecurityEvent.objects.filter(user=self.target, kind="password_reset").exists())

    def test_legacy_account_without_verified_mail_or_factor_can_use_temporary_password(self):
        self.target.email_verified_at = None
        self.target.save(update_fields=["email_verified_at"])
        panel = self.staff.get(self.history())
        self.assertNotContains(panel, "Отправить ссылку на почту")
        self.assertContains(panel, "Установить временный пароль")
        self.assertContains(panel, "Установить постоянный пароль")
        self.assertEqual(self.reset().status_code, 400)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(PlatformAudit.objects.filter(target_id=self.target.pk).exists())
        response = self.reset(action="temporary", temporary_password=self.temporary)
        self.assertRedirects(response, self.history() + "#account-security-reset")
        self.assertNotContains(self.staff.get(response.url), self.temporary)
        guest = Client()
        change = reverse("accounts:password_change")
        guest.post(reverse("accounts:login"), {"username": self.target.username, "password": self.temporary})
        self.assertIn(SESSION_KEY, guest.session)
        self.assertRedirects(guest.get(reverse("messenger:home")), change)
        self.assertNotContains(guest.get(change), "Введите временный пароль и новый код")
        self.assertEqual(guest.post(change, {
            "account_id": self.target.pk, "old_password": self.temporary,
            "new_password1": self.replacement, "new_password2": self.replacement,
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 200)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.replacement))
        self.assertFalse(self.target.password_change_required)
        self.assertFalse(self.target.two_factor_enabled)
        self.assertIsNone(self.target.email_verified_at)
        self.assertEqual(guest.get(reverse("messenger:home")).status_code, 200)

    def test_permanent_password_requires_staff_factor_and_preserves_user_factor(self):
        codes = self.with_codes(self.target)
        User.objects.filter(pk=self.target.pk).update(password_change_required=True)
        prior_session = Client()
        prior_session.force_login(self.target)
        rejected = self.reset(action="permanent", temporary_password=self.replacement, otp="invalid")
        self.assertContains(rejected, "Введите действительный новый код 2FA.", status_code=400)
        self.assertNotContains(rejected, self.replacement, status_code=400)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.password))
        self.assertFalse(PlatformAudit.objects.filter(action="permanent_password_set").exists())

        updated = self.reset(action="permanent", temporary_password=self.replacement)
        self.assertRedirects(updated, self.history() + "#account-security-reset", fetch_redirect_response=False)
        self.assertContains(self.staff.get(updated.url), "Постоянный пароль установлен.")
        self.assertEqual(urlsplit(prior_session.get(reverse("messenger:home")).url).path, reverse("accounts:login"))
        self.target.refresh_from_db()
        self.assertFalse(self.target.password_change_required)
        self.assertTrue(self.target.two_factor_enabled)
        self.assertTrue(self.target.check_password(self.replacement))
        audit = PlatformAudit.objects.get(action="permanent_password_set")
        self.assertNotIn(self.replacement, str(vars(audit)))
        self.assertNotIn(self.target.password, str(vars(audit)))
        self.assertEqual(self.target.security_events.filter(kind=SecurityEvent.Kind.ADMIN_RESET).count(), 1)

        guest = Client()
        self.assertRedirects(guest.post(reverse("accounts:login"), {
            "username": self.target.username, "password": self.replacement,
        }), reverse("accounts:login_factor"))
        self.assertNotIn(SESSION_KEY, guest.session)
        guest.post(reverse("accounts:login_factor"), {"otp": codes[0]})
        self.assertEqual(guest.get(reverse("messenger:home")).status_code, 200)

    def test_manual_password_modes_cannot_reset_an_inactive_or_staff_account(self):
        for flags, status in (
            ({"is_active": False}, 400), ({"is_active": True, "platform_suspended_at": timezone.now()}, 400),
            ({"platform_suspended_at": None, "platform_role": "moderator"}, 403),
        ):
            User.objects.filter(pk=self.target.pk).update(**flags)
            for mode in ("temporary", "permanent"):
                with self.subTest(flags=flags, mode=mode):
                    self.assertEqual(self.reset(action=mode, temporary_password=self.replacement).status_code, status)
        self.target.refresh_from_db()
        self.assertTrue(self.target.check_password(self.password))
        self.assertFalse(PlatformAudit.objects.filter(target_id=self.target.pk).exists())

    def test_temporary_password_revokes_sessions_and_blocks_app_until_changed_by_user_with_2fa(self):
        owner_codes = self.with_codes(self.target)
        original = Client()
        original.force_login(self.target)
        response = self.reset(action="temporary", temporary_password=self.temporary)
        self.assertRedirects(response, self.history() + "#account-security-reset")
        self.assertEqual(original.get(reverse("messenger:home")).url.split("?")[0], reverse("accounts:login"))
        self.target.refresh_from_db()
        self.assertFalse(self.target.check_password(self.password))
        self.assertTrue(self.target.check_password(self.temporary))
        self.assertTrue(self.target.password_change_required)
        self.assertEqual(SecurityEvent.objects.get(user=self.target, kind="admin_password_reset").device, "")
        self.assertNotContains(self.staff.get(self.history(), {"section": "password"}), self.temporary)

        user_client = Client()
        first = user_client.post(reverse("accounts:login"), {
            "username": self.target.username, "password": self.temporary,
        })
        self.assertRedirects(first, reverse("accounts:login_factor"))
        self.assertNotIn(SESSION_KEY, user_client.session)
        user_client.post(reverse("accounts:login_factor"), {"otp": owner_codes[0]})
        change_url = reverse("accounts:password_change")
        self.assertEqual(user_client.get(reverse("messenger:home")).url, change_url)
        self.assertEqual(user_client.get(reverse("accounts:settings"),
                                        HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 403)
        self.assertContains(user_client.get(change_url), "Установите свой пароль")
        def set_password(new, code):
            return user_client.post(change_url, {
                "account_id": self.target.pk, "old_password": self.temporary,
                "new_password1": new, "new_password2": new, "otp": code,
            }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(set_password(self.temporary, owner_codes[1]).status_code, 400)
        self.assertEqual(set_password(self.replacement, owner_codes[0]).status_code, 400)
        self.assertEqual(set_password(self.replacement, owner_codes[1]).status_code, 200)
        self.target.refresh_from_db()
        self.assertFalse(self.target.password_change_required)
        self.assertFalse(self.target.check_password(self.temporary))
        self.assertTrue(self.target.check_password(self.replacement))
        self.assertTrue(self.target.two_factor_enabled)
        self.assertEqual(user_client.get(reverse("messenger:home")).status_code, 200)
        self.assertTrue(SecurityEvent.objects.filter(user=self.target, kind="password").exists())
