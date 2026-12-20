import pyotp

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.accounts.two_factor import encrypt_secret
from apps.messenger.models import Chat, ChatParticipant

from .models import PlatformAudit


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PlatformCommunityMembersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def user(name, role="", *, tfa=False):
            return User.objects.create_user(
                name, f"secret-{name}@example.net", "UserPassword1234",
                platform_role=role,
                two_factor_secret=encrypt_secret(pyotp.random_base32()) if tfa else "",
            )

        cls.admin = user("rosteradmin", User.PlatformRole.ADMIN, tfa=True)
        cls.platform_owner = user("rosterplatformowner", User.PlatformRole.OWNER, tfa=True)
        cls.moderator = user("rostermoderator", User.PlatformRole.MODERATOR, tfa=True)
        cls.unprotected_admin = user("rosterunprotected", User.PlatformRole.ADMIN)
        cls.owner = user("rosterowner")
        cls.manager = user("rostermanager")
        cls.member = user("rostermember")
        cls.hidden = user("rosterhidden")
        cls.group = Chat.objects.create(type=Chat.Type.GROUP, title="Private group")
        cls.channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Private channel")
        cls.direct = Chat.objects.create(type=Chat.Type.PRIVATE, title="Private direct")

        for chat in (cls.group, cls.channel):
            ChatParticipant.objects.create(chat=chat, user=cls.owner, role=ChatParticipant.Role.OWNER)
            ChatParticipant.objects.create(
                chat=chat, user=cls.manager, role=ChatParticipant.Role.ADMIN, admin_title="Редактор",
            )
            ChatParticipant.objects.create(chat=chat, user=cls.member, draft_text="sensitive roster draft")
            ChatParticipant.objects.create(chat=chat, user=cls.hidden, is_hidden=True)

    def roster(self, chat):
        return reverse("administration:community_members", args=[chat.pk])

    def test_staff_can_view_private_group_and_channel_and_is_audited(self):
        for actor, chat in ((self.admin, self.group), (self.platform_owner, self.channel)):
            with self.subTest(chat=chat, actor=actor):
                self.client.force_login(actor)
                response = self.client.get(self.roster(chat))
                self.assertContains(response, "<h1>Участники</h1>", html=True)
                self.assertContains(response, chat.title)
                self.assertContains(response, f"@{self.owner.username}")
                self.assertContains(response, f"@{self.manager.username}")
                self.assertContains(response, f"@{self.member.username}")
                self.assertContains(response, "Редактор")
                self.assertNotContains(response, self.hidden.username)
                self.assertNotContains(response, self.member.email)
                self.assertNotContains(response, "sensitive roster draft")
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
                self.assertTrue(PlatformAudit.objects.filter(
                    actor=actor, target_kind="community", target_id=chat.pk, action="view_community_members",
                ).exists())
                self.assertFalse(ChatParticipant.objects.filter(chat=chat, user=actor).exists())

    def test_roster_enforces_platform_role_two_factor_method_and_chat_type(self):
        self.assertEqual(self.client.get(self.roster(self.group)).status_code, 302)
        for actor in (self.moderator, self.owner, self.member):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(self.roster(self.group)).status_code, 403)
        self.client.force_login(self.unprotected_admin)
        self.assertRedirects(
            self.client.get(self.roster(self.group)), reverse("accounts:two_factor"),
            fetch_redirect_response=False,
        )
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.roster(self.direct)).status_code, 404)
        self.assertEqual(self.client.post(self.roster(self.group)).status_code, 405)
        self.assertFalse(PlatformAudit.objects.filter(action="view_community_members").exists())

    def test_roster_search_and_pagination(self):
        members = User.objects.bulk_create([User(username=f"searchuser{i:02}", email=f"search{i:02}@example.net") for i in range(43)])
        ChatParticipant.objects.bulk_create([ChatParticipant(chat=self.group, user=user) for user in members])
        self.client.force_login(self.admin)

        first = self.client.get(self.roster(self.group), {"q": "@searchuser"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context["rows"].paginator.count, 43)
        self.assertEqual(len(first.context["rows"]), 40)
        self.assertContains(first, "?page=2&amp;q=%40searchuser")
        second = self.client.get(self.roster(self.group), {"q": "@searchuser", "page": 2})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.context["rows"]), 3)
        self.assertContains(second, "@searchuser42")
        self.assertNotContains(second, "@searchuser00")

    def test_communities_panel_links_to_roster_and_requires_post_for_mode(self):
        self.client.force_login(self.admin)
        enter_route = reverse("messenger:community_admin_enter", args=[self.group.pk])
        for url in (
            reverse("administration:communities"),
            reverse("administration:community_detail", args=[self.group.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, f'href="{self.roster(self.group)}"')
                self.assertContains(response, f'method="post" action="{enter_route}"')
                self.assertContains(response, "Открыть в режиме администратора")
                self.assertContains(response, 'name="csrfmiddlewaretoken"')
                self.assertContains(response, f'name="account_id" value="{self.admin.pk}"')
                self.assertContains(response, 'name="reason" maxlength="300" autocomplete="off"')
