import os
import re
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest import skipUnless
from uuid import uuid4

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from .folder_sharing import folder_leave_options, folders_with_pending_updates
from .models import (Chat, ChatFolder, ChatFolderShareLink, ChatFolderShareSubscription, ChatMemberModeration,
                     ChatParticipant, CommunityMembershipEvent, Message)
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
            ChatParticipant.objects.create(chat=chat,user=cls.owner,role="member" if chat == cls.private else "owner")
        cls.direct=get_or_create_direct_chat(cls.owner,cls.peer)
        cls.folder=ChatFolder.objects.create(owner=cls.owner,name="Shared",included_chat_ids=[
            cls.group.pk,cls.channel.pk,cls.private.pk,cls.direct.pk],pinned_chat_ids=[cls.group.pk])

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

    def shared_url(self, link=None):
        link = link or self.folder.share_links.last()
        return reverse("messenger:shared_folder", args=[link.token])

    def manage_link(self, link, action, ids=(), **kwargs):
        self.folder.refresh_from_db()
        return self.client.post(self.manage, {"account_id": self.owner.pk, "revision": self.folder.revision,
            "link_id": link.pk, "action": action, "chat_ids": ids, **kwargs})

    def updates_url(self, folder):
        return reverse("messenger:folder_share_updates", args=[folder.pk])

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
        self.assertEqual(preview["Referrer-Policy"],"same-origin")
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

    def test_multiple_links_independent_edit_and_revoke_preserve_local_copy(self):
        self.assertEqual(self.publish([self.group.pk]).status_code,302)
        first=self.folder.share_links.last()
        old_url=self.shared_url(first)
        self.assertEqual(self.import_folder(old_url,[self.group.pk]).status_code,302)
        folder=ChatFolder.objects.get(owner=self.peer,imported_source_id=self.folder.pk)
        folder.name="My custom folder"
        folder.categories=["contacts"]
        folder.exclude_read=True
        folder.pinned_chat_ids=[self.group.pk]
        folder.excluded_chat_ids=[self.channel.pk]
        folder.save()
        self.assertEqual(self.publish([self.channel.pk], name="Admin-only label").status_code,302)
        link = self.folder.share_links.last()
        url=self.shared_url(link)
        self.assertNotEqual(old_url,url)
        self.assertEqual(self.other_client.get(old_url).status_code,200)
        self.assertContains(self.other_client.get(url),"Добавить выбранные чаты")
        self.assertNotContains(self.other_client.get(url), "Admin-only label")
        self.assertContains(self.client.get(self.manage), "Admin-only label")
        self.assertContains(self.client.get(f"{self.manage}?link={link.pk}"), "QR-код")
        self.assertContains(self.client.get(f"{self.manage}?link={link.pk}&qr=1"), "data:image/png;base64,")
        response=self.import_folder(url,[self.channel.pk],action="update")
        self.assertEqual(response.status_code,302,response.content)
        folder.refresh_from_db()
        self.assertEqual(folder.included_chat_ids,[self.group.pk,self.channel.pk])
        self.assertEqual(folder.excluded_chat_ids,[])
        self.assertEqual(folder.name,"My custom folder")
        self.assertTrue(folder.exclude_read)
        self.assertEqual(folder.categories,["contacts"])
        self.assertEqual(folder.pinned_chat_ids,[self.group.pk])
        self.assertEqual(self.manage_link(link, "edit", [self.channel.pk, self.group.pk], name="Editors").status_code, 302)
        link.refresh_from_db()
        self.assertEqual(link.name, "Editors")
        self.assertEqual(self.shared_url(link), url)
        response=self.manage_link(link, "revoke")
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.other_client.get(url).status_code,404)
        self.assertEqual(self.other_client.get(old_url).status_code,200)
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

    def test_dialog_fragment_preserves_csrf_and_account_scope(self):
        headers = {"X-Folder-Share-Dialog": "1", "X-Folder-Share-Account": str(self.owner.pk)}
        fragment = self.client.get(self.manage, headers=headers)
        self.assertContains(fragment, "csrfmiddlewaretoken")
        self.assertNotContains(fragment, "<!doctype")
        self.assertEqual(fragment["X-Folder-Share-Dialog"], "fragment")
        self.assertEqual(self.client.get(self.manage, headers={**headers, "X-Folder-Share-Account": str(self.peer.pk)}).status_code, 404)
        self.assertEqual(self.other_client.get(self.manage, headers=headers).status_code, 404)
        self.assertNotIn("X-Folder-Share-Dialog", self.client.get(self.manage).headers)

    def test_filter_rules_and_unrelated_link_mutation_rejected(self):
        for config in ({"categories": ["groups"]}, {"exclude_muted": True}, {"exclude_read": True},
                       {"exclude_archived": True}, {"excluded_chat_ids": [self.other.pk]}):
            with self.subTest(config=config):
                ChatFolder.objects.filter(pk=self.folder.pk).update(**config)
                self.assertEqual(self.publish([self.group.pk]).status_code, 400)
                ChatFolder.objects.filter(pk=self.folder.pk).update(**{key: [] if isinstance(val, list) else False
                                                                       for key, val in config.items()})
        unrelated = ChatFolder.objects.create(owner=self.owner, name="Unrelated")
        link = unrelated.share_links.create(name="Secret", chat_ids=[self.group.pk])
        self.assertEqual(self.client.get(f"{self.manage}?link={link.pk}").status_code, 404)
        self.assertEqual(self.manage_link(link, "revoke").status_code, 404)
        self.assertTrue(ChatFolderShareLink.objects.filter(pk=link.pk).exists())

    def test_private_chat_requires_live_invite_right_and_explicit_private_grant(self):
        member = ChatParticipant.objects.get(chat=self.private, user=self.owner)
        member.role = ChatParticipant.Role.ADMIN
        member.admin_permissions = []
        member.save()
        self.assertEqual(self.publish([self.private.pk]).status_code, 400)
        member.admin_permissions = ["invite_users"]
        member.save()
        self.assertEqual(self.publish([self.private.pk, self.group.pk]).status_code, 302)
        link = self.folder.share_links.get()
        self.assertEqual(link.private_chat_ids, [self.private.pk])
        url = self.shared_url(link)
        self.assertContains(self.other_client.get(url), "Private community")
        member.admin_permissions = []
        member.save()
        self.assertNotContains(self.other_client.get(url), "Private community")
        self.assertEqual(self.import_folder(url, [self.group.pk, self.private.pk]).status_code, 409)
        self.assertFalse(ChatParticipant.objects.filter(chat=self.group, user=self.peer).exists())
        member.admin_permissions = ["invite_users"]
        member.save()
        self.group.username = None
        self.group.save()
        self.assertNotContains(self.other_client.get(url), "Public group")
        self.assertEqual(self.import_folder(url, [self.private.pk]).status_code, 302)
        self.assertTrue(ChatParticipant.objects.filter(chat=self.private, user=self.peer).exists())

    def test_pending_link_updates_are_selective_and_respect_local_deletion(self):
        self.assertEqual(self.publish([self.group.pk]).status_code, 302)
        link = self.folder.share_links.get()
        url = self.shared_url(link)
        self.assertEqual(self.import_folder(url, [self.group.pk]).status_code, 302)
        folder = ChatFolder.objects.get(owner=self.peer, imported_source_id=self.folder.pk)
        updates = self.updates_url(folder)
        self.assertEqual(self.client.get(updates).status_code, 404)
        self.assertContains(self.other_client.get(updates), "Новых чатов пока нет.")
        self.assertEqual(folders_with_pending_updates(self.peer.pk, [folder]), set())
        self.folder.included_chat_ids += [self.other.pk]
        self.folder.save(update_fields=["included_chat_ids"])
        self.assertEqual(self.manage_link(link, "edit", [self.group.pk, self.channel.pk, self.other.pk]).status_code, 302)
        page = self.other_client.get(updates)
        self.assertContains(page, "Public channel")
        self.assertContains(page, "Excluded channel")
        self.assertNotContains(page, "Public group")
        self.assertEqual(folders_with_pending_updates(self.peer.pk, [folder]), {folder.pk})
        self.assertEqual(self.other_client.post(updates, {
            "account_id": self.peer.pk, "action": "update", "revision": folder.revision,
            "chat_ids": [self.channel.pk], "offered_ids": [self.channel.pk, self.other.pk],
        }).status_code, 302)
        folder.refresh_from_db()
        self.assertEqual(folder.included_chat_ids, [self.group.pk, self.channel.pk])
        self.assertEqual(folder_leave_options(folder), {self.group.pk: True, self.channel.pk: True})
        self.assertEqual(folders_with_pending_updates(self.peer.pk, [folder]), set())
        self.assertFalse(ChatParticipant.objects.filter(chat=self.other, user=self.peer).exists())
        self.assertContains(self.other_client.get(url), "Excluded channel")

    def test_legacy_migration_retains_token_and_local_copy(self):
        token = uuid4()
        self.folder.share_token = token
        self.folder.shared_chat_ids = [self.group.pk]
        self.folder.shared_name = "Old snapshot"
        self.folder.categories = ["groups"]
        self.folder.save()
        folder = ChatFolder.objects.create(owner=self.peer, name="Custom folder", imported_source_id=self.folder.pk,
                                         included_chat_ids=[self.group.pk], categories=["channels"])
        migration = import_module("apps.messenger.migrations.0048_folder_share_links")
        apps = MigrationExecutor(connection).loader.project_state([("messenger", "0048_folder_share_links")]).apps
        migration.migrate_legacy_shares(apps, SimpleNamespace(connection=connection))
        link = ChatFolderShareLink.objects.get(token=token)
        sub = ChatFolderShareSubscription.objects.get(folder=folder, link=link)
        self.assertEqual(sub.seen_chat_ids, [self.group.pk])
        self.assertEqual(link.private_chat_ids, [])
        self.assertContains(self.other_client.get(self.shared_url(link)), "Public group")
        self.assertEqual(self.manage_link(link, "edit", [self.group.pk]).status_code, 400)
        self.assertEqual(self.manage_link(link, "rename", name="Legacy").status_code, 302)
        self.assertEqual(self.manage_link(link, "revoke").status_code, 302)
        self.assertEqual(self.other_client.get(self.shared_url(link)).status_code, 404)
        self.folder.refresh_from_db()
        self.assertIsNone(self.folder.share_token)
        folder.refresh_from_db()
        self.assertEqual(folder.name, "Custom folder")
        self.assertEqual(folder.categories, ["channels"])


@skipUnless(os.environ.get("SOVIETGRAM_BROWSER_TESTS") == "1", "Browser tests are opt-in")
@override_settings(
    SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False, SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION=False,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"], SOVIETGRAM_PUBLIC_URL="",
)
class FolderSharingBrowserTests(StaticLiveServerTestCase):
    def test_mobile_multiple_links_and_selective_join(self):
        from playwright.sync_api import expect, sync_playwright

        cache.clear()
        owner = User.objects.create_user("mobileowner", "mobileowner@example.test", "Test-pass-1945!")
        viewer = User.objects.create_user("mobileviewer", "mobileviewer@example.test", "Test-pass-1945!")
        group = Chat.objects.create(type=Chat.Type.GROUP, title="Первая группа", username="first_group")
        channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Второй канал", username="second_channel")
        for chat in (group, channel):
            ChatParticipant.objects.create(chat=chat, user=owner, role="owner")
        folder = ChatFolder.objects.create(owner=owner, name="Новости", included_chat_ids=[group.pk, channel.pk])
        self.client.force_login(owner)
        peer_client = Client()
        peer_client.force_login(viewer)
        manage_path = reverse("messenger:folder_share_manage", args=[folder.pk])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            owner_tab = browser.new_page(viewport={"width": 390, "height": 844}, permissions=["clipboard-read", "clipboard-write"])
            peer_tab = browser.new_page(viewport={"width": 390, "height": 844})
            for page, client in ((owner_tab, self.client), (peer_tab, peer_client)):
                page.context.add_cookies([{
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url,
                }])
            owner_tab.goto(self.live_server_url + manage_path)
            owner_tab.get_by_role("button", name="Выбрать все").click()
            expect(owner_tab.get_by_role("checkbox")).to_have_count(2)
            for box in owner_tab.get_by_role("checkbox").all():
                expect(box).to_be_checked()
            owner_tab.get_by_role("textbox", name="Название ссылки").fill("Обе")
            owner_tab.get_by_role("button", name="Создать ссылку", exact=True).click()
            first = owner_tab.get_by_role("textbox", name="Ссылка на папку").input_value()
            owner_tab.get_by_role("button", name="Копировать ссылку").click()
            expect(owner_tab.get_by_role("status")).to_contain_text("Ссылка скопирована")
            self.assertEqual(owner_tab.evaluate("navigator.clipboard.readText()"), first)
            owner_tab.get_by_role("link", name="Создать другую ссылку").click()
            owner_tab.get_by_role("textbox", name="Название ссылки").fill("Только канал")
            owner_tab.get_by_role("checkbox", name="Второй канал").check()
            owner_tab.get_by_role("button", name="Создать ссылку", exact=True).click()
            second = owner_tab.get_by_role("textbox", name="Ссылка на папку").input_value()
            self.assertNotEqual(first, second)
            peer_tab.goto(first)
            peer_tab.get_by_role("checkbox", name="Второй канал").uncheck()
            peer_tab.get_by_role("button", name="Добавить папку", exact=True).click()
            expect(peer_tab).to_have_url(re.compile(r"\?folder=\d+$"))
            peer_tab.goto(second)
            expect(peer_tab.get_by_role("checkbox")).to_have_count(1)
            peer_tab.get_by_role("button", name="Добавить выбранные чаты").click()
            expect(peer_tab).to_have_url(re.compile(r"\?folder=\d+$"))
            owner_tab.get_by_text("Отозвать ссылку", exact=True).click()
            owner_tab.get_by_role("button", name="Подтвердить отзыв ссылки").click()
            self.assertEqual(peer_tab.goto(second).status, 404)
            self.assertEqual(peer_tab.goto(first).status, 200)
            browser.close()
        self.assertEqual(ChatFolder.objects.filter(owner=viewer).count(), 1)
        self.assertEqual(ChatParticipant.objects.filter(user=viewer).count(), 2)

    def test_mobile_share_management_and_updates_stay_in_workspace(self):
        from playwright.sync_api import expect, sync_playwright

        cache.clear()
        sender = User.objects.create_user("overlayowner", "overlayowner@example.test", "Test-pass-1945!")
        viewer = User.objects.create_user("overlayviewer", "overlayviewer@example.test", "Test-pass-1945!")
        group = Chat.objects.create(type=Chat.Type.GROUP, title="Новости дня", username="today_news")
        channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="Объявления", username="announcements")
        for chat in (group, channel):
            ChatParticipant.objects.create(chat=chat, user=sender, role="owner")
        folder = ChatFolder.objects.create(owner=sender, name="Мои новости", included_chat_ids=[group.pk, channel.pk])
        self.client.force_login(sender)
        peer_client = Client()
        peer_client.force_login(viewer)
        home = self.live_server_url + reverse("messenger:home")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            owner_tab = browser.new_page(viewport={"width": 390, "height": 844})
            peer_tab = browser.new_page(viewport={"width": 390, "height": 844})
            for page, client in ((owner_tab, self.client), (peer_tab, peer_client)):
                page.context.add_cookies([{
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url,
                }])
            owner_tab.goto(home + "?manage_folders=1")
            settings_dialog = owner_tab.locator("#chatFoldersDialog")
            expect(settings_dialog).to_be_visible()
            settings_dialog.get_by_role("button", name="Изменить папку Мои новости").click()
            settings_dialog.get_by_role("button", name="Управлять ссылками").click()

            owner_dialog = owner_tab.locator("#folderShareDialog")
            expect(owner_dialog).to_be_visible()
            owner_dialog.get_by_role("checkbox", name="Новости дня").check()
            owner_dialog.get_by_role("textbox", name="Название ссылки").fill("Дайджест")
            owner_dialog.get_by_role("button", name="Создать ссылку", exact=True).click()
            share_url = owner_dialog.get_by_role("textbox", name="Ссылка на папку").input_value()
            expect(owner_tab).to_have_url(home)
            expect(settings_dialog).to_be_visible()

            peer_tab.goto(share_url)
            peer_tab.get_by_role("button", name="Добавить папку", exact=True).click()
            expect(peer_tab).to_have_url(re.compile(r"\?folder=\d+$"))
            peer_home = peer_tab.url
            owner_dialog.get_by_role("checkbox", name="Объявления").check()
            owner_dialog.get_by_role("button", name="Сохранить ссылку", exact=True).click()
            expect(owner_dialog.get_by_role("link", name=re.compile("Чатов: 2"))).to_be_visible()
            expect(owner_dialog.get_by_role("textbox", name="Ссылка на папку")).to_have_value(share_url)
            owner_dialog.get_by_role("button", name="Закрыть", exact=True).click()
            expect(owner_dialog).to_be_hidden()
            expect(settings_dialog.get_by_role("button", name="Управлять ссылками")).to_be_visible()

            peer_tab.reload()
            owner_nav = peer_tab.locator("a[data-folder-updates-open]").first
            expect(owner_nav).to_be_visible()
            owner_nav.click()
            peer_dialog = peer_tab.locator("#folderShareDialog")
            expect(peer_dialog.get_by_role("checkbox", name="Объявления")).to_be_checked()
            peer_dialog.get_by_role("button", name="Добавить выбранные чаты", exact=True).click()
            expect(peer_dialog).to_be_hidden()
            expect(peer_tab).to_have_url(peer_home)
            browser.close()
        self.assertTrue(ChatParticipant.objects.filter(chat=channel, user=viewer).exists())
        self.assertEqual(ChatFolder.objects.filter(owner=viewer, imported_source_id=folder.pk).count(), 1)
