from django.contrib.auth import SESSION_KEY
from django.test import TestCase
from django.urls import reverse

from .models import User


class MultiAccountTests(TestCase):
    password = "Sovietgram-test-1945"

    def setUp(self):
        self.first = User.objects.create_user(
            username="first",
            email="first@example.com",
            password=self.password,
        )
        self.second = User.objects.create_user(
            username="second",
            email="second@example.com",
            password=self.password,
        )
        self.client.force_login(self.first)

    def test_each_account_keeps_its_own_login_time_when_switching(self):
        self.client.logout()
        first_login = self.client.post(
            reverse("accounts:login"),
            {"username": self.first.username, "password": self.password},
        )
        self.assertEqual(first_login.status_code, 302)
        first_time = self.client.session["sovietgram_session_login_times_v1"][str(self.first.pk)]

        added = self.client.post(
            reverse("accounts:add_account"),
            {"username": self.second.username, "password": self.password},
        )
        self.assertRedirects(added, reverse("messenger:home"))
        login_times = self.client.session["sovietgram_session_login_times_v1"]
        self.assertEqual(login_times[str(self.first.pk)], first_time)
        self.assertIn(str(self.second.pk), login_times)

        state_url = reverse("accounts:settings")
        response = self.client.get(
            state_url, {"action": "privacy_state"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.json()["sessions"][0]["login_at"], login_times[str(self.second.pk)])

        switched = self.client.post(
            reverse("accounts:switch_account", args=[self.first.pk])
        )
        self.assertRedirects(switched, reverse("messenger:home"))
        first_state = self.client.get(
            state_url, {"action": "privacy_state"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(first_state.json()["sessions"][0]["login_at"], first_time)

    def test_add_account_keeps_first_session_and_switches_to_second(self):
        response = self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )
        self.assertRedirects(response, reverse("messenger:home"))

        session = self.client.session
        self.assertEqual(int(session[SESSION_KEY]), self.second.pk)
        account_ids = {
            int(item["user_id"])
            for item in session["sovietgram_accounts_v1"]
        }
        self.assertEqual(account_ids, {self.first.pk, self.second.pk})

    def test_switch_account_does_not_require_password_again(self):
        self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )

        response = self.client.post(
            reverse("accounts:switch_account", args=[self.first.pk])
        )
        self.assertRedirects(response, reverse("messenger:home"))
        self.assertEqual(int(self.client.session[SESSION_KEY]), self.first.pk)

    def test_logout_removes_only_current_account_when_another_slot_exists(self):
        self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )

        response = self.client.post(reverse("accounts:logout"))
        self.assertRedirects(response, reverse("messenger:home"))
        self.assertEqual(int(self.client.session[SESSION_KEY]), self.first.pk)
        remaining = self.client.session["sovietgram_accounts_v1"]
        self.assertEqual([int(item["user_id"]) for item in remaining], [self.first.pk])

    def test_sidebar_uses_single_full_header_account_toggle(self):
        response = self.client.get(reverse("messenger:home"))
        self.assertContains(
            response,
            'class="profile-account-header" id="profileAccountToggle" type="button"',
            html=False,
        )
        self.assertContains(
            response,
            'class="profile-account-header__chevron"',
            html=False,
        )
        self.assertContains(
            response,
            'id="profileAccountList" hidden',
            html=False,
        )
        self.assertNotContains(response, "profileAccountToggleInput", html=False)
        self.assertNotContains(response, "profile-accounts__toggle", html=False)
        self.assertNotContains(response, "profile-drawer__username", html=False)
        self.assertContains(response, "Добавить аккаунт")
        self.assertContains(response, "Создать группу")
        self.assertContains(response, "Создать канал")
        self.assertNotContains(response, "Звонки")
        self.assertNotContains(response, reverse("messenger:calls"))
        self.assertContains(self.client.get(reverse("messenger:calls")), "<strong>Звонки</strong>", html=True)
        self.assertNotContains(response, "Кошелёк")
        self.assertNotContains(response, "Ночной режим")
        drawer = response.content.decode().split('id="profileMenu"', 1)[1].split("</aside>", 1)[0]
        self.assertNotIn("эмодзи-статус", drawer.casefold())

    def test_saved_account_avatar_has_hard_dimensions(self):
        self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )
        response = self.client.get(reverse("messenger:home"))
        self.assertContains(response, 'class="profile-account-item__avatar"', html=False)
        self.assertContains(response, "profile-account-item--current", html=False)

    def test_sidebar_lists_saved_accounts(self):
        self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )
        response = self.client.get(reverse("messenger:home"))
        self.assertContains(response, "profile-account-item--current", html=False)
        self.assertContains(response, ">first</strong>", html=False)
        self.assertContains(response, ">second</strong>", html=False)
        self.assertContains(response, "Добавить аккаунт")


    def test_password_change_refreshes_multiaccount_session_hash(self):
        self.client.post(
            reverse("accounts:add_account"),
            {
                "username": self.second.username,
                "password": self.password,
            },
        )
        self.client.post(
            reverse("accounts:switch_account", args=[self.first.pk])
        )

        changed_password = "Sovietgram-test-1946"
        changed = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": self.password,
                "new_password1": changed_password,
                "new_password2": changed_password,
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(changed.status_code, 200)
        self.assertTrue(changed.json()["ok"])

        switched_away = self.client.post(
            reverse("accounts:switch_account", args=[self.second.pk])
        )
        self.assertRedirects(switched_away, reverse("messenger:home"))
        self.assertEqual(int(self.client.session[SESSION_KEY]), self.second.pk)

        switched_back = self.client.post(
            reverse("accounts:switch_account", args=[self.first.pk])
        )
        self.assertRedirects(switched_back, reverse("messenger:home"))
        self.assertEqual(int(self.client.session[SESSION_KEY]), self.first.pk)

    def test_add_account_can_register_new_account(self):
        response = self.client.post(
            reverse("accounts:add_account"),
            {
                "mode": "register",
                "username": "third",
                "email": "third@example.com",
                "password1": self.password,
                "password2": self.password,
            },
        )
        self.assertRedirects(response, reverse("messenger:home"))
        third = User.objects.get(username="third")
        self.assertEqual(int(self.client.session[SESSION_KEY]), third.pk)
        account_ids = {
            int(item["user_id"])
            for item in self.client.session["sovietgram_accounts_v1"]
        }
        self.assertEqual(account_ids, {self.first.pk, third.pk})

    def test_add_account_page_exposes_login_and_registration_modes(self):
        response = self.client.get(reverse("accounts:add_account"))
        self.assertContains(response, "Войти")
        self.assertContains(response, "Создать новый")
        registration = self.client.get(
            f"{reverse('accounts:add_account')}?mode=register"
        )
        self.assertContains(registration, 'name="mode" value="register"', html=False)
        self.assertContains(registration, "Создать и переключиться")
