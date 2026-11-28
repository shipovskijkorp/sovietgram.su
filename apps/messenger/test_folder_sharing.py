from datetime import timedelta

from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from .models import Chat, ChatFolder, ChatMemberModeration, ChatParticipant, CommunityMembershipEvent, Message
from .services import get_or_create_direct_chat


class FolderSharingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner=User.objects.create_user("shareowner","shareowner@example.test","Test-pass-1945!")
        cls.peer=User.objects.create_user("sharepeer","sharepeer@example.test","Test-pass-1945!")
        cls.group=Chat.objects.create(type=Chat.Type.GROUP,title="Public group",username="shared_group",
                                      history_visible_to_new_members=False)
        cls.channel=Chat.objects.create(type=Chat.Type.CHANNEL,title="Public channel",username="shared_channel")
        cls.private=Chat.objects.create(type=Chat.Type.GROUP,title="Private community")
        cls.other=Chat.objects.create(type=Chat.Type.CHANNEL,title="Excluded channel",username="other_channel")
        for chat in (cls.group,cls.channel,cls.private,cls.other):
            ChatParticipant.objects.create(chat=chat,user=cls.owner,role="owner")
        cls.direct=get_or_create_direct_chat(cls.owner,cls.peer)
        cls.folder=ChatFolder.objects.create(owner=cls.owner,name="Shared",included_chat_ids=[
            cls.group.pk,cls.channel.pk,cls.private.pk,cls.direct.pk],excluded_chat_ids=[cls.other.pk],
            exclude_muted=True,pinned_chat_ids=[cls.group.pk])

    def setUp(self):
        cache.clear()
        self.client.force_login(self.owner)
        self.other_client=Client()
        self.other_client.force_login(self.peer)
        self.manage=reverse("messenger:folder_share_manage",args=[self.folder.pk])

    def publish(self, ids, **kwargs):
        self.folder.refresh_from_db()
        return self.client.post(self.manage,{"account_id":self.owner.pk,"revision":self.folder.revision,
            "action":"publish","chat_ids":ids,**kwargs})

    def shared_url(self):
        self.folder.refresh_from_db()
        return reverse("messenger:shared_folder",args=[self.folder.share_token])

    def import_folder(self, url, ids, **kwargs):
        return self.other_client.post(url,{"account_id":self.peer.pk,"action":"import","chat_ids":ids,**kwargs})

    def test_share_only_public_and_import_explicit_snapshot(self):
        page=self.client.get(self.manage)
        self.assertContains(page,"Public group")
        self.assertContains(page,"Public channel")
        self.assertNotContains(page,"Private community")
        self.assertNotContains(page,"Excluded channel")
        for chat in (self.private,self.direct,self.other):
            self.assertEqual(self.publish([chat.pk]).status_code,400)
        self.assertEqual(self.publish([self.group.pk,self.channel.pk]).status_code,302)
        url=self.shared_url()
        self.assertEqual(self.other_client.get(self.manage).status_code,404)
        self.assertEqual(Client().get(url).status_code,302)
        preview=self.other_client.get(url)
        self.assertContains(preview,"Public group")
        self.assertContains(preview,"Public channel")
        self.assertNotContains(preview,"Private community")
        self.assertIn("no-store",preview["Cache-Control"])
        self.assertEqual(preview["Referrer-Policy"],"no-referrer")
        self.assertFalse(ChatParticipant.objects.filter(chat=self.group,user=self.peer).exists())
        self.assertEqual(self.import_folder(url,[self.private.pk]).status_code,409)
        self.assertEqual(self.import_folder(url,[self.group.pk],account_id=self.owner.pk).status_code,409)
        # Importing must not grant access to older history.
        post=Message.objects.create(chat=self.group,sender=self.owner,text="Before joining")
        Message.objects.filter(pk=post.pk).update(created_at=timezone.now()-timedelta(days=1))
        post.refresh_from_db()
        ChatFolder.objects.create(owner=self.peer,name="Shared")
        for _ in range(2):
            response=self.import_folder(url,[self.group.pk])
            self.assertEqual(response.status_code,302,response.content)
        folder=ChatFolder.objects.get(owner=self.peer,imported_source_id=self.folder.pk)
        self.assertEqual(folder.name,"Shared (2)")
        self.assertEqual(folder.included_chat_ids,[self.group.pk])
        self.assertEqual(folder.pinned_chat_ids,[])
        self.assertEqual(folder.excluded_chat_ids,[])
        self.assertFalse(folder.exclude_muted)
        self.assertIsNone(folder.share_token)
        self.assertEqual(ChatFolder.objects.filter(owner=self.peer).count(),2)
        member=ChatParticipant.objects.get(chat=self.group,user=self.peer)
        self.assertFalse(member.can_see_pre_join_history)
        self.assertGreater(member.joined_at,post.created_at)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.channel,user=self.peer).exists())
        self.assertEqual(CommunityMembershipEvent.objects.filter(chat=self.group,source="folder").count(),1)

    def test_revoke_rotate_update_preserve_local_copy(self):
        self.assertEqual(self.publish([self.group.pk]).status_code,302)
        old_url=self.shared_url()
        self.assertEqual(self.import_folder(old_url,[self.group.pk]).status_code,302)
        folder=ChatFolder.objects.get(owner=self.peer,imported_source_id=self.folder.pk)
        folder.name="My custom folder"
        folder.categories=["contacts"]
        folder.exclude_read=True
        folder.pinned_chat_ids=[self.group.pk]
        folder.excluded_chat_ids=[self.channel.pk]
        folder.save()
        self.assertEqual(self.publish([self.channel.pk]).status_code,302)
        url=self.shared_url()
        self.assertNotEqual(old_url,url)
        self.assertEqual(self.other_client.get(old_url).status_code,404)
        self.assertContains(self.other_client.get(url),"Добавить выбранные сообщества")
        response=self.import_folder(url,[self.channel.pk],action="update")
        self.assertEqual(response.status_code,302,response.content)
        folder.refresh_from_db()
        self.assertEqual(folder.included_chat_ids,[self.group.pk,self.channel.pk])
        self.assertEqual(folder.excluded_chat_ids,[])
        self.assertEqual(folder.name,"My custom folder")
        self.assertTrue(folder.exclude_read)
        self.assertEqual(folder.categories,["contacts"])
        self.assertEqual(folder.pinned_chat_ids,[self.group.pk])
        self.folder.refresh_from_db()
        response=self.client.post(self.manage,{"account_id":self.owner.pk,"action":"revoke","revision":self.folder.revision})
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.other_client.get(url).status_code,404)
        self.assertTrue(ChatFolder.objects.filter(pk=folder.pk).exists())
        self.assertEqual(ChatParticipant.objects.filter(user=self.peer,chat__in=[self.group,self.channel]).count(),2)
        folder.delete()
        self.assertEqual(ChatParticipant.objects.filter(user=self.peer,chat__in=[self.group,self.channel]).count(),2)

    def test_live_visibility_rechecks_bans_and_invalid_requests(self):
        self.assertEqual(self.publish([self.group.pk,self.channel.pk]).status_code,302)
        url=self.shared_url()
        self.group.username=None
        self.group.save(update_fields=["username"])
        self.assertNotContains(self.other_client.get(url),"Public group")
        self.assertEqual(self.import_folder(url,[self.group.pk,self.channel.pk]).status_code,409)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.channel,user=self.peer).exists())
        ChatMemberModeration.objects.create(chat=self.channel,user=self.peer,banned=True)
        self.assertNotContains(self.other_client.get(url),"Public channel")
        self.assertEqual(self.import_folder(url,[self.channel.pk]).status_code,409)
        self.assertEqual(self.publish([self.channel.pk],revision=0).status_code,409)
        self.assertEqual(self.publish([self.channel.pk,self.channel.pk]).status_code,400)
        self.assertEqual(self.import_folder(url,[]).status_code,400)
        User.objects.filter(pk=self.owner.pk).update(platform_suspended_at=timezone.now())
        self.assertEqual(self.other_client.get(url).status_code,404)

    def test_existing_membership_and_folder_limit(self):
        member=ChatParticipant.objects.create(chat=self.group,user=self.peer,role="admin",
            is_archived=True,can_see_pre_join_history=True)
        self.assertEqual(self.publish([self.group.pk,self.channel.pk]).status_code,302)
        url=self.shared_url()
        for i in range(20):
            ChatFolder.objects.create(owner=self.peer,name=f"Folder {i}",position=i)
        self.assertEqual(self.import_folder(url,[self.group.pk,self.channel.pk]).status_code,400)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.channel,user=self.peer).exists())
        ChatFolder.objects.filter(owner=self.peer,name="Folder 0").delete()
        self.assertEqual(self.import_folder(url,[self.group.pk]).status_code,302)
        member.refresh_from_db()
        self.assertEqual(member.role,"admin")
        self.assertTrue(member.is_archived)
        self.assertTrue(member.can_see_pre_join_history)
        self.assertFalse(CommunityMembershipEvent.objects.filter(chat=self.group,source="folder").exists())

    def test_source_leaving_hides_chat_and_delete_revokes_link(self):
        self.assertEqual(self.publish([self.group.pk,self.channel.pk]).status_code,302)
        url=self.shared_url()
        ChatParticipant.objects.filter(chat=self.group,user=self.owner).update(is_hidden=True)
        self.assertNotContains(self.other_client.get(url),"Public group")
        self.assertEqual(self.import_folder(url,[self.group.pk]).status_code,409)
        self.folder.delete()
        self.assertEqual(self.other_client.get(url).status_code,404)
