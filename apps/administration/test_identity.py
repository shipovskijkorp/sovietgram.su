from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from urllib.parse import urlsplit

import pyotp
from django.contrib.auth import SESSION_KEY
from django.core import mail
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.identity import DISPLAY_NAME, OLD, PROPOSED, lock_identity_namespace, reserve
from apps.accounts.maintenance import purge_expired_identity_reservations
from apps.accounts.models import AccountIdentityReservation, AccountSecurityRequest, User
from apps.accounts.two_factor import encrypt_secret

from .models import PlatformAudit


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION=False,
    SOVIETGRAM_PUBLIC_URL="https://sovietgram.su",
)
class AccountIdentityAdminTests(TestCase):
    password = "Test-password-1945!"

    def setUp(self):
        cache.clear()
        self.target = self.make_user("previousid", first_name="Прежнее имя", email_verified_at=timezone.now())
        self.admin = self.make_user("platformadmin", role="admin")
        self.mod = self.make_user("platformmod", role="moderator")
        self.other = self.make_user("someoneelse")
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def make_user(self, username, role="", **data):
        return User.objects.create_user(
            username, f"{username}@example.net", self.password, platform_role=role,
            two_factor_secret=encrypt_secret(pyotp.random_base32()) if role else "", **data,
        )

    def endpoint(self, target=None):
        return reverse("administration:user_identity", args=[(target or self.target).pk])

    def edit(self, client=None, actor=None, target=None, **data):
        return (client or self.admin_client).post(self.endpoint(target), {
            "account_id": (actor or self.admin).pk,
            "reason": "Проверка смены данных",
            **data,
        })

    def login(self, identifier, client=None, password=None, follow=True):
        return (client or Client()).post(reverse("accounts:login"), {
            "username": identifier, "password": password or self.password,
        }, follow=follow)

    def link(self):
        return urlsplit(next(word for word in mail.outbox[0].body.split()
                             if word.startswith("https://sovietgram.su/"))).path

    def request_change(self, client, **data):
        return client.post(reverse("accounts:email_change"), {"password": self.password, **data})

    def test_staff_form_requires_2fa_and_csrf_and_protects_privileged_accounts(self):
        detail = reverse("administration:user_detail", args=[self.target.pk])
        self.assertContains(self.admin_client.get(detail), "Имя, @ID и почта")
        self.assertEqual(self.admin_client.get(self.endpoint()).status_code, 405)
        self.assertEqual(self.edit(username="newusername", reason="x" * 301).status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        self.assertEqual(self.edit(csrf_client, username="newusername").status_code, 403)
        mod_client = Client()
        mod_client.force_login(self.mod)
        self.assertEqual(self.edit(mod_client, self.mod, username="newusername").status_code, 403)
        self.assertEqual(self.edit(target=self.mod, username="newusername").status_code, 403)
        self.assertEqual(self.edit(target=self.admin, username="newusername").status_code, 403)
        User.objects.filter(pk=self.admin.pk).update(two_factor_secret="")
        self.assertEqual(self.edit(username="newusername").status_code, 403)
        self.assertFalse(PlatformAudit.objects.filter(action="identity_change").exists())

    def test_identity_change_without_reason_keeps_an_audit_entry(self):
        self.assertEqual(self.edit(username="newusername", reason="").status_code, 302)
        entry = PlatformAudit.objects.get(action="identity_change")
        self.assertEqual(entry.reason, "@ID")
        self.target.refresh_from_db()
        self.assertEqual(self.target.username, "newusername")

    def test_old_id_reserved_case_insensitively_then_released(self):
        stale = Client()
        stale.force_login(self.target)
        start = timezone.now()
        response = self.edit(username="@replacement", display_name="Новое имя")
        self.assertRedirects(response, reverse("administration:user_detail", args=[self.target.pk]) + "#account-identity")
        old = self.target.username
        self.target.refresh_from_db()
        self.assertEqual(self.target.username, "replacement")
        self.assertEqual(self.target.display_name, "Новое имя")
        self.assertEqual(stale.get(reverse("messenger:home")).status_code, 302)
        alias = self.target.identity_reservations.get(kind=OLD)
        self.assertEqual(alias.value, old)
        self.assertGreaterEqual(alias.expires_at, start + timedelta(days=30))
        self.assertEqual(self.target.identity_reservations.get(kind=DISPLAY_NAME).value, "Прежнее имя")
        audit = PlatformAudit.objects.get(action="identity_change")
        self.assertEqual((audit.actor_id, audit.target_id, audit.target_label), (self.admin.pk, self.target.pk, old))
        self.assertContains(self.login(old.upper()), "Вы вошли по прежнему логину")
        self.assertNotContains(self.login(old, password="wrong"), "Вы вошли по прежнему логину")
        self.assertNotContains(self.login("replacement"), "Вы вошли по прежнему логину")
        self.assertNotContains(self.login("Прежнее имя"), "Вы вошли по прежнему логину")

        newcomer = Client()
        signup = {"username": old.upper(), "email": "newcomer@example.net",
                  "password1": self.password, "password2": self.password}
        self.assertContains(newcomer.post(reverse("accounts:register"), signup), "Этот логин недоступен.")
        peer = Client()
        peer.force_login(self.other)
        response = peer.post(reverse("accounts:profile"), {"username": old, "email": self.other.email})
        self.assertContains(response, "Этот логин недоступен.")
        response = peer.post(reverse("messenger:create_community"), {
            "type": "channel", "title": "Taken", "username": old,
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Этот адрес недоступен.", response.json()["errors"]["username"][0]["message"])

        self.target.identity_reservations.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(Client().login(username=old, password=self.password))
        # Expiration is enforced in queries even before maintenance runs.
        self.assertEqual(newcomer.post(reverse("accounts:register"), signup).status_code, 302)
        self.assertEqual(purge_expired_identity_reservations(), 2)

    def test_old_id_notice_after_second_factor_only_and_challenge_expires_with_alias(self):
        secret = pyotp.random_base32()
        User.objects.filter(pk=self.target.pk).update(two_factor_secret=encrypt_secret(secret))
        self.assertEqual(self.edit(username="replacement").status_code, 302)
        factor_url = reverse("accounts:login_factor")
        first = Client()
        self.assertRedirects(self.login(self.target.username, client=first, follow=False), factor_url)
        self.assertNotContains(first.get(factor_url), "Вы вошли по прежнему логину")
        self.assertNotIn(SESSION_KEY, first.session)
        alias = self.target.identity_reservations.get(kind=OLD)
        alias.expires_at = timezone.now() - timedelta(seconds=1)
        alias.save(update_fields=["expires_at"])
        self.assertEqual(first.post(factor_url, {"otp": pyotp.TOTP(secret).now()}).url, reverse("accounts:login"))
        self.assertNotIn(SESSION_KEY, first.session)
        alias.expires_at = timezone.now() + timedelta(days=1)
        alias.save(update_fields=["expires_at"])
        self.login(self.target.username, client=first, follow=False)
        self.assertContains(first.post(factor_url, {"otp": pyotp.TOTP(secret).now()}, follow=True),
                            "Вы вошли по прежнему логину")

    def test_pending_email_needs_user_password_session_and_explicit_confirmation(self):
        old = self.target.email
        new = "replacement@example.net"
        self.assertEqual(self.edit(email=new.upper()).status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, old)
        self.assertEqual(self.target.identity_reservations.get(kind=PROPOSED).value, new)
        self.assertFalse(Client().login(username=new, password=self.password))
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(self.login(old), "Администрация назначила новый адрес почты")
        reset = reverse("accounts:password_reset")
        Client().post(reset, {"email": new})
        self.assertEqual(len(mail.outbox), 0)
        self.assertNotIn(new, PlatformAudit.objects.get(action="identity_change").reason)

        peer = Client()
        peer.force_login(self.other)
        self.assertContains(self.request_change(peer, email=new), "Этот адрес недоступен.")
        owner = Client()
        owner.force_login(self.target)
        self.assertContains(owner.get(reverse("accounts:email_change")), new)
        self.assertContains(self.request_change(owner, password="wrong"), "Неверный пароль.")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.request_change(owner, email="attacker@example.net").status_code, 302)
        self.assertEqual(mail.outbox[0].to, [new])
        url = self.link()
        self.assertEqual(Client().post(url).status_code, 403)
        self.assertEqual(peer.post(url).status_code, 403)
        self.assertContains(owner.get(url), "Подтвердить адрес?")
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, old)
        self.assertEqual(owner.post(url).status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, new)
        self.assertIsNotNone(self.target.email_verified_at)
        self.assertEqual(self.target.identity_reservations.get(kind=OLD).value, old)
        self.assertFalse(self.target.identity_reservations.filter(kind=PROPOSED).exists())
        self.assertEqual(owner.post(url).status_code, 400)
        self.assertEqual(mail.outbox[-1].to, [old])
        self.assertContains(self.login(old), "Вы вошли по прежнему логину")
        self.assertNotContains(self.login(new), "Вы вошли по прежнему логину")
        count = len(mail.outbox)
        Client().post(reset, {"email": old})
        self.assertEqual(len(mail.outbox), count)
        Client().post(reset, {"email": new})
        self.assertEqual(mail.outbox[-1].to, [new])

    def test_cancellation_and_expiry_cannot_turn_admin_link_into_bearer_link(self):
        new = "replacement@example.net"
        self.assertEqual(self.edit(email=new).status_code, 302)
        self.target.refresh_from_db()
        owner = Client()
        owner.force_login(self.target)
        self.assertEqual(self.request_change(owner).status_code, 302)
        url = self.link()
        proposal = self.target.identity_reservations.get(kind=PROPOSED)
        proposal.expires_at = timezone.now() - timedelta(seconds=1)
        proposal.save(update_fields=["expires_at"])
        self.assertEqual(Client().post(url).status_code, 400)
        self.assertEqual(owner.post(url).status_code, 400)
        self.assertEqual(self.edit(email="different@example.net").status_code, 302)
        self.assertEqual(self.edit(email=self.target.email).status_code, 302)
        self.assertFalse(AccountIdentityReservation.objects.filter(user=self.target, kind=PROPOSED).exists())
        self.assertTrue(AccountSecurityRequest.objects.filter(user=self.target).exists())
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, "previousid@example.net")

    def test_conflict_leaves_all_fields_unchanged(self):
        response = self.edit(display_name="Новое имя", username=self.other.username.upper(),
                             email="free@example.net")
        self.assertContains(response, "Этот @ID недоступен.", status_code=400)
        self.target.refresh_from_db()
        self.assertEqual(self.target.display_name, "Прежнее имя")
        self.assertFalse(self.target.identity_reservations.exists())


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION=False,
)
class IdentityClaimConcurrencyTests(TransactionTestCase):
    def test_registration_rechecks_claim_after_waiting_for_staff_update(self):
        if connection.vendor != "postgresql":
            self.skipTest("Exercises the production PostgreSQL advisory lock.")
        owner = User.objects.create_user("testowner", "owner@example.net", "Existing-password-123!")
        candidate = "pending@example.net"
        waiting = Event()

        def observed_lock():
            waiting.set()
            lock_identity_namespace()

        def register():
            try:
                return Client().post(reverse("accounts:register"), {
                    "username": "racing_signup", "email": candidate,
                    "password1": "Registration-password-321!", "password2": "Registration-password-321!",
                })
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                lock_identity_namespace()
                reserve(owner, candidate, PROPOSED)
                with patch("apps.accounts.views.lock_identity_namespace", observed_lock):
                    result = pool.submit(register)
                    self.assertTrue(waiting.wait(5), "Registration did not reach the identity lock.")
            self.assertContains(result.result(timeout=5), "Этот адрес недоступен.")
        self.assertFalse(User.objects.filter(email__iexact=candidate).exists())
