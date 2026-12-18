from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.comrades import change_comradeship
from apps.accounts.models import UserBlock
from apps.accounts.privacy import set_privacy_rule

from .models import Chat, ChatInviteLink, ChatMemberModeration, ChatParticipant, Message
from .services import get_or_create_direct_chat


class GroupAddEligibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(username="group_owner", email="group_owner@example.test")
        cls.peer = User.objects.create_user(username="group_peer", email="group_peer@example.test")
        cls.comrade = User.objects.create_user(username="group_comrade", email="group_comrade@example.test")
        cls.pending = User.objects.create_user(username="group_pending", email="group_pending@example.test")
        cls.stranger = User.objects.create_user(username="group_stranger", email="group_stranger@example.test")
        cls.blocked = User.objects.create_user(username="group_blocked", email="group_blocked@example.test")
        cls.banned = User.objects.create_user(username="group_banned", email="group_banned@example.test")
        cls.private = User.objects.create_user(username="group_private", email="group_private@example.test")
        cls.group = Chat.objects.create(type=Chat.Type.GROUP, title="Eligibility")
        ChatParticipant.objects.create(chat=cls.group, user=cls.owner, role=ChatParticipant.Role.OWNER)
        for target in (cls.comrade, cls.pending):
            change_comradeship(cls.owner, target, "request")
        change_comradeship(cls.comrade, cls.owner, "accept")
        for target in (cls.peer, cls.stranger, cls.blocked, cls.banned, cls.private):
            get_or_create_direct_chat(cls.owner, target)
        for target in (cls.peer, cls.blocked, cls.banned, cls.private):
            Message.objects.create(chat=get_or_create_direct_chat(cls.owner, target), sender=target, text="Private message")
        UserBlock.objects.create(blocker=cls.blocked, blocked=cls.owner)
        ChatMemberModeration.objects.create(chat=cls.group, user=cls.banned, banned=True)
        set_privacy_rule(cls.private, "invites", "nobody")

    def setUp(self):
        self.client.force_login(self.owner)

    def add(self, target, chat=None):
        return self.client.post(
            reverse("messenger:community_member_action", args=[(chat or self.group).pk]),
            {"action": "add", "username": target.username}, HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def candidates(self, chat=None, **data):
        response = self.client.get(
            reverse("messenger:community_member_candidates", args=[(chat or self.group).pk]), data,
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {row["id"] for row in response.json()["results"]}

    def create(self, title, *members):
        return self.client.post(reverse("messenger:create_community"), {
            "type": Chat.Type.GROUP,
            "title": title,
            "members": ",".join(member.username for member in members),
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_group_picker_and_action_use_same_eligibility(self):
        self.assertEqual(self.candidates(), {self.peer.pk, self.comrade.pk})
        self.assertEqual(self.candidates(q="@group_comrade"), {self.comrade.pk})
        for target in (self.pending, self.stranger, self.blocked, self.banned, self.private):
            with self.subTest(target=target.username):
                self.assertEqual(self.add(target).status_code, 403)
        for target in (self.comrade, self.peer):
            response = self.add(target)
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.candidates(), set())
        self.assertEqual(set(self.group.participants.values_list("pk", flat=True)),
                         {self.owner.pk, self.peer.pk, self.comrade.pk})

    def test_creation_picker_reloads_eligibility_and_checks_account(self):
        url = reverse("messenger:create_community")
        response = self.client.get(url, {"candidates": "1", "account_id": self.peer.pk})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("results", response.json())
        response = self.client.get(url, {"candidates": "1", "account_id": self.owner.pk})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual({row["username"] for row in response.json()["results"]},
                         {self.comrade.username, self.peer.username, self.banned.username})

        change_comradeship(self.pending, self.owner, "accept")
        response = self.client.get(url, {
            "candidates": "1", "account_id": self.owner.pk, "q": "@group_pending",
        })
        self.assertEqual([row["username"] for row in response.json()["results"]], [self.pending.username])

    def test_group_creation_rejects_mixed_ineligible_selection_without_creating(self):
        response = self.create("Denied selection", self.comrade, self.stranger)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("members", response.json()["errors"])
        self.assertFalse(Chat.objects.filter(title="Denied selection").exists())

        response = self.create("Allowed selection", self.comrade, self.peer)
        self.assertEqual(response.status_code, 200, response.content)
        chat = Chat.objects.get(pk=response.json()["chat_id"])
        self.assertEqual(set(chat.participants.values_list("pk", flat=True)),
                         {self.owner.pk, self.comrade.pk, self.peer.pk})

    def test_owner_only_group_can_still_invite_stranger_by_link(self):
        response = self.create("Invites only")
        self.assertEqual(response.status_code, 200, response.content)
        chat = Chat.objects.get(pk=response.json()["chat_id"])
        self.assertEqual(set(chat.participants.values_list("pk", flat=True)), {self.owner.pk})

        invite = ChatInviteLink.objects.create(chat=chat, creator=self.owner, token="eligible-via-link")
        self.client.force_login(self.stranger)
        response = self.client.post(reverse("messenger:join_invite", args=[invite.token]))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(chat.participants.filter(pk=self.stranger.pk).exists())

    def test_empty_draft_deleted_and_expired_dms_do_not_qualify(self):
        dm = get_or_create_direct_chat(self.owner, self.stranger)
        dm.memberships.filter(user=self.owner).update(draft_text="Unsent")
        Message.objects.create(chat=dm, sender=self.owner, is_deleted=True)
        Message.objects.create(
            chat=dm, sender=self.stranger, text="Expired",
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertNotIn(self.stranger.pk, self.candidates())
        self.assertEqual(self.add(self.stranger).status_code, 403)

    def test_channel_direct_add_keeps_existing_invite_rules(self):
        channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Eligibility channel")
        ChatParticipant.objects.create(chat=channel, user=self.owner, role=ChatParticipant.Role.OWNER)
        self.assertIn(self.stranger.pk, self.candidates(channel))
        self.assertNotIn(self.blocked.pk, self.candidates(channel))
        self.assertNotIn(self.private.pk, self.candidates(channel))
        self.assertEqual(self.add(self.stranger, chat=channel).status_code, 200)
