import json

from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.messenger.models import Chat, ChatMemberModeration, ChatParticipant, Contact

from .comrades import (
    accepted_comrade_ids,
    are_comrades,
    change_comradeship,
    comrade_permissions,
    may_request_comradeship,
    update_comrade_permissions,
)
from .models import Comradeship, User
from .privacy import privacy_allows, set_privacy_rule


AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


class ComradesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice, cls.bob, cls.peer = [
            User.objects.create_user(username, f"{username}@example.net", "Sg-1945-Strong")
            for username in ("comrade_alice", "comrade_bob", "comrade_peer")
        ]

    def setUp(self):
        cache.clear()
        self.client.force_login(self.alice)
        self.other = Client()
        self.other.force_login(self.bob)

    def perform(self, action, target, client=None, **data):
        return (client or self.client).post(
            reverse(f"messenger:{action}", args=[target.username]), data, **AJAX
        )

    def assert_reciprocal(self, one, two):
        self.assertIn(two.pk, accepted_comrade_ids(one))
        self.assertIn(one.pk, accepted_comrade_ids(two))
        self.assertTrue(are_comrades(one, two))

    def test_request_does_not_grant_privacy_until_recipient_accepts(self):
        set_privacy_rule(self.bob, "messages", "contacts")
        request = self.perform("add_contact", self.bob)
        self.assertEqual(request.json()["comrade_state"], "outgoing")
        self.assertFalse(privacy_allows(self.bob, self.alice, "messages"))
        self.assertEqual(self.perform("accept_comrade", self.bob).status_code, 400)
        self.assertEqual(self.perform("add_contact", self.alice, self.other).status_code, 400)
        self.assertEqual(Comradeship.objects.count(), 1)
        self.assertEqual(self.perform("accept_comrade", self.alice, self.other).json()["comrade_state"], "accepted")
        self.assert_reciprocal(self.alice, self.bob)
        self.assertTrue(privacy_allows(self.bob, self.alice, "messages"))
        self.assertEqual(self.perform("remove_contact", self.alice, self.other).json()["comrade_state"], "none")
        self.assertFalse(are_comrades(self.alice, self.bob))

    def test_decline_and_cancel_are_directional(self):
        self.perform("add_contact", self.bob)
        self.assertEqual(self.perform("decline_comrade", self.bob).status_code, 400)
        self.assertEqual(self.perform("cancel_comrade", self.alice, self.other).status_code, 400)
        self.assertEqual(self.perform("decline_comrade", self.alice, self.other).status_code, 200)
        self.perform("add_contact", self.bob)
        self.assertEqual(self.perform("cancel_comrade", self.bob).status_code, 200)
        self.assertEqual(self.perform("accept_comrade", self.alice, self.other).status_code, 400)
        self.assertFalse(Comradeship.objects.exists())

    def test_legacy_contacts_never_grant_accepted_permissions(self):
        Contact.objects.create(owner=self.bob, user=self.alice, alias="Старый контакт")
        Contact.objects.create(owner=self.alice, user=self.bob)
        set_privacy_rule(self.bob, "birthday", "contacts")
        self.assertFalse(are_comrades(self.bob, self.alice))
        self.assertFalse(privacy_allows(self.bob, self.alice, "birthday"))
        page = self.other.get(reverse("messenger:contacts"))
        self.assertNotContains(page, "Старый контакт")

    def test_block_clears_requests_and_prevents_sender_retry(self):
        self.perform("add_contact", self.bob)
        settings = reverse("accounts:settings")
        result = self.other.post(settings, {"action": "block", "username": self.alice.username}, **AJAX)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(Comradeship.objects.exists())
        self.assertEqual(self.perform("add_contact", self.bob).status_code, 400)
        self.other.post(settings, {"action": "unblock", "username": self.alice.username}, **AJAX)
        self.assertEqual(self.perform("accept_comrade", self.alice, self.other).status_code, 400)

    def test_request_groups_and_channels_are_independent_and_require_active_membership(self):
        options = dict.fromkeys(comrade_permissions(self.bob), False)
        options["shared_groups"] = True
        update_comrade_permissions(self.bob, options)
        self.assertFalse(may_request_comradeship(self.alice, self.bob))
        group = Chat.objects.create(type=Chat.Type.GROUP, title="Shared group")
        channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Shared channel")
        for chat in (group, channel):
            ChatParticipant.objects.create(chat=chat, user=self.alice)
            ChatParticipant.objects.create(chat=chat, user=self.bob, is_hidden=chat == group)
        self.assertFalse(may_request_comradeship(self.alice, self.bob))
        ChatParticipant.objects.filter(chat=group, user=self.bob).update(is_hidden=False)
        self.assertTrue(may_request_comradeship(self.alice, self.bob))
        ChatMemberModeration.objects.create(chat=group, user=self.alice, banned=True)
        self.assertFalse(may_request_comradeship(self.alice, self.bob))
        ChatMemberModeration.objects.filter(chat=group).update(expires_at=timezone.now())
        self.assertTrue(may_request_comradeship(self.alice, self.bob))
        options.update(shared_groups=False, shared_channels=True)
        update_comrade_permissions(self.bob, options)
        self.assertTrue(may_request_comradeship(self.alice, self.bob))

    def test_pending_is_not_a_mutual_comrade(self):
        change_comradeship(self.peer, self.bob, "request")
        change_comradeship(self.bob, self.peer, "accept")
        change_comradeship(self.peer, self.alice, "request")
        update_comrade_permissions(self.bob, {
            "everyone": False, "mutual_comrades": True, "shared_groups": False, "shared_channels": False,
        })
        self.assertEqual(self.perform("add_contact", self.bob).status_code, 400)
        change_comradeship(self.alice, self.peer, "accept")
        self.assertEqual(self.perform("add_contact", self.bob).status_code, 200)

    def test_permission_save_enforces_active_account_and_json_boolean_shape(self):
        url = reverse("accounts:settings")
        values = dict.fromkeys(comrade_permissions(self.bob), False)
        payload = {"action": "comrade_permissions", "account_id": self.bob.pk, "permissions": json.dumps(values)}
        self.assertEqual(self.client.post(url, payload, **AJAX).status_code, 409)
        self.assertEqual(self.other.post(url, dict(payload, permissions='{"everyone": "false"}'), **AJAX).status_code, 400)
        self.assertEqual(self.other.post(url, payload, **AJAX).json()["comrade_permissions"], values)
        refreshed = self.other.get(url, {"action": "privacy_state"}, **AJAX).json()
        self.assertEqual(refreshed["comrade_permissions"], values)
        self.assertEqual(self.perform("add_contact", self.bob).status_code, 400)

    def test_request_mutations_are_post_with_csrf_and_stale_account_protection(self):
        url = reverse("messenger:add_contact", args=[self.bob.username])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.perform("add_contact", self.bob, account_id=self.bob.pk).status_code, 409)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.alice)
        self.assertEqual(csrf_client.post(url).status_code, 403)
        self.assertFalse(Comradeship.objects.exists())
