from urllib.parse import unquote, urlsplit

import pyotp
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.accounts.identity import OLD, reserve
from apps.accounts.models import User, UserBlock
from apps.accounts.two_factor import encrypt_secret

from .chat_links import chat_url
from .models import Chat, ChatParticipant, Message
from .services import get_or_create_direct_chat


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def person(username, **extra):
            return User.objects.create_user(username, f"{username}@example.net", "Password-1945!", **extra)

        cls.owner = person("owner")
        cls.peer = person("shipovskijkorp")
        cls.stranger = person("stranger")
        cls.direct = get_or_create_direct_chat(cls.owner, cls.peer)
        cls.group = Chat.objects.create(type=Chat.Type.GROUP, username="10a_2_shcola", title="Школьная группа")
        cls.channel = Chat.objects.create(type=Chat.Type.CHANNEL, username="steam_free", title="Steam Free")
        cls.private = Chat.objects.create(type=Chat.Type.GROUP, title="Закрытая группа")
        for chat in (cls.group, cls.channel, cls.private):
            ChatParticipant.objects.create(chat=chat, user=cls.owner, role="owner")
        cls.private_line = Message.objects.create(chat=cls.direct, sender=cls.peer, text="Личное сообщение")
        cls.channel_line = Message.objects.create(chat=cls.channel, sender=cls.owner, text="Пост канала")

    def test_sidebar_search_and_conversation_use_readable_links(self):
        self.client.force_login(self.owner)
        home = self.client.get(reverse("messenger:home"))
        for path in ("/chat/shipovskijkorp", "/group/10a_2_shcola", "/channel/steam_free"):
            with self.subTest(path=path):
                self.assertContains(home, f'href="{path}"')
                self.assertContains(self.client.get(path), f'data-chat-url="{path}"')
        self.assertContains(self.client.get("/group/10A_2_shcola"), "Школьная группа")
        self.assertContains(home, f'href="{chat_url(self.private, self.owner)}"')
        self.assertContains(self.client.get(reverse("messenger:chat", args=[self.direct.pk]),
                                          {"message": self.private_line.pk}), "Личное сообщение")
        result = self.client.get(reverse("messenger:global_search"), {"q": "Личное сообщение"}).json()
        self.assertTrue(any(row["url"] == f"/chat/shipovskijkorp?message={self.private_line.pk}#message-{self.private_line.pk}"
                            for row in result["messages"]))
        self.client.force_login(self.peer)
        self.assertContains(self.client.get("/chat/owner"), "Личное сообщение")
        self.assertContains(self.client.get("/chat/shipovskijkorp", {"message": self.private_line.pk}), "Личное сообщение")

    def test_new_direct_address_does_not_create_or_leak_someone_elses_chat(self):
        self.assertEqual(self.client.get("/chat/shipovskijkorp").status_code, 302)
        self.client.force_login(self.stranger)
        before = Chat.objects.filter(type=Chat.Type.PRIVATE).count()
        page = self.client.get("/chat/shipovskijkorp")
        self.assertContains(page, "Начать переписку")
        self.assertNotContains(page, "Личное сообщение")
        self.assertEqual(Chat.objects.filter(type=Chat.Type.PRIVATE).count(), before)
        self.assertEqual(self.client.get(reverse("messenger:chat", args=[self.direct.pk])).status_code, 404)
        start = reverse("messenger:start_chat", args=[self.peer.username])
        joined = self.client.post(start, {"account_id": self.stranger.pk})
        self.assertRedirects(joined, "/chat/shipovskijkorp")
        self.assertEqual(Chat.objects.filter(type=Chat.Type.PRIVATE).count(), before + 1)
        self.assertNotContains(self.client.get("/chat/shipovskijkorp"), "Личное сообщение")

    def test_blocked_and_retired_ids_do_not_open_new_direct_chats(self):
        UserBlock.objects.create(blocker=self.peer, blocked=self.stranger)
        reserve(self.peer, "retired_address", OLD)
        self.client.force_login(self.stranger)
        self.assertNotContains(self.client.get("/chat/shipovskijkorp"), "Начать переписку")
        self.assertEqual(self.client.get("/chat/retired_address").status_code, 404)
        self.assertEqual(self.client.get("/chat/shipovskijkorp", {"platform_mode": "wrong"}).status_code, 404)

    def test_collective_preview_requires_post_to_join_and_preserves_message_focus(self):
        self.client.force_login(self.stranger)
        page = self.client.get("/channel/steam_free", {"message": self.channel_line.pk})
        self.assertContains(page, "Подписаться")
        self.assertNotContains(page, "Пост канала")
        self.assertFalse(ChatParticipant.objects.filter(chat=self.channel, user=self.stranger).exists())
        self.assertEqual(self.client.get("/group/steam_free").status_code, 404)
        self.assertEqual(self.client.get("/channel/10a_2_shcola").status_code, 404)
        self.assertEqual(self.client.get(f"/chat/{self.private.pk}/").status_code, 404)
        join = self.client.post(reverse("messenger:join_public_chat", args=["steam_free"]), {
            "account_id": self.stranger.pk, "message": self.channel_line.pk,
        })
        self.assertRedirects(join, f"/channel/steam_free?message={self.channel_line.pk}#message-{self.channel_line.pk}")
        self.assertContains(self.client.get("/channel/steam_free"), "Пост канала")

    def test_internal_group_links_are_readable_but_member_only(self):
        path = chat_url(self.private, self.owner)
        self.assertEqual(unquote(path), "/group/закрытая-группа")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(path), "Закрытая группа")
        self.assertEqual(self.client.get(f"{path}~{self.private.pk}").status_code, 404)
        self.assertContains(self.client.get(f"/chat/{self.private.pk}/"), f'data-chat-url="{path}"')
        Chat.objects.filter(pk=self.private.pk).update(title="Новое название")
        self.assertContains(self.client.get(path), "Новое название")
        self.assertEqual(self.client.get(path.replace("/group/", "/channel/")).status_code, 404)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.private, user=self.stranger).exists())

    def test_duplicate_titles_and_public_handles_keep_distinct_clean_addresses(self):
        same_title = Chat.objects.create(type=Chat.Type.GROUP, title=self.private.title)
        reserved = Chat.objects.create(type=Chat.Type.GROUP, title=self.group.username)
        self.client.force_login(self.owner)
        for group in (same_title, reserved):
            ChatParticipant.objects.create(chat=group, user=self.owner, role="owner")
            path = chat_url(group, self.owner)
            self.assertNotIn("~", path)
            self.assertNotIn(path, {chat_url(self.group, self.owner), chat_url(self.private, self.owner)})
            self.assertContains(self.client.get(path), f'data-chat-id="{group.pk}"')
        response = self.client.post(reverse("messenger:create_community"), {
            "type": Chat.Type.GROUP, "title": "Новая группа", "username": "closed_group",
            "members": self.peer.username, "visibility": "public",
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["redirect_url"], "/group/closed_group")
        Chat.objects.create(type=Chat.Type.GROUP, title="PrivateHandle")
        blocked = self.client.post(reverse("messenger:create_community"), {
            "type": Chat.Type.GROUP, "title": "Ещё группа", "username": "privatehandle",
            "members": self.peer.username, "visibility": "public",
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(blocked.status_code, 400)

    def test_self_address_opens_only_own_saved_messages_and_keeps_old_link(self):
        self.client.force_login(self.peer)
        address = f"/chat/{self.peer.username}"
        response = self.client.get(address)
        self.assertContains(response, f'data-chat-url="{address}"')
        saved = Chat.objects.get(direct_key=f"self:{self.peer.pk}")
        note = Message.objects.create(chat=saved, sender=self.peer, text="Заметка только для себя")
        focused = f"{address}?message={note.pk}"
        self.assertContains(self.client.get(focused), note.text)
        self.assertRedirects(self.client.get(reverse("messenger:saved_messages"), {"message": note.pk}), focused)
        self.assertContains(self.client.get(f"/chat/{saved.pk}/"), f'data-chat-url="{address}"')
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(focused), note.text)

    def test_numeric_username_does_not_shadow_the_old_numeric_route(self):
        digits = str(self.direct.pk)
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(f"/chat/{digits}"), f"/chat/{digits}/")
        User.objects.create_user(digits, "numeric@example.net", "Password-1945!")
        self.assertContains(self.client.get(f"/chat/{digits}/"), "Личное сообщение")
        self.assertContains(self.client.get(f"/chat/{digits}"), "Начать переписку")
        self.assertEqual(chat_url(self.direct, self.owner), "/chat/shipovskijkorp")

    def test_platform_inspector_can_open_public_address_only_for_authorized_chat(self):
        admin = User.objects.create_user(
            "inspector", "inspector@example.net", "Password-1945!", platform_role=User.PlatformRole.ADMIN,
            two_factor_secret=encrypt_secret(pyotp.random_base32()),
        )
        self.client.force_login(admin)
        response = self.client.post(reverse("messenger:community_admin_enter", args=[self.channel.pk]), {
            "account_id": admin.pk, "reason": "Проверка ссылки",
        })
        url = urlsplit(response.url)
        self.assertEqual(url.path, "/channel/steam_free")
        opened = self.client.get(response.url)
        self.assertContains(opened, "Пост канала")
        self.assertContains(opened, "data-platform-community")
        self.assertFalse(ChatParticipant.objects.filter(user=admin, chat=self.channel).exists())
        self.assertEqual(self.client.get(f"/group/10a_2_shcola?{url.query}").status_code, 404)
        self.assertNotContains(self.client.get("/channel/steam_free"), "Пост канала")

    def test_join_cannot_turn_preview_into_cross_account_or_get_mutation(self):
        self.client.force_login(self.stranger)
        join = reverse("messenger:join_public_chat", args=[self.group.username])
        self.assertEqual(self.client.get(join).status_code, 405)
        self.assertEqual(self.client.post(join, {"account_id": self.owner.pk}).status_code, 409)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.group, user=self.stranger).exists())
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.stranger)
        self.assertEqual(csrf.post(join).status_code, 403)
