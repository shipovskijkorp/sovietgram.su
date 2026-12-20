from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pyotp

from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.accounts.two_factor import encrypt_secret
from apps.administration.models import PlatformAudit

from .models import ChannelPostView, Chat, ChatParticipant, Message, MessageAttachment, PinnedMessage
from .platform_community import MODE_PARAM, SESSION_KEY


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PlatformCommunityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def user(name, role="", *, tfa=False):
            return User.objects.create_user(
                name, f"{name}@example.net", "Password-1945!", platform_role=role,
                two_factor_secret=encrypt_secret(pyotp.random_base32()) if tfa else "",
            )
        cls.admin = user("inspector", User.PlatformRole.ADMIN, tfa=True)
        cls.platform_owner = user("platformowner", User.PlatformRole.OWNER, tfa=True)
        cls.moderator = user("moderator", User.PlatformRole.MODERATOR, tfa=True)
        cls.owner = user("originalowner")
        cls.member = user("member")
        cls.no_tfa = user("no2fa", User.PlatformRole.ADMIN)
        cls.group = Chat.objects.create(type=Chat.Type.GROUP, title="Private group", history_visible_to_new_members=False)
        cls.channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Private channel", signatures_enabled=True)
        cls.direct = Chat.objects.create(type=Chat.Type.PRIVATE, title="Private direct")
        for chat in (cls.group, cls.channel, cls.direct):
            ChatParticipant.objects.create(chat=chat, user=cls.owner, role=ChatParticipant.Role.OWNER)
            ChatParticipant.objects.create(chat=chat, user=cls.member)
        cls.message = Message.objects.create(chat=cls.group, sender=cls.owner, text="Retained admin-only fixture")
        cls.post = Message.objects.create(chat=cls.channel, sender=cls.owner, text="Private channel fixture")

    def path(self, name, chat=None, *args):
        return reverse(f"messenger:{name}", args=[(chat or self.group).pk, *args])

    def enter(self, chat=None, actor=None):
        actor = actor or self.admin
        self.client.force_login(actor)
        response = self.client.post(self.path("community_admin_enter", chat), {
            "reason": "Проверка жалобы", "account_id": actor.pk,
        })
        self.assertEqual(response.status_code, 302)
        marker = parse_qs(urlsplit(response.url).query)[MODE_PARAM][0]
        self.mode = {"HTTP_X_SG_PLATFORM_MODE": marker}
        self.marker = marker
        return response.url

    def test_enter_and_read_in_existing_chat_ui_without_joining(self):
        url = self.enter()
        self.assertEqual(self.client.get(self.path("chat")).status_code, 404)
        response = self.client.get(url)
        self.assertContains(response, self.message.text)
        self.assertContains(response, "Режим администратора платформы")
        self.assertTrue(response.context["can_post"])
        self.assertTrue(response.context["can_moderate_messages"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        self.assertEqual(self.client.get(self.path("community_profile"), **self.mode).json()["profile"]["viewer_role"], "owner")
        self.assertEqual(self.client.get(self.path("chat", self.channel), **self.mode).status_code, 404)
        self.assertEqual(self.client.get(self.path("chat", self.direct), **self.mode).status_code, 404)
        self.assertFalse(ChatParticipant.objects.filter(user=self.admin).exists())
        self.assertTrue(PlatformAudit.objects.filter(
            actor=self.admin, target_id=self.group.pk, action="community_access", reason="Проверка жалобы",
        ).exists())

    def test_grant_requires_platform_admin_two_factor_post_and_correct_account(self):
        for actor in (self.moderator, self.member, self.no_tfa):
            self.client.force_login(actor)
            self.assertEqual(self.client.post(self.path("community_admin_enter"), {
                "account_id": actor.pk, "reason": "Проверка",
            }).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.path("community_admin_enter")).status_code, 405)
        self.assertEqual(self.client.post(self.path("community_admin_enter"), {
            "account_id": self.admin.pk, "reason": "x" * 301,
        }).status_code, 400)
        self.assertEqual(self.client.post(self.path("community_admin_enter"), {
            "account_id": self.member.pk, "reason": "Проверка",
        }).status_code, 409)
        self.assertEqual(self.client.post(self.path("community_admin_enter", self.direct), {
            "account_id": self.admin.pk, "reason": "Проверка",
        }).status_code, 404)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_empty_reason_preserves_access_audit(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.path("community_admin_enter"), {
            "account_id": self.admin.pk,
        }).status_code, 302)
        self.assertTrue(PlatformAudit.objects.filter(
            actor=self.admin, target_id=self.group.pk, action="community_access", reason="",
        ).exists())

    def test_exit_expiry_role_revocation_and_account_change(self):
        url = self.enter(actor=self.platform_owner)
        self.assertEqual(self.client.get(url).status_code, 200)
        with patch("apps.messenger.platform_community.time", return_value=self.client.session[SESSION_KEY]["until"]):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.post(self.path("community_admin_leave"), {MODE_PARAM: self.marker})
        self.assertEqual(self.client.get(url).status_code, 403)
        url = self.enter()
        User.objects.filter(pk=self.admin.pk).update(platform_role=User.PlatformRole.MODERATOR)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.platform_owner)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_owner_actions_have_real_actor_and_are_scoped(self):
        self.enter(self.channel)
        send = self.path("send_message", self.channel)
        response = self.client.post(send, {"text": "Test announcement"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest", **self.mode)
        self.assertEqual(response.status_code, 200, response.content)
        sent = Message.objects.get(chat=self.channel, text="Test announcement")
        self.assertEqual(sent.sender_id, self.admin.pk)
        self.assertEqual(sent.signature_name, self.admin.display_name)
        self.assertEqual(self.client.post(self.path("pin_message", self.channel, self.post.pk), **self.mode).status_code, 200)
        self.assertTrue(PinnedMessage.objects.filter(message=self.post, pinned_by=self.admin).exists())
        self.assertEqual(self.client.post(self.path("community_settings", self.channel), {
            "section": "signatures",
        }, **self.mode).status_code, 200)
        self.channel.refresh_from_db()
        self.assertFalse(self.channel.signatures_enabled)
        self.assertEqual(self.client.post(self.path("delete_message", self.channel, self.message.pk), {
            "scope": "everyone",
        }, **self.mode).status_code, 404)
        self.assertFalse(ChatParticipant.objects.filter(user=self.admin).exists())
        self.assertTrue(PlatformAudit.objects.filter(
            actor=self.admin, target_id=self.channel.pk, action="send_message",
        ).exists())

    def test_attachments_remain_confined_to_chat_and_respect_copy_protection(self):
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            def file(message):
                return MessageAttachment.objects.create(
                    message=message, kind=MessageAttachment.Kind.FILE, original_name="note.txt",
                    mime_type="text/plain", size=7, file=ContentFile(b"fixture", name="note.txt"),
                )
            attachment = file(self.message)
            foreign = file(self.post)
            url = self.enter()
            own_link = reverse("messenger:download_attachment", args=[attachment.pk])
            self.assertContains(self.client.get(url), f"{own_link}?{MODE_PARAM}=")
            response = self.client.get(own_link, **self.mode)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"fixture")
            self.assertEqual(self.client.get(
                reverse("messenger:download_attachment", args=[foreign.pk]), **self.mode,
            ).status_code, 404)
            Chat.objects.filter(pk=self.group.pk).update(protect_content=True)
            self.assertEqual(self.client.get(own_link, **self.mode).status_code, 403)

    def test_channel_views_are_displayed_without_registering_admin_view(self):
        ChannelPostView.objects.create(post=self.post, user=self.member)
        self.enter(self.channel)
        response = self.client.post(self.path("channel_post_views", self.channel), {
            "ids": str(self.post.pk), "account_id": self.admin.pk,
        }, **self.mode)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["counts"], {str(self.post.pk): 1})
        self.assertFalse(ChannelPostView.objects.filter(user=self.admin).exists())

    def test_enter_requires_csrf_even_for_authorized_admin(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.path("community_admin_enter"), {
            "account_id": self.admin.pk, "reason": "Проверка жалобы",
        }).status_code, 403)
        self.assertFalse(PlatformAudit.objects.filter(actor=self.admin).exists())

    def test_owner_transfer_does_not_change_actor_membership_and_delete_is_audited(self):
        self.enter()
        response = self.client.post(self.path("community_member_action"), {
            "action": "transfer_owner", "username": self.member.username,
        }, **self.mode)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(ChatParticipant.objects.get(chat=self.group, user=self.owner).role, ChatParticipant.Role.ADMIN)
        self.assertEqual(ChatParticipant.objects.get(chat=self.group, user=self.member).role, ChatParticipant.Role.OWNER)
        self.assertFalse(ChatParticipant.objects.filter(user=self.admin).exists())
        response = self.client.post(self.path("community_profile_action"), {"action": "delete"}, **self.mode)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Chat.objects.filter(pk=self.group.pk).exists())
        self.assertTrue(PlatformAudit.objects.filter(
            actor=self.admin, target_id=self.group.pk, action="community_profile_action",
        ).exists())

    def test_scope_keeps_existing_membership_personal_state_and_blocks_bulk_copy(self):
        actor_member = ChatParticipant.objects.create(chat=self.group, user=self.admin, draft_text="Keep my draft")
        self.enter()
        self.assertEqual(self.client.post(self.path("read_messages"), {
            "message_id": self.message.pk,
        }, **self.mode).status_code, 200)
        self.assertEqual(self.client.post(self.path("save_draft"), {"text": "Do not replace"}, **self.mode).status_code, 200)
        self.assertEqual(self.client.post(self.path("chat_action"), {"action": "archive"}, **self.mode).status_code, 403)
        self.assertEqual(self.client.get(self.path("export_chat_history"), **self.mode).status_code, 403)
        self.assertEqual(self.client.post(self.path("forward_message", self.group, self.message.pk), {
            "target_chat_id": "saved",
        }, **self.mode).status_code, 403)
        actor_member.refresh_from_db()
        self.assertEqual(actor_member.draft_text, "Keep my draft")
        self.assertEqual(actor_member.read_through_id, 0)
        self.assertFalse(actor_member.is_archived)
        normal = self.client.get(self.path("community_profile")).json()
        self.assertFalse(normal["profile"]["can_manage"])
