"""Real-browser interaction tests against Django's isolated live test server.

Opt-in locally: install playwright and Chromium, then set
SOVIETGRAM_BROWSER_TESTS=1. CI runs these in a separate job.
"""
import os
import re
from unittest import skipUnless
from unittest.mock import patch
from tempfile import TemporaryDirectory
from threading import Condition
from io import BytesIO

from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import Client, override_settings
from django.urls import reverse

from apps.accounts.models import User
from .models import Chat, ChatParticipant, Message, MessageAttachment, MessageReaction
from .services import get_or_create_direct_chat



class _DrainableLiveServerHandler(StaticLiveServerTestCase.static_handler):
    """Stop admitting requests and drain responses before Django flushes the DB."""

    condition = Condition()
    accepting = False
    active = 0

    @classmethod
    def open(cls):
        with cls.condition:
            cls.accepting = True

    @classmethod
    def drain(cls):
        with cls.condition:
            cls.accepting = False
            if not cls.condition.wait_for(lambda: cls.active == 0, timeout=15):
                raise RuntimeError("Browser live server still has requests during test database cleanup.")

    @classmethod
    def finished(cls):
        with cls.condition:
            cls.active -= 1
            cls.condition.notify_all()

    def __call__(self, environ, start_response):
        cls = type(self)
        with cls.condition:
            if not cls.accepting:
                start_response("503 Service Unavailable", [("Content-Length", "0")])
                return [b""]
            cls.active += 1
        try:
            response = super().__call__(environ, start_response)
        except BaseException:
            cls.finished()
            raise

        class TrackedResponse:
            def __iter__(self):
                return iter(response)

            def close(self):
                try:
                    if hasattr(response, "close"):
                        response.close()
                finally:
                    cls.finished()

        return TrackedResponse()


@skipUnless(os.environ.get("SOVIETGRAM_BROWSER_TESTS") == "1", "Browser tests are opt-in")
@override_settings(
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    SOVIETGRAM_REQUIRE_EMAIL_VERIFICATION=False,
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class BrowserControlsTests(StaticLiveServerTestCase):
    static_handler = _DrainableLiveServerHandler

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from playwright.sync_api import expect, sync_playwright

        # Sync Playwright uses an asyncio loop in a greenlet on this thread.
        # Allow Django's synchronous test fixtures/flush only during this isolated
        # live-server test class; the production process is never affected.
        cls.enterClassContext(patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}))
        cls.expect = staticmethod(expect)
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch(headless=True, args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
        ])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user("owner", "owner@example.net", "Password-1945!")
        self.peer = User.objects.create_user("peer", "peer@example.net", "Password-1945!")
        self.other = User.objects.create_user("other", "other@example.net", "Password-1945!")
        self.direct = get_or_create_direct_chat(self.owner, self.peer)
        self.group = Chat.objects.create(type=Chat.Type.GROUP, title="UI test group")
        self.channel = Chat.objects.create(type=Chat.Type.CHANNEL, title="UI test channel")
        for community in (self.group, self.channel):
            ChatParticipant.objects.create(chat=community, user=self.owner, role="owner")
            ChatParticipant.objects.create(chat=community, user=self.peer, role="member")
        self.message = Message.objects.create(chat=self.group, sender=self.owner, text="Browser control test")
        self.direct_message = Message.objects.create(chat=self.direct, sender=self.owner, text="Browser direct test")
        self.static_handler.open()
        self.addCleanup(self.static_handler.drain)
        self.context = self.browser.new_context(
            viewport={"width": 1360, "height": 900}, locale="ru-RU", timezone_id="Europe/Moscow",
        )
        self.addCleanup(self.context.close)
        self.client.force_login(self.owner)
        self.context.add_cookies([
            {"name":settings.SESSION_COOKIE_NAME, "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value,
             "url":self.live_server_url},
            {"name":"sovietgram_timezone", "value":"Europe/Moscow", "url":self.live_server_url},
        ])
        self.page = self.context.new_page()
        self.page.set_default_timeout(8000)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("response", lambda response: print(f"Browser HTTP {response.status}: {response.url}", flush=True)
                     if response.status >= 500 else None)
        self.page.on("dialog", lambda dialog: dialog.accept())
        self.addCleanup(lambda: self.assertEqual(self.errors, [], "Uncaught browser errors"))

    def go(self, chat=None, query=""):
        path = reverse("messenger:chat",args=[chat.pk]) if chat else reverse("messenger:home")
        self.page.goto(self.live_server_url + path + query, wait_until="domcontentloaded")
        self.expect(self.page.locator("#profileMenuButton")).to_be_visible()

    def click(self, selector):
        self.page.locator(selector).click()

    def visible(self, selector):
        self.expect(self.page.locator(selector)).to_be_visible()

    def hidden(self, selector):
        self.expect(self.page.locator(selector)).to_be_hidden()

    def menu(self, selector):
        self.click("#chatMenuButton")
        self.visible("#chatMenu")
        self.click("#chatMenu " + selector)

    def manage(self):
        self.menu("[data-open-community-settings]")
        self.visible("#communitySettings")
        self.visible("#communitySettingsOverview")
        self.hidden("#communitySettingsLoadState")
        self.hidden("#chatMenu")

    def test_channel_subscriber_has_no_bottom_banner_or_composer(self):
        self.go(self.channel)
        self.visible("#messageForm")

        self.client.force_login(self.peer)
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        channel_path = reverse("messenger:chat", args=[self.channel.pk])
        for viewport in ({"width": 1360, "height": 900}, {"width": 390, "height": 844}):
            with self.subTest(viewport=viewport):
                self.page.set_viewport_size(viewport)
                self.page.goto(self.live_server_url + channel_path, wait_until="domcontentloaded")
                self.visible("#messageStage")
                self.expect(self.page.locator("#messageForm, .channel-readonly")).to_have_count(0)
                stage_bottom = self.page.locator("#messageStage").bounding_box()
                chat_bottom = self.page.locator(".conversation--chat").bounding_box()
                self.assertAlmostEqual(
                    stage_bottom["y"] + stage_bottom["height"],
                    chat_bottom["y"] + chat_bottom["height"],
                    delta=1,
                )

    def test_chat_addresses_work_from_sidebar_and_legacy_bookmark(self):
        self.group.username = "school_10a"
        self.group.save(update_fields=["username"])
        self.channel.username = "steam_free"
        self.channel.save(update_fields=["username"])
        self.go()

        for chat, path in (
            (self.direct, "/chat/peer"),
            (self.group, "/group/school_10a"),
            (self.channel, "/channel/steam_free"),
        ):
            with self.subTest(path=path):
                row = self.page.locator(f"[data-chat-row][data-chat-id='{chat.pk}']")
                self.expect(row).to_have_attribute("href", path)
                row.click()
                self.expect(self.page).to_have_url(self.live_server_url + path)
                self.visible("#messageStage")

        old_path = reverse("messenger:chat", args=[self.direct.pk])
        suffix = f"?message={self.direct_message.pk}#message-{self.direct_message.pk}"
        self.page.goto(self.live_server_url + old_path + suffix, wait_until="domcontentloaded")
        self.expect(self.page).to_have_url(self.live_server_url + "/chat/peer" + suffix)
        self.expect(self.page.locator("#messageFlow").get_by_text("Browser direct test", exact=True)).to_be_visible()

    def test_private_group_and_saved_messages_use_canonical_addresses(self):
        self.go()
        path = "/group/ui-test-group"
        private_row = self.page.locator(f"[data-chat-row][data-chat-id='{self.group.pk}']")
        self.expect(private_row).to_have_attribute("href", path)
        private_row.click()
        self.expect(self.page).to_have_url(self.live_server_url + path)
        self.expect(self.page.locator("#messageFlow").get_by_text("Browser control test")).to_be_visible()

        self.click("#profileMenuButton")
        saved_link = self.page.locator("#profileMenu").get_by_role("link", name="Избранное", exact=True)
        self.expect(saved_link).to_have_attribute("href", "/chat/owner")
        saved_link.click()
        self.expect(self.page).to_have_url(self.live_server_url + "/chat/owner")
        self.visible("#messageInput")
        self.page.reload(wait_until="domcontentloaded")
        self.expect(self.page).to_have_url(self.live_server_url + "/chat/owner")
        self.visible("#messageInput")

    def test_group_and_channel_management_every_section(self):
        for chat in (self.group, self.channel):
            with self.subTest(chat_type=chat.type):
                self.go(chat)
                self.manage()
                sections = ["type","reactions","statistics","invites","join-requests","admins","members","moderation","log"]
                if chat.type == Chat.Type.GROUP:
                    sections.append("permissions")
                for name in sections:
                    self.click('[data-community-settings-open="' + name + '"]')
                    view = '[data-community-settings-view="' + name + '"]'
                    self.visible(view)
                    if name == "invites":
                        self.click("#communitySettingsInviteCreateOpen")
                        self.visible("#communitySettingsInviteForm")
                        self.click("#communitySettingsInviteCancel")
                        self.hidden("#communitySettingsInviteForm")
                    if name == "members":
                        self.click("#communitySettingsAddMember")
                        self.visible("#communitySettingsMemberSearchWrap")
                        self.click("#communitySettingsAddMember")
                        self.hidden("#communitySettingsMemberSearchWrap")
                    self.click(view + " [data-community-settings-back]")
                    self.visible("#communitySettingsOverview")
                self.click("#communitySettingsClose")
                self.hidden("#communitySettings")
                self.visible("#communityProfile")
                self.click("#communityProfileSettingsOpen")
                self.visible("#communitySettingsOverview")
                self.page.keyboard.press("Escape")
                self.hidden("#communitySettings")
                self.click("#communityProfileClose")
                self.hidden("#communityProfile")

    def test_profile_bio_grows_shrinks_and_only_shows_when_filled(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go(query="?profile=owner")
        self.visible("#userProfileOverlay")
        self.hidden("#userProfileBioSection")
        self.click("#userProfileEdit")
        bio = self.page.locator("#userProfileBioInput")
        self.expect(bio).to_be_visible()
        self.expect(bio).to_have_value("")
        bio.fill("aaa")
        compact = bio.bounding_box()["height"]
        self.assertLess(compact, 40)
        bio.fill("a" * 160)
        expanded = bio.bounding_box()["height"]
        self.assertGreater(expanded, compact)
        self.assertTrue(bio.evaluate("input => input.scrollHeight <= input.clientHeight + 1"))
        bio.fill("aaa")
        self.assertAlmostEqual(bio.bounding_box()["height"], compact, delta=1)
        self.click("#userProfileEditBack")
        self.expect(self.page.locator("#userProfileBioSection")).to_contain_text("aaa")
        self.click("#userProfileEdit")
        bio.fill("")
        self.click("#userProfileEditBack")
        self.hidden("#userProfileBioInput")
        self.visible("#userProfileEdit")
        self.hidden("#userProfileBioSection")
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.bio, "")

        self.go(query="?profile=peer")
        self.visible("#userProfileOverlay")
        self.hidden("#userProfileBioSection")
        self.hidden("#userProfileBioInput")
        User.objects.filter(pk=self.peer.pk).update(bio="Видимое описание")
        self.go(query="?profile=peer")
        self.visible("#userProfileBioSection")
        self.expect(self.page.locator("#userProfileBioSection")).to_contain_text("Видимое описание")

    def test_comrade_privacy_toggles_persist_and_follow_account(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go(query="?settings=privacy")
        self.click('[data-settings-target="comrade-permissions"]')
        form = self.page.locator("#comradePermissionsForm")
        self.expect(form).to_be_visible()
        everyone = form.locator('[name="everyone"]')
        shared_groups = form.locator('[name="shared_groups"]')
        shared_channels = form.locator('[name="shared_channels"]')
        mutuals = form.locator('[name="mutual_comrades"]')
        self.expect(everyone).to_be_checked()
        self.expect(shared_channels).to_be_disabled()
        form.get_by_text("Все", exact=True).click()
        form.get_by_text("Общие товарищи", exact=True).click()
        form.get_by_text("Общие группы", exact=True).click()
        with self.page.expect_response(lambda response: response.request.method == "POST"
                                       and response.url.endswith("/settings/")) as saved:
            form.get_by_role("button", name="Сохранить").click()
        self.assertEqual(saved.value.status, 200)
        self.expect(everyone).not_to_be_checked()
        self.expect(shared_channels).to_be_checked()
        self.expect(shared_groups).not_to_be_checked()
        self.expect(mutuals).not_to_be_checked()
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.comrade_permissions, {
            "everyone": False, "mutual_comrades": False,
            "shared_groups": False, "shared_channels": True,
        })
        self.page.reload(wait_until="domcontentloaded")
        self.expect(form).to_be_visible()
        self.expect(everyone).not_to_be_checked()
        self.expect(shared_channels).to_be_checked()

    def test_profile_emoji_aligns_with_name_without_changing_horizontal_gap(self):
        User.objects.filter(pk=self.owner.pk).update(emoji_status="💻")
        for width, height in ((1360, 900), (390, 844)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width":width, "height":height})
                self.go(query="?profile=owner")
                emoji = self.page.locator("#userProfileEmojiStatus")
                self.expect(emoji).to_have_text("💻")
                name_box = self.page.locator("#userProfileName").bounding_box()
                emoji_box = emoji.bounding_box()
                self.assertAlmostEqual(name_box["y"] + name_box["height"] / 2,
                                       emoji_box["y"] + emoji_box["height"] / 2, delta=0.5)
                self.assertAlmostEqual(emoji_box["x"] - name_box["x"] - name_box["width"], 6, delta=0.5)

    def test_profile_keeps_only_current_photo_and_edits_emoji_in_overlay(self):
        from apps.accounts.models import AvatarHistory
        from apps.accounts.test_avatar_history import picture

        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.owner.avatar.save("main.png", picture("main.png", "blue"), save=True)
        archived = AvatarHistory.objects.create(user=self.owner, image=picture("older.png", "red"), is_shared=True)
        self.go(self.direct, query="?profile=owner")
        self.visible("#userProfileOverlay")
        url = self.page.url
        self.expect(self.page.locator("#userProfileGalleryOpen, #userProfileGalleryManage")).to_have_count(0)
        self.click("#userProfileAvatar")
        self.visible("#userProfilePhotoViewer")
        self.expect(self.page.locator("#userProfilePhotoImage")).to_have_attribute("src", self.owner.avatar_url)
        self.expect(self.page.locator("#userProfilePhotoPrev, #userProfilePhotoNext")).to_have_count(0)
        self.visible("#userProfilePhotoRemove")
        self.click("#userProfilePhotoClose")
        self.click("#userProfileEmojiEdit")
        picker = self.page.locator("#emojiStatusDialog")
        self.expect(picker).to_be_visible()
        self.expect(self.page).to_have_url(url)
        picker.locator('input[name="emoji"][value="💻"]').check()
        picker.locator('select[name="duration"]').select_option("3600")
        picker.get_by_role("button", name="Сохранить статус").click()
        self.hidden("#emojiStatusDialog")
        self.visible("#userProfileOverlay")
        self.expect(self.page.locator("#userProfileEmojiStatus")).to_have_text("💻")
        self.expect(self.page).to_have_url(url)
        self.expect(self.page.locator("#userProfileEmojiEdit")).to_be_focused()

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.click("#userProfileEmojiEdit")
        self.expect(picker.locator('input[name="emoji"][value="💻"]')).to_be_checked()
        box = picker.bounding_box()
        self.assertAlmostEqual(box["width"], 390, delta=1)
        self.assertAlmostEqual(box["y"] + box["height"], 844, delta=1)
        self.page.keyboard.press("Escape")
        self.hidden("#emojiStatusDialog")
        self.visible("#userProfileOverlay")
        self.expect(self.page.locator("#userProfileEmojiStatus")).to_have_text("💻")
        self.assertTrue(AvatarHistory.objects.filter(pk=archived.pk).exists())

        settings_url = self.live_server_url + reverse("accounts:profile")
        self.page.goto(settings_url, wait_until="domcontentloaded")
        self.click("a[data-emoji-status-open]")
        self.expect(picker.locator('input[name="emoji"][value="💻"]')).to_be_checked()
        self.click("#emojiStatusDialogClose")
        self.hidden("#emojiStatusDialog")
        self.expect(self.page).to_have_url(settings_url)

    def test_profile_qr_beside_username_opens_without_navigation(self):
        self.enterContext(override_settings(SOVIETGRAM_PUBLIC_URL="https://share.example"))
        path = reverse("accounts:public_profile", args=[self.peer.username])
        self.go(self.direct, query="?profile=peer")
        self.visible("#userProfileOverlay")
        url = self.page.url
        qr = self.page.locator("#userProfileQr")
        self.expect(self.page.locator("#userProfileUsernameRow + #userProfileQr")).to_have_count(1)
        self.click("#userProfileQr")
        self.visible("#profileQrDialog[open]")
        self.expect(self.page.locator("#profileQrUsername")).to_have_text("@peer")
        self.expect(self.page.locator("#profileQrAddress")).to_have_value("https://share.example" + path)
        self.expect(self.page.locator("#profileQrImage")).to_have_js_property("complete", True)
        self.assertGreater(self.page.locator("#profileQrImage").evaluate("img => img.naturalWidth"), 0)
        with self.page.expect_download() as downloading:
            self.click("#profileQrDownload")
        self.assertEqual(downloading.value.suggested_filename, "sovietgram-qr.png")
        self.assertEqual(len(self.context.pages), 1)
        self.page.keyboard.press("Escape")
        self.hidden("#profileQrDialog")
        self.visible("#userProfileOverlay")
        self.expect(qr).to_be_focused()
        self.expect(self.page).to_have_url(url)

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.context.clear_cookies()
        standalone = self.live_server_url + path
        self.page.goto(standalone, wait_until="domcontentloaded")
        self.click(".profile-qr-identity [data-profile-qr-open]")
        self.expect(self.page.locator("#profileQrUsername")).to_have_text("@peer")
        box = self.page.locator("#profileQrDialog").bounding_box()
        self.assertAlmostEqual(box["width"], 390, delta=1)
        self.assertAlmostEqual(box["y"] + box["height"], 844, delta=1)
        self.click("#profileQrClose")
        self.hidden("#profileQrDialog")
        self.expect(self.page).to_have_url(standalone)

    def test_platform_admin_edits_account_identity(self):
        import pyotp

        from apps.accounts.two_factor import encrypt_secret

        self.other.platform_role = User.PlatformRole.ADMIN
        self.other.two_factor_secret = encrypt_secret(pyotp.random_base32())
        self.other.save(update_fields=["platform_role", "two_factor_secret"])
        self.client.force_login(self.other)
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        detail = self.live_server_url + reverse("administration:user_detail", args=[self.peer.pk])
        self.page.goto(detail, wait_until="domcontentloaded")
        form = self.page.locator('form[action$="/identity/"]')
        form.get_by_label("Новое имя", exact=True).fill("Новое имя")
        form.get_by_label("Новый @ID").fill("@renamed-peer")
        form.get_by_label("Новая почта").fill("new-peer@example.net")
        form.get_by_label("Причина").fill("Запрос пользователя")
        form.get_by_role("button", name="Сохранить данные").click()
        self.expect(self.page.get_by_role("heading", name="Новое имя")).to_be_visible()
        self.expect(self.page.get_by_text("@renamed-peer", exact=False).first).to_be_visible()
        self.expect(self.page.get_by_text("Ожидает подтверждения: new-peer@example.net.", exact=False)).to_be_visible()
        self.expect(self.page.get_by_text("peer@example.net", exact=True)).to_be_visible()

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_platform_history_and_password_reset_link(self):
        import pyotp
        from django.core import mail
        from django.utils import timezone

        from apps.accounts.models import SecurityEvent
        from apps.accounts.two_factor import encrypt_secret, new_recovery_codes

        codes, hashes = new_recovery_codes()
        User.objects.filter(pk=self.other.pk).update(
            platform_role="admin", two_factor_secret=encrypt_secret(pyotp.random_base32()),
            two_factor_recovery_hashes=hashes,
        )
        self.other.refresh_from_db()
        User.objects.filter(pk=self.peer.pk).update(email_verified_at=timezone.now())
        SecurityEvent.objects.bulk_create(
            [SecurityEvent(user=self.peer, kind=SecurityEvent.Kind.LOGIN, device="Older browser") for _ in range(12)],
        )
        SecurityEvent.objects.create(user=self.peer, kind=SecurityEvent.Kind.LOGIN, device="Test Linux browser")
        SecurityEvent.objects.create(user=self.peer, kind=SecurityEvent.Kind.EMAIL,
                                     previous_email="old-peer@example.net", new_email=self.peer.email)
        self.client.force_login(self.other)
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        target_url = self.live_server_url + reverse("administration:user_detail", args=[self.peer.pk])
        self.page.goto(target_url, wait_until="domcontentloaded")
        self.expect(self.page.get_by_role("heading", name="История безопасности")).to_be_visible()
        self.expect(self.page.get_by_text("Test Linux browser")).to_be_visible()
        self.page.locator("summary").get_by_text("Отправить ссылку на почту").click()
        form = self.page.locator('form[action*="/security/reset/"]:has(input[name="action"][value="email"])')
        form.get_by_label("Причина").fill("Запрос пользователя")
        self.page.evaluate("window.historyTabsTestDocument = true")
        self.page.get_by_role("link", name="Вперёд", exact=True).click()
        self.expect(self.page.get_by_text("Older browser", exact=True)).to_have_count(1)
        self.expect(self.page.get_by_text("Test Linux browser")).not_to_be_visible()
        self.page.get_by_role("link", name="История почты", exact=True).click()
        self.expect(self.page.get_by_text("old-peer@example.net", exact=True)).to_be_visible()
        self.expect(self.page.get_by_role("link", name="История почты", exact=True)).to_have_attribute("aria-current", "page")
        self.page.get_by_role("link", name="История паролей", exact=True).click()
        self.expect(self.page.get_by_text("Нет записей о смене или сбросе пароля.")).to_be_visible()
        self.page.go_back()
        self.expect(self.page.get_by_text("old-peer@example.net", exact=True)).to_be_visible()
        self.page.go_back()
        self.expect(self.page.get_by_text("Older browser", exact=True)).to_have_count(1)
        self.page.go_forward()
        self.expect(self.page.get_by_text("old-peer@example.net", exact=True)).to_be_visible()
        self.assertTrue(self.page.evaluate("window.historyTabsTestDocument"))
        self.expect(form.get_by_label("Причина")).to_have_value("Запрос пользователя")
        self.expect(form).to_have_attribute("action", re.compile(r"[?]section=email#account-security-reset$"))
        self.expect(form.locator('[name="actor_password"]')).to_have_count(0)
        form.get_by_label("Ваш код 2FA").fill(codes[0])
        form.get_by_role("button", name="Отправить ссылку").click()
        self.expect(self.page.get_by_text("Ссылка отправлена на подтверждённую почту пользователя.")).to_be_visible()
        self.assertEqual(mail.outbox[-1].to, [self.peer.email])

    def test_platform_admin_enters_private_channel_and_posts_as_self(self):
        import pyotp
        from apps.accounts.two_factor import encrypt_secret

        admin = User.objects.create_user(
            "platformstaff", "staff@example.net", "Password-1945!",
            platform_role=User.PlatformRole.ADMIN,
            two_factor_secret=encrypt_secret(pyotp.random_base32()),
        )
        self.client.force_login(admin)
        self.context.add_cookies([{
            "name": settings.SESSION_COOKIE_NAME,
            "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": self.live_server_url,
        }])
        self.page.goto(self.live_server_url + reverse("administration:community_detail", args=[self.channel.pk]))
        self.click("a[href='" + reverse("administration:community_members", args=[self.channel.pk]) + "']")
        self.expect(self.page.get_by_role("heading", name="Участники")).to_be_visible()
        self.expect(self.page.get_by_text("@owner", exact=True)).to_be_visible()
        self.page.go_back(wait_until="domcontentloaded")
        self.page.get_by_text("Открыть в режиме администратора", exact=True).click()
        entry = self.page.locator("form[action$='/platform-access/enter/']")
        entry.get_by_role("textbox", name="Причина").fill("Проверка канала")
        entry.get_by_role("button", name="Открыть", exact=True).click()
        self.visible("[data-platform-community]")
        # The banner is server-rendered; menu handlers attach during page load.
        self.page.wait_for_load_state("domcontentloaded")
        self.menu("[data-open-community-settings]")
        self.visible("#communitySettings")
        self.click("#communitySettingsClose")
        self.click("#communityProfileClose")
        self.hidden("#communityProfile")
        self.page.locator("#messageInput").fill("Сообщение администратора")
        send_url = self.live_server_url + reverse("messenger:send_message", args=[self.channel.pk])
        with self.page.expect_response(
            lambda response: response.url.split("?", 1)[0] == send_url and response.request.method == "POST",
        ) as sent:
            self.page.locator("#messageInput").press("Enter")
        payload = sent.value.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["message"]["sender_id"], admin.pk)
        self.expect(self.page.get_by_text("Сообщение администратора", exact=True)).to_be_visible()
        self.assertFalse(ChatParticipant.objects.filter(chat=self.channel, user=admin).exists())
        self.page.get_by_role("button", name="Выйти из режима").click()
        self.expect(self.page.get_by_role("heading", name="Сообщества", exact=True)).to_be_visible()

    def test_admin_title_and_public_community_directory(self):
        self.group.title="Космическая группа"
        self.group.username="browser_cosmic"
        self.group.description="Корабли"
        self.group.save()
        self.go(self.group)
        self.manage()
        self.click('[data-community-settings-open="admins"]')
        self.click(f'#communitySettingsAdminList [data-admin-title-user="{self.owner.pk}"]')
        self.visible("#communityAdminTitleDialog")
        self.page.locator("#communityAdminTitleInput").fill("Капитан")
        self.click("#communityAdminTitleSubmit")
        self.hidden("#communityAdminTitleDialog")
        self.expect(self.page.locator("#communitySettingsAdminList")).to_contain_text("Капитан")
        self.click("#communitySettingsClose")
        self.click("#communityProfileClose")
        self.page.locator("#messageInput").fill("Сообщение капитана")
        self.page.locator("#messageInput").press("Enter")
        self.expect(self.page.locator(".message-group-author .message-admin-title")).to_have_text("Капитан")
        self.page.reload(wait_until="domcontentloaded")
        self.expect(self.page.locator(".message-group-author .message-admin-title")).to_have_text("Капитан")
        self.click("#profileMenuButton")
        chat_url = self.page.url
        self.click("#communityDirectoryEntry")
        self.visible("#communityDirectoryDialog[open]")
        self.expect(self.page).to_have_url(chat_url)
        self.page.get_by_role("searchbox",name="Поиск сообществ").fill("КОРАБЛИ")
        self.page.get_by_role("button",name="Найти",exact=True).click()
        entry=self.page.locator(".directory-entry")
        self.expect(entry).to_contain_text("Космическая группа")
        entry.get_by_role("link",name="Открыть").click()
        self.visible("#messageInput")
        self.hidden("#communityDirectoryDialog")

    def test_drawer_places_profile_first_and_administration_in_separate_zone(self):
        self.owner.platform_role = User.PlatformRole.ADMIN
        self.owner.save(update_fields=["platform_role"])
        for viewport in ({"width": 1360, "height": 900}, {"width": 390, "height": 844}):
            with self.subTest(viewport=viewport):
                self.page.set_viewport_size(viewport)
                self.go()
                self.click("#profileMenuButton")
                nav = self.page.locator("#profileMenu .profile-drawer__nav")
                self.expect(nav.locator(":scope > :nth-child(1)")).to_have_text("Мой аккаунт")
                self.expect(nav.locator(":scope > :nth-child(2)")).to_have_class("drawer-menu-divider")
                self.expect(nav.locator(":scope > :nth-child(3)")).to_have_text("Администрирование")
                self.expect(nav.locator(":scope > :nth-child(4)")).to_have_class("drawer-menu-divider")
                self.expect(nav.locator(":scope > :nth-child(5)")).to_have_text("Товарищи")
                self.expect(nav.locator("#platformAdminEntry")).to_have_attribute("href", reverse("administration:dashboard"))
                nav.get_by_role("link", name="Мой аккаунт", exact=True).click()
                self.visible("#userProfileOverlay")

    def test_drawer_hides_scrollbar_only_for_minor_overflow(self):
        self.owner.platform_role = User.PlatformRole.ADMIN
        self.owner.save(update_fields=["platform_role"])
        self.go()
        self.click("#profileMenuButton")
        nav = self.page.locator("#profileMenu .profile-drawer__nav")
        bounds = nav.bounding_box()
        natural_height = nav.evaluate("""nav => {
            const rows = [...nav.children].filter(row => row.getClientRects().length);
            return rows.at(-1).getBoundingClientRect().bottom - nav.getBoundingClientRect().top
                + nav.scrollTop + parseFloat(getComputedStyle(nav).paddingBottom);
        }""")
        viewport = self.page.viewport_size
        mild_height = round(viewport["height"] - bounds["height"] + natural_height - 18)
        self.page.set_viewport_size({"width": viewport["width"], "height": mild_height})
        self.expect(nav).to_have_class(re.compile("has-minor-overflow"))
        self.assertEqual(nav.evaluate("nav => getComputedStyle(nav).scrollbarWidth"), "none")
        self.assertGreater(nav.evaluate("nav => nav.scrollHeight - nav.clientHeight"), 0)
        nav.hover()
        self.page.mouse.wheel(0, 100)
        self.page.wait_for_function(
            "() => document.querySelector('#profileMenu .profile-drawer__nav').scrollTop > 0"
        )
        self.page.set_viewport_size({"width": viewport["width"], "height": mild_height - 135})
        self.expect(nav).not_to_have_class(re.compile("has-minor-overflow"))
        self.assertEqual(nav.evaluate("nav => getComputedStyle(nav).scrollbarWidth"), "thin")
        last = nav.locator("a:visible").last
        last.scroll_into_view_if_needed()
        self.assertTrue(last.evaluate("""row => {
            const item = row.getBoundingClientRect();
            const nav = row.parentElement.getBoundingClientRect();
            return item.top >= nav.top && item.bottom <= nav.bottom;
        }"""))

    def test_drawer_icons_and_directory_select_spacing(self):
        for theme, viewport in (
            ("light", {"width": 1360, "height": 900}),
            ("dark", {"width": 390, "height": 844}),
        ):
            with self.subTest(theme=theme, viewport=viewport):
                self.owner.theme = theme
                self.owner.save(update_fields=["theme"])
                self.page.set_viewport_size(viewport)
                self.go()
                self.click("#profileMenuButton")
                nav = self.page.locator("#profileMenu .profile-drawer__nav")
                self.expect(nav).to_be_visible()
                rows = nav.locator("a")
                self.assertEqual(rows.count(), rows.locator(":scope > svg.drawer-menu-icon").count())
                self.expect(rows.locator("strong")).to_have_text([
                    "Мой аккаунт", "Товарищи", "Избранное", "Архив", "Папки чатов",
                    "Каталог сообществ", "Мои заявки", "Создать группу", "Создать канал",
                    "Наборы стикеров", "Мои GIF",
                    "Настройки", "Мои жалобы", "Установить приложение",
                ])
                self.expect(nav.locator(".drawer-menu-divider")).to_have_count(4)
                styles = rows.evaluate_all("""rows => rows.filter(row => row.getBoundingClientRect().width > 0).map(row => {
                    const icon = row.querySelector("svg.drawer-menu-icon");
                    const style = getComputedStyle(icon);
                    const label = row.querySelector("strong");
                    return {
                        size: [style.width, style.height],
                        stroke: style.strokeWidth,
                        opacity: style.opacity,
                        inheritsColor: style.stroke === getComputedStyle(row).color,
                        fits: icon.getBoundingClientRect().right <= label.getBoundingClientRect().left,
                    };
                })""")
                self.assertTrue(styles)
                for style in styles:
                    self.assertEqual(style["size"], ["22px", "22px"])
                    self.assertEqual(style["stroke"], "2.2px")
                    self.assertEqual(style["opacity"], "1")
                    self.assertTrue(style["inheritsColor"])
                    self.assertTrue(style["fits"])
                self.expect(nav.locator("[data-open-gifs] > svg.drawer-menu-icon")).to_have_count(1)
                self.expect(nav.get_by_text("Звонки", exact=True)).to_have_count(0)
                url = self.page.url
                self.click("#communityDirectoryEntry")
                self.visible("#communityDirectoryDialog[open]")
                if viewport["width"] == 390:
                    box = self.page.locator("#communityDirectoryDialog").bounding_box()
                    self.assertAlmostEqual(box["width"], 390, delta=1)
                    self.assertAlmostEqual(box["y"] + box["height"], 844, delta=1)
                selects = self.page.locator(".directory-select")
                self.expect(selects).to_have_count(2)
                for wrapper in selects.all():
                    select = wrapper.locator("select")
                    self.expect(select).to_have_css("appearance", "none")
                    self.expect(select).to_have_css("padding-right", "36px")
                    arrow = wrapper.evaluate("""element => {
                        const style = getComputedStyle(element, "::after");
                        return [style.right, style.pointerEvents];
                    }""")
                    self.assertEqual(arrow, ["14px", "none"])
                self.page.get_by_role("combobox", name="Тип сообщества").select_option("channel")
                self.page.get_by_role("combobox", name="Сортировка").select_option("active")
                self.page.get_by_role("button", name="Найти", exact=True).click()
                self.expect(self.page.locator('select[name="kind"]')).to_have_value("channel")
                self.expect(self.page.locator('select[name="sort"]')).to_have_value("active")
                self.expect(self.page).to_have_url(url)
                self.page.go_back()
                self.hidden("#communityDirectoryDialog")
                self.expect(self.page).to_have_url(url)

    def test_community_directory_overlay_paginates_and_keeps_draft(self):
        for index in range(21):
            Chat.objects.create(type=Chat.Type.GROUP, title=f"Экспедиция {index:02}", username=f"expedition_{index:02}")
        self.go(self.direct)
        chat_url = self.page.url
        draft = self.page.locator("#messageInput")
        draft.fill("Черновик вне каталога")
        self.click("#profileMenuButton")
        self.click("#communityDirectoryEntry")
        dialog = self.page.locator("#communityDirectoryDialog")
        self.expect(dialog).to_be_visible()
        dialog.get_by_role("searchbox").fill("ЭКСПЕДИЦИЯ")
        dialog.get_by_role("combobox", name="Тип сообщества").select_option("group")
        dialog.get_by_role("combobox", name="Сортировка").select_option("new")
        dialog.get_by_role("button", name="Найти").click()
        self.expect(dialog.locator(".directory-entry")).to_have_count(20)
        self.click('#communityDirectoryDialog [data-directory-page]:has-text("Далее")')
        self.expect(dialog.locator(".directory-entry")).to_have_count(1)
        self.expect(dialog.locator(".directory-entry")).to_contain_text("Экспедиция 00")
        self.expect(self.page).to_have_url(chat_url)
        self.page.keyboard.press("Escape")
        self.hidden("#communityDirectoryDialog")
        self.expect(draft).to_have_value("Черновик вне каталога")
        self.expect(self.page.locator("#profileMenuButton")).to_be_focused()
        self.click("#profileMenuButton")
        self.click("#communityDirectoryEntry")
        self.click('#communityDirectoryDialog [data-directory-page]:has-text("Далее")')
        self.expect(dialog.locator(".directory-entry")).to_have_count(1)
        dialog.get_by_role("button", name="Вступить").click()
        target = Chat.objects.get(username="expedition_00")
        self.expect(self.page).to_have_url(self.live_server_url + reverse("messenger:group_address", args=[target.username]))
        self.hidden("#communityDirectoryDialog")
        self.assertTrue(ChatParticipant.objects.filter(chat=target, user=self.owner).exists())

    def test_management_is_independent_of_profile_failure_and_retries(self):
        self.go(self.group)
        profile_pattern = "**/chat/*/profile/"
        settings_pattern = "**/chat/*/profile/settings/"
        self.page.route(profile_pattern, lambda route: route.fulfill(
            status=503, content_type="application/json", body='{"ok":false,"error":"Profile unavailable"}'))
        self.page.route(settings_pattern, lambda route: route.fulfill(
            status=503, content_type="application/json", body='{"ok":false,"error":"Management unavailable"}'))
        self.menu("[data-open-community-settings]")
        self.visible("#communitySettings")
        self.visible("#communitySettingsRetry")
        self.expect(self.page.locator("#communitySettingsLoadMessage")).to_have_text("Management unavailable")
        self.hidden("#communitySettingsOverview")
        self.page.unroute(settings_pattern)
        self.click("#communitySettingsRetry")
        self.visible("#communitySettingsOverview")
        self.hidden("#communitySettingsRetry")
        self.click("#communitySettingsClose")
        self.visible("#communityProfileRetry")
        self.page.unroute(profile_pattern)
        self.click("#communityProfileRetry")
        self.expect(self.page.locator("#communityProfileName")).to_have_text(self.group.title)
        self.hidden("#communityProfileLoadState")

    def test_group_selection_message_context_forward_and_delete(self):
        self.go(self.group)
        self.menu("[data-select-messages]")
        self.visible("#messageSelectionBar")
        self.expect(self.page.locator("#messageSelectionCount")).to_have_text("0")
        self.expect(self.page.locator("#messageSelectionForward")).to_be_disabled()
        message = '.message[data-message-id="' + str(self.message.pk) + '"]'
        self.click(message)
        self.expect(self.page.locator("#messageSelectionCount")).to_have_text("1")
        self.click("#messageSelectionClose")
        self.hidden("#messageSelectionBar")

        self.page.locator(message).click(button="right")
        self.visible("#messageContextMenu")
        self.click('[data-message-action="reply"]')
        self.visible("#composerReply")
        self.click("#composerReplyClose")
        self.hidden("#composerReply")

        self.page.locator(message).click(button="right")
        self.click('[data-message-action="edit"]')
        self.visible("#editMessageModal")
        self.page.locator("#editMessageText").fill("Edited browser message")
        self.click("#editMessageSave")
        self.hidden("#editMessageModal")
        self.expect(self.page.locator(message + " .message__text")).to_have_text("Edited browser message")

        self.page.locator(message).click(button="right")
        self.click('[data-message-action="forward"]')
        self.visible("#forwardMessageModal")
        self.click('[data-forward-target="saved"]')
        self.expect(self.page.locator("#forwardConfirm")).to_be_enabled()
        self.click("#forwardConfirm")
        self.hidden("#forwardMessageModal")

        self.page.locator(message).click(button="right")
        self.click('[data-message-action="delete"]')
        self.visible("#deleteMessageModal")
        self.click("#deleteMessageConfirm")
        self.hidden("#deleteMessageModal")
        self.expect(self.page.locator(message)).to_have_count(0)

    def test_channel_discussion_lifecycle(self):
        post = Message.objects.create(chat=self.channel, sender=self.owner, text="Channel publication")
        self.go(self.channel)
        self.manage()
        self.click('label:has(#communitySettingsComments)')
        self.expect(self.page.locator("#communitySettingsComments")).to_be_checked()
        self.expect(self.page.locator("#communitySettingsComments")).to_be_enabled()
        self.click("#communitySettingsClose")
        self.click("#communityProfileClose")
        entry = f'.message[data-message-id="{post.pk}"] [data-discussion-url]'
        self.visible(entry)
        self.click(entry)
        self.visible("#channelDiscussion")
        self.visible("#discussionForm")
        self.page.locator("#discussionText").fill("First comment")
        self.click("#discussionSend")
        first = self.page.locator(".discussion-comment").filter(has_text="First comment")
        self.expect(first).to_be_visible()
        first.get_by_role("button",name="Ответить",exact=True).click()
        self.visible("#discussionReply")
        self.page.locator("#discussionText").fill("Second comment")
        self.click("#discussionSend")
        second = self.page.locator(".discussion-comment").filter(has_text="Second comment")
        self.expect(second).to_be_visible()
        self.expect(second.locator(".discussion-comment-reply")).to_contain_text("First comment")
        second.get_by_role("button",name="Изменить",exact=True).click()
        self.page.locator("#discussionText").fill("Edited comment")
        self.click("#discussionSend")
        edited = self.page.locator(".discussion-comment").filter(has_text="Edited comment")
        self.expect(edited).to_be_visible()
        self.click("#discussionLock")
        self.hidden("#discussionForm")
        self.expect(self.page.locator("#discussionStatus")).to_contain_text("Закрыты")
        self.click("#discussionLock")
        self.visible("#discussionForm")
        edited.get_by_role("button",name="Удалить",exact=True).click()
        self.expect(edited).to_have_count(0)
        self.expect(self.page.locator("#discussionStatus")).to_have_text("Комментарии: 1")
        self.click("#discussionClose")
        self.hidden("#channelDiscussion")
        self.expect(self.page.locator(entry)).to_contain_text("Комментарии: 1")

    def test_discussion_search_reactions_and_gif_media(self):
        from .models import ChannelCommentAttachment
        from .test_gif_and_formatting import gif_bytes
        storage=self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.channel.comments_enabled=True
        self.channel.save(update_fields=["comments_enabled"])
        post=Message.objects.create(chat=self.channel,sender=self.owner,text="Discuss media")
        self.go(self.channel)
        self.click(f'.message[data-message-id="{post.pk}"] [data-discussion-url]')
        self.visible("#discussionForm")
        self.page.locator("#discussionText").fill("Космический кот")
        self.page.locator("#discussionFiles").set_input_files({
            "name":"cat.gif","mimeType":"image/gif","buffer":gif_bytes(),
        })
        self.expect(self.page.locator("#discussionAttachmentList")).to_contain_text("cat.gif")
        self.click("#discussionSend")
        comment=self.page.locator(".discussion-comment").filter(has_text="Космический кот")
        self.expect(comment).to_be_visible()
        self.expect(comment.locator(".discussion-media img")).to_have_attribute("alt","cat.gif")
        self.assertEqual(ChannelCommentAttachment.objects.filter(comment__post=post).count(),1)
        comment.locator(".discussion-reaction-select").select_option("👍")
        self.expect(comment.locator('[data-comment-reaction="👍"]')).to_have_attribute("aria-pressed","true")
        comment.locator('[data-comment-reaction="👍"]').click()
        self.expect(comment.locator('[data-comment-reaction="👍"]')).to_have_count(0)
        self.page.locator("#discussionSearch").fill("КОСМИЧЕСКИЙ")
        self.click("#discussionSearchSubmit")
        self.expect(self.page.locator("#discussionStatus")).to_contain_text("Найдено: 1")
        self.expect(comment).to_be_visible()
        self.page.locator("#discussionSearch").fill("несуществующий")
        self.click("#discussionSearchSubmit")
        self.expect(self.page.locator(".discussion-empty")).to_contain_text("Ничего не найдено")
        self.click("#discussionSearchClear")
        self.expect(comment).to_be_visible()
        self.click("#discussionClose")
        self.hidden("#channelDiscussion")

    def test_community_statistics_period_switch(self):
        from .membership_statistics import Source, record_membership_event
        record_membership_event(self.group, Source.DIRECTORY, count=2)
        record_membership_event(self.group, Source.LEAVE)
        MessageReaction.objects.create(message=self.message,user=self.peer,emoji="👍")
        self.go(self.group)
        self.manage()
        self.click('[data-community-settings-open="statistics"]')
        self.visible("#communityStatsContent")
        self.expect(self.page.locator('[data-stats-value="messages"]')).to_have_text("1")
        self.expect(self.page.locator("#communityStatsMessages .community-stats-chart-row")).to_have_count(7)
        self.expect(self.page.locator('[data-membership-stat="recorded_joins"]')).to_have_text("2")
        self.expect(self.page.locator('[data-membership-stat="recorded_leaves"]')).to_have_text("1")
        self.expect(self.page.locator('[data-membership-stat="recorded_net"]')).to_have_text("+1")
        self.expect(self.page.locator('[data-engagement-stat="active_members"]')).to_have_text("2")
        self.expect(self.page.locator("#communityStatsJoinSources")).to_contain_text("Каталог сообществ")
        self.expect(self.page.locator("#communityStatsLeaveSources")).to_contain_text("Самостоятельный выход")
        self.expect(self.page.locator("#communityStatsJoins .community-stats-chart-row")).to_have_count(7)
        self.click('[data-stats-days="30"]')
        self.expect(self.page.locator("#communityStatsMessages .community-stats-chart-row")).to_have_count(30)
        self.expect(self.page.locator("#communityStatsLeaves .community-stats-chart-row")).to_have_count(30)
        self.click("#communityStatsRefresh")
        self.visible("#communityStatsContent")
        self.click('[data-community-settings-view="statistics"] [data-community-settings-back]')
        self.visible("#communitySettingsOverview")

    def test_group_reaction_management_and_reactor_list(self):
        MessageReaction.objects.create(message=self.message,user=self.peer,emoji="🔥")
        self.go(self.group)
        self.manage()
        self.click('[data-community-settings-open="reactions"]')
        self.visible('[data-community-settings-view="reactions"]')
        self.click('#communitySettingsReactionChoices label:has(input[value="🔥"])')
        self.click('#communitySettingsReactionsForm button[type="submit"]')
        self.visible("#communitySettingsOverview")
        self.click("#communitySettingsClose")
        self.click("#communityProfileClose")
        selector = '.message[data-message-id="' + str(self.message.pk) + '"]'
        self.page.locator(selector).click(button="right")
        self.hidden('#messageReactionPicker [data-pick-reaction="🔥"]')
        self.visible('#messageReactionPicker [data-pick-reaction="👍"]')
        self.click('[data-message-action="reactors"]')
        self.visible("#messageReactorsDialog")
        self.expect(self.page.locator("#messageReactorsList")).to_contain_text("@peer")
        self.click("#messageReactorsClose")
        self.hidden("#messageReactorsDialog")

    def test_multiple_reactions_in_message_picker(self):
        self.go(self.direct)
        selector = '.message[data-message-id="' + str(self.direct_message.pk) + '"]'
        for emoji in ("👍", "🔥", "❤️"):
            self.page.locator(selector).click(button="right")
            self.click('#messageReactionPicker [data-pick-reaction="' + emoji + '"]')
            self.expect(self.page.locator(selector + ' [data-message-reaction="' + emoji + '"]')).to_have_attribute("aria-pressed", "true")
        self.expect(self.page.locator(selector + ' [data-message-reaction][aria-pressed="true"]')).to_have_count(3)
        self.click(selector + ' [data-message-reaction="🔥"]')
        self.expect(self.page.locator(selector + ' [data-message-reaction][aria-pressed="true"]')).to_have_count(2)
        self.page.reload(wait_until="domcontentloaded")
        self.expect(self.page.locator(selector + ' [data-message-reaction][aria-pressed="true"]')).to_have_count(2)

    def test_schedule_article_and_sticker_from_real_controls(self):
        from PIL import Image
        from .models import ScheduledMessage, Sticker, StickerPack
        buffer = BytesIO()
        Image.new("RGBA", (8, 8), "red").save(buffer, format="WEBP")
        pack = StickerPack.objects.create(owner=self.owner, name="Schedule pack")
        sticker = Sticker.objects.create(pack=pack, image=buffer.getvalue())
        self.go(self.direct)
        self.click("#attachmentButton")
        self.click('[data-attach-special="article"]')
        self.visible('[data-special-panel="article"]')
        self.page.locator("#attachArticleTitle").fill("Future article")
        self.page.locator("#attachArticleBody").fill("**Scheduled body**")
        self.page.locator("#attachSpecialSchedule").check()
        self.expect(self.page.locator("#attachSpecialSend")).to_have_text("Запланировать")
        self.click("#attachSpecialSend")
        self.hidden("#attachSpecialBackdrop")
        self.assertTrue(ScheduledMessage.objects.filter(sender=self.owner, special_type="article",
                                                        special_data__title="Future article").exists())
        item = ScheduledMessage.objects.get(sender=self.owner, special_type="article")
        self.page.evaluate("window.SovietgramSchedule && document.querySelector(\'[data-open-scheduled]\').click()")
        self.visible("#scheduledDialog")
        self.page.locator("#scheduledList").get_by_role("button", name="Изменить", exact=True).click()
        self.page.locator("#scheduledSpecialFields").get_by_label("Заголовок", exact=True).fill("Edited future article")
        self.click("#scheduledSave")
        self.expect(self.page.locator("#scheduledList")).to_contain_text("Edited future article")
        item.refresh_from_db()
        self.assertEqual(item.special_data["title"], "Edited future article")
        self.click("#scheduledClose")
        self.click('[data-open-stickers][data-sticker-send="true"]')
        self.visible("#stickerDialog")
        self.page.locator(f'.sticker-tile[data-sticker-id="{sticker.pk}"]').click(button="right")
        self.page.locator("#stickerItemMenu").get_by_role("button", name="Отправить позже", exact=True).click()
        self.visible("#scheduledDialog")
        self.expect(self.page.locator("#scheduledTitle")).to_have_text("Запланировать стикер")
        self.click("#scheduledSave")
        self.visible("#scheduledListPane")
        self.expect(self.page.locator("#scheduledList")).to_contain_text("Стикер")
        self.assertTrue(ScheduledMessage.objects.filter(sender=self.owner, sticker_source_id=sticker.pk).exists())

    def test_attachment_menu_icons_use_the_same_style(self):
        self.go(self.direct)
        self.click("#attachmentButton")
        self.visible("#attachmentMenu")
        menu = self.page.locator("#attachmentMenu")
        icons = menu.locator('[role="menuitem"] > .tg-native-icon')
        self.expect(icons).to_have_count(menu.get_by_role("menuitem").count())
        self.expect(menu.get_by_role("menuitem", name="Видеокружок")).to_have_count(0)
        gif_item = menu.get_by_role("menuitem", name="GIF-анимации")
        icon = gif_item.locator(".tg-native-icon")
        self.expect(icon).to_have_attribute("aria-hidden", "true")
        self.expect(icon).to_have_css("width", "24px")
        self.expect(icon).to_have_css("height", "24px")
        self.expect(icon).to_have_css("color", "rgb(143, 125, 104)")
        self.expect(icon).to_have_css("mask-image", re.compile(r"/attach-menu/gif\.svg"))
        gif_item.click()
        self.visible("#gifDialog")

    def test_video_note_record_preview_send_and_reload(self):
        self.context.grant_permissions(["camera", "microphone"], origin=self.live_server_url)
        self.go(self.direct)
        action = self.page.locator("#sendButton")
        self.expect(action).to_have_attribute("data-composer-action", "voice")
        action.click()
        self.expect(action).to_have_attribute("data-composer-action", "video_note")
        self.page.locator("#messageInput").fill("Test")
        self.expect(action).to_have_attribute("data-composer-action", "send")
        self.page.locator("#messageInput").fill("")
        self.expect(action).to_have_attribute("data-composer-action", "video_note")
        box = action.bounding_box()
        x, y = box["x"] + box["width"]/2, box["y"] + box["height"]/2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.visible("#videoNoteDialog")
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "recording")
        self.page.mouse.move(x, y-105, steps=6)
        self.page.mouse.up()
        self.visible("#videoNoteStop")
        self.visible("#videoNoteSend")
        self.page.wait_for_timeout(3000)
        self.click("#videoNoteStop")
        self.visible("#videoNoteSend")
        self.expect(self.page.locator("#videoNotePreview")).to_have_attribute("src", re.compile(r"^blob:"))
        self.expect(self.page.locator("#videoNoteSend")).to_be_enabled()
        self.page.wait_for_function("document.getElementById('videoNotePreview').videoWidth > 0 && document.getElementById('videoNotePreview').readyState >= 2")
        self.click("#videoNoteSend")
        self.hidden("#videoNoteDialog")
        self.expect(self.page.locator("[data-video-note-player]")).to_have_count(1)
        attachment = MessageAttachment.objects.get(message__chat=self.direct, kind="video_note")
        self.assertGreaterEqual(attachment.duration_ms, 200)
        self.assertLessEqual(attachment.duration_ms, 60000)
        self.page.reload(wait_until="domcontentloaded")
        self.visible("[data-video-note-player]")
        self.expect(self.page.locator("[data-video-note-player]")).to_have_attribute("data-note-id", str(attachment.pk))
        player = self.page.locator("[data-video-note-player]")
        note_id = str(attachment.pk)
        initial = player.bounding_box()
        self.assertAlmostEqual(initial["width"], initial["height"], delta=3)
        self.expect(player.locator('input[type="range"]')).to_have_count(0)
        self.expect(player.locator("[data-note-seek]")).to_have_css("visibility", "hidden")
        note_article = self.page.locator(f'#message-{attachment.message_id}')
        self.expect(note_article).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        self.click("[data-video-note-player] [data-note-play]")
        self.expect(player).to_have_class(re.compile("is-expanded"))
        self.expect(player).to_have_class(re.compile("is-playing"))
        self.assertGreater(player.bounding_box()["width"], initial["width"] + 40)
        self.expect(player.locator("[data-note-error]")).to_be_hidden()
        self.click("[data-video-note-player] [data-note-mute]")
        self.expect(player.locator("[data-note-mute]")).to_have_attribute("aria-pressed", "true")
        self.click("[data-video-note-player] [data-note-play]")
        self.expect(player).not_to_have_class(re.compile("is-playing"))
        # Seek clockwise to the halfway point of the circular timeline.
        self.page.wait_for_function("document.querySelector('[data-video-note-player] video').readyState >= 1")
        ring = player.locator("[data-note-seek]").bounding_box()
        self.page.mouse.click(ring["x"] + ring["width"]/2, ring["y"] + ring["height"]*.95)
        self.page.wait_for_function("Number(document.querySelector('[data-note-seek]').getAttribute('aria-valuenow')) >= 40")
        self.expect(player).to_have_attribute("data-note-id", note_id)
        from .services import serialize_message
        self.page.evaluate("""() => {
            window.noteBeforeUpdate = document.querySelector('[data-video-note-player] video');
            window.notePositionBeforeUpdate = window.noteBeforeUpdate.currentTime;
        }""")
        payload = serialize_message(attachment.message, self.owner, other_last_read_id=attachment.message_id)
        self.page.evaluate("(payload) => window.updateSovietgramChatMessage(payload)", payload)
        self.assertTrue(self.page.evaluate("""() => {
            const video = document.querySelector('[data-video-note-player] video');
            return video === window.noteBeforeUpdate &&
                Math.abs(video.currentTime-window.notePositionBeforeUpdate)<0.05;
        }"""))
        self.expect(note_article.locator(".message-check")).to_have_attribute("data-read-state", "read")
        self.click("[data-video-note-player] [data-note-collapse]")
        self.expect(player).not_to_have_class(re.compile("is-expanded"))
        self.assertAlmostEqual(player.bounding_box()["width"], initial["width"], delta=3)
        self.page.set_viewport_size({"width":390, "height":844})
        mobile_compact = player.bounding_box()
        self.assertAlmostEqual(mobile_compact["width"],mobile_compact["height"],delta=3)
        self.assertLessEqual(mobile_compact["width"],190)
        self.click("[data-video-note-player] [data-note-play]")
        self.expect(player).to_have_class(re.compile("is-expanded"))
        mobile_expanded = player.bounding_box()
        self.assertGreater(mobile_expanded["width"],mobile_compact["width"])
        self.assertGreaterEqual(mobile_expanded["x"],0)
        self.assertLessEqual(mobile_expanded["x"]+mobile_expanded["width"],390)
        self.click("[data-video-note-player] [data-note-collapse]")
        self.expect(player).not_to_have_class(re.compile("is-expanded"))
        self.page.set_viewport_size({"width":1360, "height":900})
        self.expect(action).to_have_attribute("data-composer-action", "video_note")
        box = action.bounding_box()
        x, y = box["x"] + box["width"]/2, box["y"] + box["height"]/2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "recording")
        self.page.mouse.move(x-115, y, steps=6)
        self.page.mouse.up()
        self.hidden("#videoNoteDialog")
        self.assertEqual(MessageAttachment.objects.filter(message__chat=self.direct, kind="video_note").count(), 1)
        # Ordinary hold-and-release sends directly, no intermediate preview.
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "recording")
        self.page.wait_for_timeout(1200)
        self.page.mouse.up()
        self.hidden("#videoNoteDialog")
        self.expect(self.page.locator("[data-video-note-player]")).to_have_count(2)
        action.click()
        self.expect(action).to_have_attribute("data-composer-action", "voice")

    def test_video_note_recovers_from_delayed_camera_and_codec_start_failure(self):
        self.context.grant_permissions(["camera", "microphone"], origin=self.live_server_url)
        self.page.add_init_script("""
            const getCamera = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            window.cameraAttempts = 0;
            navigator.mediaDevices.getUserMedia = async constraints => {
                if (!constraints.video) return getCamera(constraints);
                window.cameraAttempts++;
                if (window.cameraAttempts === 1) throw new DOMException("Test permission denial", "NotAllowedError");
                await new Promise(resolve => setTimeout(resolve, 1100));
                return getCamera(constraints);
            };
            const originalStart = MediaRecorder.prototype.start;
            window.encoderAttempts = 0;
            MediaRecorder.prototype.start = function(...args) {
                window.encoderAttempts++;
                if (window.encoderAttempts === 1) throw new DOMException("Test codec failure", "NotSupportedError");
                return originalStart.apply(this, args);
            };
        """)
        self.go(self.direct)
        self.page.set_viewport_size({"width":390, "height":844})
        self.visible("#sendButton")
        action = self.page.locator("#sendButton")
        action.click()
        self.expect(action).to_have_attribute("data-composer-action", "video_note")
        box = action.bounding_box()
        x, y = box["x"] + box["width"]/2, box["y"] + box["height"]/2
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "error")
        self.page.mouse.up()
        self.visible("#videoNoteRetry")
        self.click("#videoNoteClose")
        self.hidden("#videoNoteDialog")
        # A camera prompt can outlast the original hold. Releasing must leave
        # a usable preview instead of silently disposing the permission request.
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "opening")
        self.page.mouse.up()
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "ready")
        self.click("#videoNoteStart")
        self.expect(self.page.locator("#videoNoteDialog")).to_have_attribute("data-record-state", "recording")
        self.assertGreaterEqual(self.page.evaluate("window.encoderAttempts"), 2)
        self.page.wait_for_timeout(1200)
        self.click("#videoNoteStop")
        self.expect(self.page.locator("#videoNoteSend")).to_be_enabled()
        self.page.wait_for_function("document.getElementById('videoNotePreview').videoWidth > 0")
        self.click("#videoNoteSend")
        self.hidden("#videoNoteDialog")
        self.expect(self.page.locator("[data-video-note-player]")).to_have_count(1)
        self.assertEqual(MessageAttachment.objects.filter(message__chat=self.direct, kind="video_note").count(), 1)

    def test_group_message_readers_dialog(self):
        ChatParticipant.objects.filter(chat=self.group, user=self.peer).update(read_through_id=self.message.pk)
        self.go(self.group)
        message = '.message[data-message-id="' + str(self.message.pk) + '"]'
        self.page.locator(message).click(button="right")
        self.click('[data-message-action="readers"]')
        self.visible("#messageReadersDialog")
        self.expect(self.page.locator("#messageReadersStatus")).to_have_text("Прочитали: 1")
        self.expect(self.page.locator("#messageReadersList")).to_contain_text("@peer")
        self.click("#messageReadersClose")
        self.hidden("#messageReadersDialog")

    def test_sticker_pack_publish_revoke_and_preview(self):
        from io import BytesIO
        from PIL import Image
        from .models import Sticker, StickerPack

        buffer = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(buffer, format="WEBP")
        pack = StickerPack.objects.create(owner=self.owner, name="Share test")
        Sticker.objects.create(pack=pack, image=buffer.getvalue(), emoji="X")
        self.go(query="?manage_stickers=1")
        self.visible("#stickerDialog")
        self.click(f'[data-sticker-pack="{pack.pk}"]')
        self.click("#stickerPackMenuToggle")
        self.expect(self.page.locator("#stickerShare")).to_be_enabled()
        self.click("#stickerShare")
        self.visible("#stickerPromptForm")
        self.click("#stickerPromptSubmit")
        self.visible("#stickerSharePanel")
        link = self.page.locator("#stickerShareLink").input_value()
        self.assertIn("/addstickers/", link)
        self.page.goto(link, wait_until="domcontentloaded")
        self.visible(".shared-sticker-preview img")
        self.expect(self.page.locator(".auth-heading h1")).to_have_text("Share test")
        self.go(query="?manage_stickers=1")
        self.click(f'[data-sticker-pack="{pack.pk}"]')
        self.visible("#stickerSharePanel")
        self.click("#stickerPackMenuToggle")
        self.click("#stickerUnshare")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("Share test")
        self.hidden("#stickerSharePanel")
        self.assertEqual(self.page.request.get(link).status, 404)

    def test_sticker_manager_create_rename_upload_and_delete(self):
        from io import BytesIO
        from PIL import Image
        from .models import StickerPack

        self.go()
        self.click("#profileMenuButton")
        self.click('#profileMenu [data-open-stickers]')
        self.visible("#stickerDialog")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("Мои наборы")
        self.click("#stickerCreatePack")
        self.page.locator("#stickerPromptInput").fill("New pack")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("New pack")
        self.click("#stickerUploadToggle")
        buffer = BytesIO()
        Image.new("RGBA", (16, 16), "blue").save(buffer, format="PNG")
        self.page.locator("#stickerFile").set_input_files({
            "name": "sticker.png", "mimeType": "image/png", "buffer": buffer.getvalue(),
        })
        self.page.locator("#stickerEmoji").fill("😀")
        self.click('#stickerUploadForm button[type="submit"]')
        self.visible(".sticker-tile")
        self.click("#stickerPackMenuToggle")
        self.click("#stickerRename")
        self.page.locator("#stickerPromptInput").fill("Renamed")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("Renamed")
        self.click("#stickerPackMenuToggle")
        self.click("#stickerEditMode")
        self.expect(self.page.locator("#stickerUploadToggle")).to_have_text("Готово")
        self.click(".sticker-tile")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("Renamed")
        self.expect(self.page.locator(".sticker-tile")).to_have_count(0)
        self.click("#stickerPackMenuToggle")
        self.click("#stickerDeletePack")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerDialogTitle")).to_have_text("Мои наборы")
        self.assertFalse(StickerPack.objects.filter(owner=self.owner).exists())
        self.click("#stickerInstallLink")
        self.page.locator("#stickerPromptInput").fill("https://example.invalid/addstickers/invalid")
        self.click("#stickerPromptSubmit")
        self.expect(self.page.locator("#stickerError")).to_contain_text("ссылка на набор")
        self.click("#stickerBack")
        self.click("#stickerDialogClose")

    def test_gif_library_catalog_and_saving_from_message(self):
        from .models import SavedGif
        from .test_gif_and_formatting import gif_bytes

        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.go(self.direct)
        self.click("#attachmentButton")
        self.click('#attachmentMenu [data-open-gifs]')
        self.visible("#gifDialog")
        self.click("#gifUploadToggle")
        self.page.locator("#gifFile").set_input_files({
            "name":"animation.gif","mimeType":"image/gif","buffer":gif_bytes(),
        })
        self.page.locator("#gifName").fill("Котик")
        self.page.locator("#gifTags").fill("Смех")
        self.click("#gifEditorSave")
        tile = self.page.locator(".gif-card")
        self.expect(tile).to_contain_text("Котик")
        item = SavedGif.objects.get(owner=self.owner)
        self.click('[data-gif-action="publish"]')
        self.expect(tile.locator('[data-gif-action="publish"]')).to_have_text("Снять публикацию")
        item.refresh_from_db()
        self.assertIsNotNone(item.published_at)
        self.click('[data-gif-scope="catalog"]')
        self.page.locator("#gifSearch").fill("смех")
        self.expect(tile).to_contain_text("Котик")
        self.click('[data-gif-action="send"]')
        self.hidden("#gifDialog")
        self.visible("#mediaComposeBackdrop")
        self.click("#mediaComposeSend")
        self.hidden("#mediaComposeBackdrop")
        attachment = MessageAttachment.objects.get(message__chat=self.direct, kind="image")
        with attachment.file.open("rb") as stream:
            self.assertEqual(stream.read(), gif_bytes())
        selector = f'[data-gif-attachment="{attachment.pk}"]'
        self.page.locator(selector).click(button="right")
        self.click('[data-message-action="save-gif"]')
        self.visible("#gifIncoming")
        self.click('[data-gif-action="save-message"]')
        self.expect(self.page.locator(".gif-card")).to_contain_text("Котик")
        self.assertEqual(SavedGif.objects.filter(owner=self.owner).count(), 1)
        self.click("#gifDialogClose")

    def test_sticker_picker_context_actions_and_incoming_preview(self):
        from io import BytesIO
        from PIL import Image
        from .models import Sticker, StickerPack, MessageAttachment

        data = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(data, format="WEBP")
        pack = StickerPack.objects.create(owner=self.owner, name="Picker test")
        sticker = Sticker.objects.create(pack=pack, image=data.getvalue(), emoji="🎉")
        self.go(self.direct)
        self.page.locator("#messageInput").fill("Draft stays")
        self.click('[data-open-stickers][data-sticker-send="true"]')
        self.visible("#stickerPackTabs")
        self.page.locator("#stickerSearch").fill("Picker test")
        tile = self.page.locator(f'[data-sticker-id="{sticker.pk}"]')
        self.expect(tile).to_be_visible()
        tile.click(button="right")
        self.visible("#stickerItemMenu")
        self.page.locator("#stickerItemMenu").get_by_role("button", name="Добавить в избранное").click()
        self.expect(self.page.locator("#stickerDialog")).to_have_attribute("aria-busy", "false")
        sticker.refresh_from_db()
        self.assertTrue(sticker.is_favorite)
        self.page.locator("#stickerSearch").fill("")
        self.click('[data-sticker-tab="favorites"]')
        tile.click()
        self.hidden("#stickerDialog")
        self.expect(self.page.locator("#messageInput")).to_have_value("Draft stays")
        attachment = MessageAttachment.objects.get(message__chat=self.direct, kind="sticker")
        image = self.page.locator(f'[data-sticker-attachment="{attachment.pk}"]')
        self.expect(image).to_be_visible()
        self.assertEqual(image.locator("[data-save-sticker]").count(), 0)
        self.assertEqual(image.locator(".message-sticker__preview").count(), 1)
        image.click(button="right")
        self.click('[data-message-action="save-sticker"]')
        self.visible("#stickerIncomingPreview")
        self.visible("#stickerSaveIncoming")
        self.click("#stickerSaveIncoming")
        self.hidden("#stickerDialog")
        self.assertEqual(pack.stickers.count(), 2)
        self.page.reload(wait_until="domcontentloaded")
        self.click(f'[data-sticker-attachment="{attachment.pk}"] .message-sticker__preview')
        self.visible("#stickerIncomingPreview")
        self.click("#stickerDialogClose")

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.click('[data-open-stickers][data-sticker-send="true"]')
        self.visible("#stickerPackTabs")
        rect = self.page.locator("#stickerDialog").bounding_box()
        self.assertAlmostEqual(rect["x"], 0, delta=2)
        self.assertAlmostEqual(rect["y"] + rect["height"], 844, delta=2)
        self.click("#stickerDialogClose")

    def test_draft_and_pinned_chat_filters_survive_sidebar_refresh(self):
        ChatParticipant.objects.filter(chat=self.direct, user=self.owner).update(draft_text="Draft filter")
        ChatParticipant.objects.filter(chat=self.group, user=self.owner).update(is_pinned=True)
        self.go()
        direct = f'#chatList [data-chat-id="{self.direct.pk}"]'
        group = f'#chatList [data-chat-id="{self.group.pk}"]'
        self.click('[data-chat-filter="draft"]')
        self.visible(direct)
        self.hidden(group)
        self.page.reload(wait_until="domcontentloaded")
        self.visible(direct)
        self.hidden(group)
        self.expect(self.page.locator('[data-chat-filter="draft"]')).to_have_attribute("aria-pressed", "true")
        ChatParticipant.objects.filter(chat=self.direct, user=self.owner).update(draft_text="")
        self.page.evaluate("() => window.SovietgramSidebar.refresh()")
        self.hidden(direct)
        self.expect(self.page.locator("#chatFilterEmpty")).to_have_text("Нет чатов с черновиками.")
        self.click('[data-chat-filter="pinned"]')
        self.visible(group)
        self.hidden(direct)
        self.click('[data-chat-filter="all"]')
        self.visible(direct)

    def test_chat_date_navigation_and_pinned_link_filters(self):
        from datetime import datetime, UTC
        from .models import PinnedMessage

        old = self.direct_message
        Message.objects.filter(pk=old.pk).update(created_at=datetime(2025, 6, 1, 12, tzinfo=UTC))
        PinnedMessage.objects.create(chat=self.direct, message=old, pinned_by=self.owner)
        Message.objects.bulk_create([Message(chat=self.direct, sender=self.owner, text=f"New {i}") for i in range(105)])
        link = Message.objects.create(chat=self.direct, sender=self.owner, text="https://example.net/feature")
        self.go(self.direct)
        self.click("#chatSearchToggle")
        self.visible("#chatSearchPanel")
        self.click(".chat-search-filters summary")
        self.page.locator("#chatSearchKind").select_option("link")
        self.expect(self.page.locator("#chatSearchResults")).to_contain_text("https://example.net/feature")
        self.page.locator("#chatSearchKind").select_option("pinned")
        self.expect(self.page.locator("#chatSearchResults")).to_contain_text("Browser direct test")
        self.click(".chat-search-filters summary")
        self.click("#chatJumpMentionButton")
        self.expect(self.page.locator("#chatHistoryTargetStatus")).to_have_text("Непрочитанных упоминаний не найдено.")
        self.page.locator("#chatJumpDate").fill("2025-06-02")
        self.click("#chatJumpDateButton")
        self.expect(self.page.locator("#chatHistoryTargetStatus")).to_have_text("За выбранную дату сообщений нет.")
        self.page.locator("#chatJumpDate").fill("2025-06-01")
        self.click("#chatJumpDateButton")
        self.expect(self.page.locator("#messageStage")).to_have_attribute("data-focus-message", str(old.pk))
        self.visible(f"#message-{old.pk}")
        self.hidden("#chatSearchPanel")

        # The list shortcut opens the real paginated search, not the
        # eight-message summary used for the top pin banner.
        self.click("#pinnedMessageListButton")
        self.visible("#chatSearchPanel")
        self.expect(self.page.locator("#chatSearchKind")).to_have_value("pinned")
        self.expect(self.page.locator("#chatSearchResults")).to_contain_text("Browser direct test")
        self.click("#chatSearchClose")
        self.visible("#historyJumpLatest")
        self.click("#historyJumpLatest")
        self.visible(f"#message-{link.pk}")
        self.hidden("#historyJumpLatest")
        self.expect(self.page.locator("#messageStage")).to_have_attribute("data-focus-message", "0")
        from urllib.parse import urlsplit, parse_qs
        self.assertNotIn("message", parse_qs(urlsplit(self.page.url).query))
        self.assertEqual(self.page.locator(f"#message-{old.pk}").count(), 0)
        # The old pin must navigate back to the actual message.
        self.click("#pinnedMessageBar")
        self.expect(self.page.locator("#messageStage")).to_have_attribute("data-focus-message", str(old.pk))
        self.visible(f"#message-{old.pk}")

    def test_chat_search_stickers_attachments_scheduling_and_folders(self):
        self.go(self.direct)
        self.click("#chatSearchToggle")
        self.visible("#chatSearchPanel")
        self.page.locator("#chatSearchInput").fill("Browser direct")
        self.expect(self.page.locator("#chatSearchResults")).to_contain_text("Browser direct test")
        self.click("#chatSearchClose")
        self.hidden("#chatSearchPanel")

        self.click('[data-open-stickers][data-sticker-send="true"]')
        self.visible("#stickerDialog")
        self.visible("#stickerPackTabs")
        self.click("#stickerManage")
        self.expect(self.page.locator("#stickerCreatePack")).to_be_enabled()
        self.click("#stickerDialogClose")
        self.hidden("#stickerDialog")

        for kind in ("poll", "todo", "location", "article"):
            self.click("#attachmentButton")
            self.visible("#attachmentMenu")
            self.click('[data-attach-special="' + kind + '"]')
            self.visible("#attachSpecialBackdrop")
            self.visible('[data-special-panel="' + kind + '"]')
            self.click("#attachSpecialClose")
            self.hidden("#attachSpecialBackdrop")

        self.menu("[data-open-scheduled]")
        self.visible("#scheduledDialog")
        self.expect(self.page.locator("#scheduledClose")).to_be_enabled()
        self.click("#scheduledNew")
        self.visible("#scheduledEditor")
        self.click("#scheduledBack")
        self.visible("#scheduledListPane")
        self.click("#scheduledClose")
        self.hidden("#scheduledDialog")

        self.menu("[data-chat-folders]")
        self.visible("#chatFoldersDialog")
        self.expect(self.page.locator("#chatFoldersClose")).to_be_enabled()
        self.click("#chatFoldersClose")
        self.hidden("#chatFoldersDialog")

    def test_folder_tabs_keep_chat_and_draft_and_scope_read_actions(self):
        from .models import ChatFolder

        work = ChatFolder.objects.create(owner=self.owner, name="Работа", included_chat_ids=[self.group.pk],
                                         position=0, icon="📁", color=2)
        news = ChatFolder.objects.create(owner=self.owner, name="Новости", categories=["channels"], position=1)
        group_message = Message.objects.create(chat=self.group, sender=self.peer, text="Unread work")
        channel_message = Message.objects.create(chat=self.channel, sender=self.peer, text="Unread news")
        self.go(self.direct)
        self.page.evaluate("window.folderSwitchSentinel = 'same document'")
        draft = self.page.locator("#messageInput")
        draft.fill("Папка не должна закрывать чат")
        work_tab = f'#chatFolderTabs [data-folder-tab="{work.pk}"]'
        news_tab = f'#chatFolderTabs [data-folder-tab="{news.pk}"]'
        self.expect(self.page.locator(work_tab)).to_have_attribute("data-folder-color", "2")
        self.assertGreater(self.page.locator("#desktopChatSidebar").bounding_box()["x"], 0)
        self.assertLess(self.page.locator("#chatFolderTabs").bounding_box()["x"],
                        self.page.locator("#desktopChatSidebar").bounding_box()["x"])
        self.click(work_tab)
        self.expect(self.page.locator(work_tab)).to_have_attribute("aria-current", "page")
        self.visible(f'#chatList [data-chat-id="{self.group.pk}"]')
        self.expect(self.page.locator(f'#chatList [data-chat-id="{self.channel.pk}"]')).to_have_count(0)
        self.expect(self.page).to_have_url(re.compile(rf"/chat/{self.peer.username}\?folder={work.pk}$"))
        self.expect(draft).to_have_value("Папка не должна закрывать чат")
        self.assertEqual(self.page.evaluate("window.folderSwitchSentinel"), "same document")
        self.page.locator(work_tab).click(button="right")
        self.visible("#chatFolderTabMenu")
        self.click('#chatFolderTabMenu [data-folder-tab-action="read"]')
        self.expect(self.page.locator("#toast")).to_have_text("Папка отмечена прочитанной.")
        self.assertGreaterEqual(
            ChatParticipant.objects.get(chat=self.group, user=self.owner).read_through_id, group_message.pk)
        self.assertLess(
            ChatParticipant.objects.get(chat=self.channel, user=self.owner).read_through_id, channel_message.pk)
        self.click(news_tab)
        self.expect(self.page.locator(news_tab)).to_have_attribute("aria-current", "page")
        self.visible(f'#chatList [data-chat-id="{self.channel.pk}"]')
        self.page.go_back()
        self.expect(self.page.locator(work_tab)).to_have_attribute("aria-current", "page")
        self.expect(draft).to_have_value("Папка не должна закрывать чат")
        self.assertEqual(self.page.evaluate("window.folderSwitchSentinel"), "same document")

    def test_chat_folder_tags_can_be_switched_on_and_off(self):
        from .models import ChatFolder

        ChatFolder.objects.create(owner=self.owner, name="Состав", included_chat_ids=[self.group.pk],
                                  color=2, position=0)
        ChatFolder.objects.create(owner=self.owner, name="Группы", categories=["groups"],
                                  color=4, position=1)
        ChatFolder.objects.create(owner=self.owner, name="Без метки", categories=["groups"], position=2)
        self.go(self.direct, query="?manage_folders=1")
        toggle = self.page.get_by_role("checkbox", name="Показывать метки папок")
        row = self.page.locator(f'#chatList [data-chat-id="{self.group.pk}"]')
        tags = row.locator(".chat-row__folder-tags > span")
        self.visible("#chatFoldersDialog")
        self.expect(toggle).not_to_be_checked()
        self.expect(tags).to_have_count(0)
        toggle.check()
        self.expect(tags).to_have_text(["Состав", "Группы"])
        self.expect(tags.first).to_have_attribute("data-folder-color", "2")
        self.go(self.direct, query="?manage_folders=1")
        self.expect(toggle).to_be_checked()
        self.expect(tags).to_have_count(2)
        toggle.uncheck()
        self.expect(tags).to_have_count(0)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.show_folder_tags)

    def test_desktop_folder_rail_changes_order_with_drag(self):
        from .models import ChatFolder

        first = ChatFolder.objects.create(owner=self.owner, name="Первая", position=0)
        second = ChatFolder.objects.create(owner=self.owner, name="Вторая", position=1)
        self.go(self.direct)
        rail = self.page.locator("#chatFolderTabs")
        before = rail.locator(f'[data-folder-tab="{first.pk}"]')
        after = rail.locator(f'[data-folder-tab="{second.pk}"]')
        bounds = after.bounding_box()
        before.drag_to(after, target_position={"x": bounds["width"]/2, "y": bounds["height"]-3})
        self.expect(self.page.locator("#toast")).to_have_text("Порядок папок сохранён.")
        self.expect(rail.locator("a[data-folder-tab]").nth(1)).to_have_attribute("data-folder-tab", str(second.pk))
        self.assertEqual(list(ChatFolder.objects.filter(owner=self.owner).order_by("position").values_list("pk", flat=True)),
                         [second.pk, first.pk])
        self.expect(self.page).to_have_url(re.compile(rf"/chat/{self.peer.username}$"))

    def test_swiping_between_folders_does_not_archive_a_chat(self):
        from .models import ChatFolder

        folder = ChatFolder.objects.create(owner=self.owner, name="Работа", included_chat_ids=[self.group.pk])
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go()
        self.page.locator(f'#chatList [data-chat-id="{self.group.pk}"]').evaluate("""row => {
            const touch = (x) => new Touch({identifier: 1, target: row, clientX: x, clientY: 210});
            row.dispatchEvent(new TouchEvent("touchstart", {bubbles:true, touches:[touch(250)]}));
            row.dispatchEvent(new TouchEvent("touchmove", {bubbles:true, cancelable:true, touches:[touch(120)]}));
            row.dispatchEvent(new TouchEvent("touchend", {bubbles:true, cancelable:true, changedTouches:[touch(50)]}));
        }""")
        self.expect(self.page.locator(f'#chatFolderTabs [data-folder-tab="{folder.pk}"]')).to_have_attribute("aria-current", "page")
        self.assertFalse(ChatParticipant.objects.get(chat=self.group, user=self.owner).is_archived)
        self.expect(self.page.locator("#chatFolderTabs")).to_have_css("flex-direction", "row")

    def test_shared_folder_link_management(self):
        from .models import ChatFolder, ChatFolderShareLink

        self.group.title="Public folder group"
        self.group.username="browser_folder_group"
        self.group.save()
        folder=ChatFolder.objects.create(owner=self.owner,name="Shared folder",
            included_chat_ids=[self.group.pk,self.direct.pk])
        self.go(query="?manage_folders=1")
        self.visible("#chatFoldersDialog")
        card=self.page.locator(".folder-card").filter(has_text="Shared folder")
        card.get_by_role("button", name="Действия с папкой Shared folder").click()
        card.get_by_role("button", name="Поделиться", exact=True).click()
        self.page.get_by_role("checkbox",name="Public folder group",exact=False).check()
        self.expect(self.page.locator('input[name="chat_ids"]')).to_have_count(1)
        self.page.get_by_role("button",name="Создать ссылку",exact=True).click()
        self.visible("#folderShareUrl")
        link = ChatFolderShareLink.objects.get(folder=folder)
        self.assertEqual(link.chat_ids, [self.group.pk])
        url_before_share = self.page.url
        self.visible("#folderShareDialog")
        with self.page.expect_popup() as preview:
            self.page.get_by_role("link", name="Предпросмотр", exact=True).click()
        self.expect(preview.value.locator("h1")).to_have_text("Shared folder")
        preview.value.close()
        self.assertEqual(self.page.url, url_before_share)
        from django.test import Client
        recipient=Client()
        recipient.force_login(self.other)
        peer_context=self.browser.new_context(viewport={"width":390,"height":844},locale="ru-RU")
        self.addCleanup(peer_context.close)
        peer_context.add_cookies([{
            "name":settings.SESSION_COOKIE_NAME,
            "value":recipient.cookies[settings.SESSION_COOKIE_NAME].value,
            "url":self.live_server_url,
        }])
        peer_page=peer_context.new_page()
        peer_page.set_default_timeout(8000)
        peer_page.on("pageerror",lambda error:self.errors.append(str(error)))
        peer_page.goto(self.live_server_url+reverse("messenger:shared_folder",args=[link.token]),wait_until="domcontentloaded")
        self.expect(peer_page.get_by_role("checkbox",name="Public folder group",exact=False)).to_be_checked()
        peer_page.get_by_role("button",name="Добавить папку", exact=True).click()
        imported=ChatFolder.objects.get(owner=self.other,imported_source_id=folder.pk)
        self.expect(peer_page).to_have_url(re.compile(r"\?folder="+str(imported.pk)+r"$"))
        self.assertEqual(imported.included_chat_ids,[self.group.pk])
        self.assertTrue(ChatParticipant.objects.filter(chat=self.group,user=self.other).exists())
        self.page.locator("[data-folder-share-close]").click()
        self.hidden("#folderShareDialog")
        self.visible("#chatFoldersDialog")
        card.get_by_role("button", name="Действия с папкой Shared folder").click()
        card.get_by_role("button", name="Поделиться", exact=True).click()
        self.page.locator(f'#folderShareDialog a[data-folder-share-nav][href$="?link={link.pk}"]').click()
        self.page.locator("#folderShareDialog summary").filter(has_text="Отозвать ссылку").click()
        self.page.get_by_role("button", name="Подтвердить отзыв ссылки").click()
        self.hidden("#folderShareUrl")
        self.assertFalse(ChatFolderShareLink.objects.filter(pk=link.pk).exists())

    def test_photo_editor_and_media_spoiler_from_real_controls(self):
        from PIL import Image

        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        picture = BytesIO()
        Image.new("RGB", (80, 40), "red").save(picture, format="PNG")
        self.go(self.direct)
        self.page.locator("#mediaAttachmentsInput").set_input_files({
            "name":"before.png", "mimeType":"image/png", "buffer":picture.getvalue(),
        })
        self.visible("#mediaComposeBackdrop")
        self.click(".media-preview-edit")
        self.visible("#photoEditor")
        self.expect(self.page.locator("#photoEditorSize")).to_have_text("80 × 40 px")
        self.click("#photoRotateRight")
        self.expect(self.page.locator("#photoEditorSize")).to_have_text("40 × 80 px")
        self.click("#photoEditorApply")
        self.hidden("#photoEditor")
        self.page.locator("#mediaComposeSpoiler").check()
        self.click("#mediaComposeSend")
        self.hidden("#mediaComposeBackdrop")
        attachment = MessageAttachment.objects.filter(message__chat=self.direct).latest("pk")
        self.assertTrue(attachment.is_spoiler)
        with attachment.file.open("rb") as stream, Image.open(stream) as result:
            self.assertEqual(result.size, (40, 80))
        selector = f'#message-{attachment.message_id} [data-media-spoiler="{attachment.pk}"]'
        self.visible(selector)
        self.hidden(selector + " img")
        self.click(selector)
        self.expect(self.page.locator(selector)).to_have_attribute("data-spoiler-revealed", "")
        self.visible(selector + " img")
        self.hidden("#imageViewer")
        self.click(selector)
        self.visible("#imageViewer")
        self.click("#imageViewerClose")
        self.page.reload(wait_until="domcontentloaded")
        self.visible(selector)
        self.hidden(selector + " img")

    def test_schedule_file_from_composer_and_edit_then_send(self):
        from .models import ScheduledMessage
        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.go(self.direct)
        self.page.locator("#fileAttachmentsInput").set_input_files({
            "name":"future.txt","mimeType":"text/plain","buffer":b"scheduled file",
        })
        self.visible("#mediaComposeBackdrop")
        self.page.locator("#mediaComposeCaption").fill("Future file")
        self.page.locator("#mediaComposeSchedule").check()
        self.visible("#mediaComposeDate")
        self.expect(self.page.locator("#mediaComposeSend")).to_have_text("Запланировать")
        self.click("#mediaComposeSend")
        self.hidden("#mediaComposeBackdrop")
        item = ScheduledMessage.objects.get(sender=self.owner, chat=self.direct)
        self.assertEqual(item.text,"Future file")
        self.assertEqual(item.attachments.get().original_name,"future.txt")
        self.assertFalse(MessageAttachment.objects.filter(message__chat=self.direct).exists())
        self.menu("[data-open-scheduled]")
        self.expect(self.page.locator("#scheduledList")).to_contain_text("future.txt")
        self.page.locator("#scheduledList").get_by_role("button", name="Изменить", exact=True).click()
        self.page.locator("#scheduledText").fill("")
        self.click("#scheduledSave")
        self.expect(self.page.locator("#scheduledList")).to_contain_text("future.txt")
        self.expect(self.page.locator("#scheduledList")).not_to_contain_text("Future file")
        self.page.locator("#scheduledList").get_by_role("button", name="Отправить сейчас", exact=True).click()
        self.expect(self.page.locator("#scheduledList")).not_to_contain_text("future.txt")
        item.refresh_from_db()
        self.assertEqual(item.status,"sent")
        self.assertEqual(item.delivered_message.attachments.get().original_name,"future.txt")
        self.click("#scheduledClose")

    def test_media_draft_persists_per_chat_and_discards(self):
        from PIL import Image

        picture = BytesIO()
        Image.new("RGB", (40, 20), "red").save(picture, format="PNG")
        self.go(self.direct)
        self.page.locator("#mediaAttachmentsInput").set_input_files({
            "name":"draft.png","mimeType":"image/png","buffer":picture.getvalue(),
        })
        self.visible("#mediaComposeBackdrop")
        self.page.locator("#mediaComposeCaption").fill("Caption saved locally")
        self.page.locator("#mediaComposeSpoiler").check()
        self.click("#mediaComposeClose")
        self.visible("#mediaDraftRow")
        self.expect(self.page.locator("#mediaDraftStatus")).to_contain_text("Сохранено")
        self.go(self.group)
        self.expect(self.page.locator("#mediaDraftRow")).to_have_attribute("data-ready","true")
        self.hidden("#mediaDraftRow")
        self.go(self.direct)
        self.visible("#mediaDraftRow")
        self.click("#mediaDraftResume")
        self.visible("#mediaComposeBackdrop")
        self.expect(self.page.locator("#mediaComposeCaption")).to_have_value("Caption saved locally")
        self.expect(self.page.locator("#mediaComposeSpoiler")).to_be_checked()
        self.expect(self.page.locator(".media-preview-card img")).to_have_attribute("alt","draft.png")
        self.click("#mediaComposeClose")
        self.click("#mediaDraftDiscard")
        self.hidden("#mediaDraftRow")
        self.page.reload(wait_until="domcontentloaded")
        self.expect(self.page.locator("#mediaDraftRow")).to_have_attribute("data-ready","true")
        self.hidden("#mediaDraftRow")

    def test_media_draft_cas_and_account_scope(self):
        self.go(self.direct)
        result = self.page.evaluate("""async () => {
          const key="999999:888888", other="999998:888888";
          const a=await window.SovietgramMediaDrafts.create(key);
          const b=await window.SovietgramMediaDrafts.create(key);
          const c=await window.SovietgramMediaDrafts.create(other);
          const file=new File(["data"],"draft.txt",{type:"text/plain",lastModified:1});
          const data={version:1,files:[file],mode:"file",caption:"A",reply:"",quote:"",originalDraft:"",plan:null};
          const rev=await a.write(null,data);
          let conflict=false;
          try{await b.write(null,{...data,caption:"B"});}catch(e){conflict=Boolean(e.conflict);}
          const stored=await b.load();
          const separate=await c.load();
          await a.remove(rev);a.close();b.close();c.close();
          return {conflict,caption:stored.data.caption,file:await stored.data.files[0].text(),separate:separate===null};
        }""")
        self.assertEqual(result, {"conflict":True,"caption":"A","file":"data","separate":True})

    def test_media_retry_recovers_same_id_after_reload(self):
        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.go(self.direct)
        self.page.locator("#fileAttachmentsInput").set_input_files({
            "name":"retry.txt","mimeType":"text/plain","buffer":b"retry exact bytes",
        })
        self.visible("#mediaComposeBackdrop")
        self.page.locator("#mediaComposeCaption").fill("Retry caption")
        url = "**" + reverse("messenger:send_message", args=[self.direct.pk])
        def lose_response(route):
            response = route.fetch()
            self.assertEqual(response.status, 200)
            route.abort()
        self.page.route(url, lose_response)
        self.click("#mediaComposeSend")
        self.expect(self.page.locator("#mediaComposeSend")).to_have_text("Повторить отправку")
        self.assertEqual(MessageAttachment.objects.filter(message__chat=self.direct).count(), 1)
        self.page.unroute(url, lose_response)
        self.page.reload(wait_until="domcontentloaded")
        self.visible("#mediaDraftRow")
        self.expect(self.page.locator("#mediaDraftSummary")).to_contain_text("Незавершённая отправка")
        self.click("#mediaDraftResume")
        self.expect(self.page.locator("#mediaComposeSend")).to_have_text("Продолжить отправку")
        self.click("#mediaComposeSend")
        self.hidden("#mediaComposeBackdrop")
        self.hidden("#mediaDraftRow")
        self.assertEqual(MessageAttachment.objects.filter(message__chat=self.direct).count(), 1)
        self.assertEqual(Message.objects.filter(chat=self.direct,text="Retry caption").count(), 1)

    def test_gallery_filters_navigation_and_protected_download(self):
        from PIL import Image

        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        picture = BytesIO()
        Image.new("RGB", (8, 8), "red").save(picture, format="PNG")
        content = picture.getvalue()
        for name in ("a.png", "b.png"):
            MessageAttachment.objects.create(
                message=self.direct_message, kind="image", original_name=name,
                file=ContentFile(content, name=name), size=len(content),
            )
        MessageAttachment.objects.create(
            message=self.direct_message, kind="file", original_name="note.txt",
            file="test/note.txt", size=42,
        )
        self.go(self.direct)
        self.menu('[data-open-gallery="media"]')
        self.visible("#chatMediaGallery")
        self.expect(self.page.locator("#chatGalleryItems .chat-gallery-card")).to_have_count(2)
        self.page.locator("#chatGalleryItems [data-lightbox-image]").first.click()
        self.visible("#imageViewer")
        self.expect(self.page.locator("#imageViewerCount")).to_have_text("1 / 2")
        self.click("#imageViewerNext")
        self.expect(self.page.locator("#imageViewerCount")).to_have_text("2 / 2")
        self.expect(self.page.locator("#imageViewerNext")).to_be_disabled()
        self.click("#imageViewerPrev")
        self.expect(self.page.locator("#imageViewerCount")).to_have_text("1 / 2")
        self.click("#imageViewerClose")
        self.hidden("#imageViewer")
        self.click('[data-gallery-kind="files"]')
        self.expect(self.page.locator("#chatGalleryItems")).to_contain_text("note.txt")
        self.expect(self.page.locator("#chatGalleryItems [data-gallery-download]")).to_have_count(1)
        self.click("#chatGalleryClose")
        self.hidden("#chatMediaGallery")
        self.direct.protect_content = True
        self.direct.save(update_fields=["protect_content"])
        self.go(self.direct)
        self.menu('[data-open-gallery="media"]')
        self.expect(self.page.locator("#chatGalleryItems .chat-gallery-card")).to_have_count(2)
        self.expect(self.page.locator("#chatGalleryItems [data-gallery-download]")).to_have_count(0)
        self.page.locator("#chatGalleryItems [data-lightbox-image]").first.click()
        self.hidden("#imageViewerDownload")
        self.click("#imageViewerClose")
        self.click("#chatGalleryClose")

    def test_platform_admin_panel_and_report_flow(self):
        from apps.accounts.two_factor import encrypt_secret
        import pyotp

        self.owner.platform_role = User.PlatformRole.OWNER
        self.owner.two_factor_secret = encrypt_secret(pyotp.random_base32())
        self.owner.save(update_fields=["platform_role","two_factor_secret"])
        reported = Message.objects.create(chat=self.direct,sender=self.peer,text="Reportable message")
        self.go(self.direct)
        self.page.locator(f'.message[data-message-id="{reported.pk}"]').click(button="right")
        self.click('[data-message-action="report"]')
        self.visible("#reportDialog[open]")
        self.expect(self.page.locator("#reportDialog .report-target")).to_contain_text(f"Сообщение #{reported.pk}")
        self.page.locator('#reportDialog select[name="reason"]').select_option("spam")
        self.page.locator('#reportDialog textarea[name="details"]').fill("Browser report")
        self.page.get_by_role("button", name="Отправить жалобу").click()
        self.hidden("#reportDialog")
        self.expect(self.page.locator("#toast")).to_have_text("Жалоба отправлена.")
        self.expect(self.page).to_have_url(self.live_server_url + reverse("messenger:direct_address", args=[self.peer.username]))
        self.page.goto(self.live_server_url + reverse("administration:my_reports"), wait_until="domcontentloaded")
        self.expect(self.page.get_by_role("heading",name="Мои жалобы")).to_be_visible()
        self.go()
        self.click("#profileMenuButton")
        self.click("#platformAdminEntry")
        self.expect(self.page.get_by_role("heading",name="Обзор",exact=True)).to_be_visible()
        self.page.locator(".platform-sidebar nav").get_by_role("link",name="Жалобы",exact=True).click()
        report_link = self.page.get_by_role("link", name=re.compile(r"^Открыть жалобу #\d+$"))
        self.expect(report_link).to_have_count(1)
        report_link.click()
        self.expect(self.page.locator(".platform-evidence")).to_contain_text("Reportable message")
        self.page.get_by_text("Удалить сообщение", exact=True).click()
        delete_form = self.page.locator('form:has(input[name="action"][value="delete_message"])')
        delete_form.locator('textarea[name="reason"]').fill("Confirmed spam")
        delete_form.get_by_role("button", name="Удалить и закрыть жалобу", exact=True).click()
        self.expect(self.page.locator(".platform-status")).to_have_text("Решена")
        self.page.locator(".platform-sidebar nav").get_by_role("link",name="Пользователи",exact=True).click()
        self.page.locator('input[name="q"]').fill("peer")
        self.page.get_by_role("button",name="Найти").click()
        self.page.locator(".platform-table-wrap tbody a").first.click()
        self.page.locator('form:has(button[value="suspend"]) input[name="reason"]').fill("Browser moderation")
        self.click('button[value="suspend"]')
        self.visible('button[value="restore"]')
        self.page.locator('form:has(button[value="restore"]) input[name="reason"]').fill("Appeal accepted")
        self.click('button[value="restore"]')
        self.visible('button[value="suspend"]')
        self.page.locator(".platform-sidebar nav").get_by_role("link",name="Журнал действий").click()
        self.expect(self.page.locator(".platform-table-wrap")).to_contain_text("delete_reported_message")
        self.expect(self.page.locator(".platform-table-wrap")).to_contain_text("Browser moderation")
        self.assertFalse(Message.objects.filter(pk=reported.pk,is_deleted=False).exists())

    def test_durable_text_outbox_survives_tab_close_and_concurrent_tabs(self):
        from .models import MessageSendReceipt

        self.go(self.direct)
        send_url = self.live_server_url + reverse("messenger:send_message", args=[self.direct.pk])
        self.context.route(send_url, lambda route: route.abort())
        self.page.locator("#messageInput").fill("Durable queue test")
        self.click("#sendButton")
        self.expect(self.page.locator("#pendingTextMessages")).to_contain_text("Durable queue test")
        self.expect(self.page.locator("#pendingTextMessages")).to_contain_text("сохранены на этом устройстве")
        self.expect(self.page.locator("#pendingTextMessages")).to_contain_text("Ожидает повторной отправки")
        self.page.close()
        self.page = self.context.new_page()
        self.go(self.direct)
        self.expect(self.page.locator("#pendingTextMessages")).to_contain_text("Durable queue test")
        second = self.context.new_page()
        second.goto(self.live_server_url + reverse("messenger:chat", args=[self.direct.pk]))
        self.expect(second.locator("#pendingTextMessages")).to_contain_text("Durable queue test")
        self.context.unroute(send_url)
        self.page.bring_to_front()
        self.expect(self.page.locator(".message__text").last).to_have_text("Durable queue test", timeout=30000)
        self.expect(self.page.locator("#pendingTextMessages")).to_be_hidden()
        second.bring_to_front()
        self.expect(second.locator("#pendingTextMessages")).to_be_hidden(timeout=15000)
        self.assertEqual(Message.objects.filter(chat=self.direct, text="Durable queue test").count(), 1)
        self.assertEqual(MessageSendReceipt.objects.filter(sender=self.owner).count(), 1)
        second.close()

    def test_desktop_footer_follows_composer_height(self):
        self.go(self.direct)
        def aligned():
            self.page.wait_for_function("""() => {
                const footer = document.querySelector("#desktopChatSidebar > .sidebar__footer");
                const composer = document.querySelector("#messageForm");
                if (!footer || !composer) return false;
                const a = footer.getBoundingClientRect(), b = composer.getBoundingClientRect();
                return Math.abs(a.top - b.top) <= 1 && Math.abs(a.height - b.height) <= 1
                    && Math.abs(a.bottom - b.bottom) <= 1;
            }""")
        aligned()
        initial = self.page.locator("#messageForm").bounding_box()["height"]
        self.page.locator("#messageInput").fill("One\nTwo\nThree\nFour\nFive")
        self.page.wait_for_function("(h) => document.querySelector('#messageForm').getBoundingClientRect().height > h + 10", arg=initial)
        aligned()
        self.page.locator("#messageInput").fill("")
        self.page.wait_for_function("(h) => Math.abs(document.querySelector('#messageForm').getBoundingClientRect().height - h) <= 1", arg=initial)
        aligned()
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.hidden("#desktopChatSidebar")
        self.page.set_viewport_size({"width": 1360, "height": 900})
        aligned()

    def test_desktop_sidebar_width_is_applied_before_late_scripts(self):
        self.go(self.direct)
        separator = self.page.locator("#desktopSidebarResizer")
        sidebar = self.page.locator("#desktopChatSidebar")
        separator.focus()
        separator.press("Home")
        self.expect(separator).to_have_attribute("aria-valuenow", "280")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 280, delta=1)

        # Simulate a slow/unavailable end-of-body layout controller. The
        # next chat must already have the saved width even without that JS.
        script_url = re.compile(r"/static/js/desktop-ui\.js(?:\?.*)?$")
        self.page.route(script_url, lambda route: route.abort())
        self.click(f'#chatList a[data-chat-id="{self.group.pk}"]')
        self.page.wait_for_load_state("domcontentloaded")
        self.visible(".conversation--chat")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 280, delta=1)
        self.assertEqual(self.page.evaluate("""() =>
            document.documentElement.style.getPropertyValue("--sg-desktop-sidebar")"""), "280px")

        self.page.unroute(script_url)
        self.page.reload(wait_until="domcontentloaded")
        self.expect(separator).to_have_attribute("aria-valuenow", "280")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 280, delta=1)
        separator.press("End")
        self.expect(separator).to_have_attribute("aria-valuenow", "520")
        self.click(f'#chatList a[data-chat-id="{self.direct.pk}"]')
        self.page.wait_for_load_state("domcontentloaded")
        self.expect(separator).to_have_attribute("aria-valuenow", "520")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 520, delta=1)
        separator.press("Enter")
        self.assertEqual(self.page.evaluate("""() =>
            document.documentElement.style.getPropertyValue("--sg-desktop-sidebar")"""), "")

    def test_desktop_workspace_and_resizable_chat_list(self):
        self.go()
        self.visible("#desktopSidebarResizer")
        self.expect(self.page.locator("#desktopNewChat")).to_have_count(0)
        self.hidden("#mobileSearchToggle")
        self.hidden("#sidebarComposeButton")
        self.visible(".conversation-empty-hint")
        self.expect(self.page.get_by_role("link", name="Начать переписку", exact=True)).to_have_count(0)
        separator = self.page.locator("#desktopSidebarResizer")
        sidebar = self.page.locator("#desktopChatSidebar")
        before = sidebar.bounding_box()["width"]
        separator.focus()
        separator.press("ArrowRight")
        self.assertGreater(sidebar.bounding_box()["width"], before)
        separator.press("End")
        self.expect(separator).to_have_attribute("aria-valuenow", "520")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 520, delta=2)
        self.go(self.direct)
        self.visible(".sidebar")
        self.visible(".conversation--chat")
        self.hidden(".mobile-back")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], 520, delta=2)
        self.visible("#messageInput")
        self.visible("#sendOptionsToggle")
        self.visible('#messageForm [data-compose-panel="format"]')
        self.hidden("#mobileComposerToggle")
        self.page.locator("#messageInput").fill("Desktop layout test")
        self.click("#sendButton")
        self.expect(self.page.locator(".message__text").last).to_have_text("Desktop layout test")
        # Mouse dragging, persistence and reset use the same bounded sizing path.
        box = separator.bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        self.page.mouse.move(box["x"] - 55, box["y"] + box["height"] / 2, steps=6)
        self.page.mouse.up()
        resized = sidebar.bounding_box()["width"]
        self.assertLess(resized, 520)
        self.assertGreaterEqual(resized, 280)
        self.page.reload(wait_until="domcontentloaded")
        self.assertAlmostEqual(sidebar.bounding_box()["width"], resized, delta=2)
        separator.dblclick()
        self.assertLess(sidebar.bounding_box()["width"], resized)
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.hidden("#desktopSidebarResizer")
        self.hidden("#desktopNewChat")
        self.hidden(".sidebar")
        self.visible(".mobile-back")
        self.visible("#mobileComposerToggle")
        self.page.set_viewport_size({"width": 1360, "height": 900})
        self.visible("#desktopSidebarResizer")
        self.visible("#sendOptionsToggle")
        self.hidden("#mobileComposerToggle")

    def test_mobile_workspace_navigation_and_composer(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go()
        self.visible(".mobile-chat-title")
        self.hidden("#chatFilter")
        self.hidden(".conversation--empty")
        self.expect(self.page.locator("#sidebarComposeButton, #sidebarComposeMenu")).to_have_count(0)
        self.expect(self.page.locator(".sidebar")).to_have_css("display", "flex")
        self.assertLessEqual(self.page.locator(".app-shell").bounding_box()["width"], 390)
        self.click("#mobileSearchToggle")
        self.visible("#chatFilter")
        self.page.locator("#chatFilter").fill("peer")
        self.visible("#sidebarGlobalSearch")
        self.click("#mobileSearchToggle")
        self.hidden("#chatFilter")
        self.hidden("#sidebarGlobalSearch")
        self.click("#profileMenuButton")
        self.click('#profileMenu [data-community-open="group"]')
        self.visible("#communityWizard")
        self.page.locator("#communityWizard [data-community-close]:visible").first.click()
        self.hidden("#communityWizard")
        self.click("#profileMenuButton")
        self.expect(self.page.locator("#profileMenu")).to_have_class(re.compile(r"\bis-open\b"))
        self.expect(self.page.locator("#profileMenu .sidebar__footer")).to_have_count(1)
        self.click('#profileMenu [data-open-settings="main"]')
        self.visible("#telegramSettings")
        self.expect(self.page.locator(".tg-settings-window")).to_have_css("border-radius", "0px")
        self.page.locator("#telegramSettings [data-settings-close]:visible").first.click()
        self.hidden("#telegramSettings")
        self.page.goto(self.live_server_url + reverse("messenger:chat", args=[self.direct.pk]),
                       wait_until="domcontentloaded")
        self.hidden(".sidebar")
        self.visible(".mobile-back")
        self.visible("#messageInput")
        self.visible("#mobileComposerToggle")
        self.hidden("#sendOptionsToggle")
        self.click("#mobileComposerToggle")
        self.visible("#mobileComposerTools")
        self.visible("#sendOptionsToggle")
        self.visible('#mobileComposerTools [data-compose-panel="format"]')
        self.visible('.composer__field [data-open-stickers][data-sticker-send="true"]')
        self.click("#mobileComposerToggle")
        self.hidden("#mobileComposerTools")
        self.page.locator("#messageInput").fill("Mobile test")
        self.click("#sendButton")
        self.expect(self.page.locator(".message__text").last).to_have_text("Mobile test")
        self.click(".conversation-header__identity")
        self.visible("#userProfileOverlay")
        self.expect(self.page.locator(".user-profile-overlay > .tg-profile")).to_have_css("border-radius", "0px")
        self.click("#userProfileClose")
        self.hidden("#userProfileOverlay")
        self.click(".mobile-back")
        self.visible("#profileMenuButton")
        self.expect(self.page.locator("#sidebarComposeButton, #sidebarComposeMenu")).to_have_count(0)
        self.page.set_viewport_size({"width": 1360, "height": 900})
        self.visible("#chatFilter")
        self.hidden("#sidebarComposeButton")
        self.expect(self.page.locator(".sidebar > .sidebar__footer")).to_have_count(1)

    def _comrade_action(self, actor, action, person, **values):
        client = Client()
        client.force_login(actor)
        response = client.post(reverse(f"messenger:{action}", args=[person.username]),
                               {"account_id": actor.pk, **values}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])

    def _make_comrades(self, person, alias=""):
        self._comrade_action(self.owner, "add_contact", person)
        self._comrade_action(person, "accept_comrade", self.owner)
        if alias:
            self._comrade_action(self.owner, "rename_contact", person, alias=alias)

    def test_desktop_contacts_overlay_keeps_chat_and_opens_selected_contact(self):
        self._make_comrades(self.peer, alias="Алексей")
        self._make_comrades(self.other)
        other_chat = get_or_create_direct_chat(self.owner, self.other)
        self.go(self.direct)
        current_url = self.page.url
        self.expect(self.page.locator("#desktopNewChat, #sidebarComposeButton, #sidebarComposeMenu")).to_have_count(0)
        draft = self.page.locator("#messageInput")
        draft.fill("Несохранённый текст")
        self.click("#profileMenuButton")
        self.click("#contactsDrawerEntry")
        self.visible("#contactsDialog[open]")
        self.hidden("#profileMenu.is-open")
        self.expect(self.page).to_have_url(current_url)
        self.visible('.contact-list-row button:has-text("Алексей")')
        self.click("#contactsAdd")
        search = self.page.locator("#peopleSearchInput")
        self.expect(search).to_be_focused()
        search.fill("алексей")
        self.expect(self.page.get_by_role("heading", name="Мои товарищи")).to_be_visible()
        self.click('[aria-label="Профиль @peer"]')
        self.visible("#userProfileOverlay")
        self.hidden("#contactsDialog")
        self.expect(self.page).to_have_url(current_url)
        self.click("#userProfileMore")
        self.click("#userProfileRenameContact")
        self.page.locator("#userProfileAliasInput").fill("Александр")
        self.click("#userProfileAliasSave")
        self.expect(self.page.locator("#userProfileName")).to_have_text("Александр")
        self.click("#userProfileClose")
        self.visible("#contactsDialog[open]")
        self.expect(search).to_have_value("алексей")
        self.visible(".contacts-empty:visible")
        search.press("Escape")
        self.expect(search).to_have_value("")
        self.visible('.contact-list-row button:has-text("Александр")')
        search.press("Escape")
        self.hidden("#contactsDialog")
        self.expect(self.page.locator("#profileMenuButton")).to_be_focused()
        self.expect(draft).to_have_value("Несохранённый текст")
        self.expect(self.page).to_have_url(current_url)
        self.click("#profileMenuButton")
        self.click("#contactsDrawerEntry")
        self.visible("#contactsDialog[open]")
        self.page.mouse.click(10, 10)
        self.hidden("#contactsDialog")
        self.expect(draft).to_have_value("Несохранённый текст")
        self.click("#profileMenuButton")
        self.click("#contactsDrawerEntry")
        self.click('.contact-list-row button:has-text("@other")')
        self.expect(self.page).to_have_url(self.live_server_url + reverse("messenger:direct_address", args=[self.other.username]))
        self.hidden("#contactsDialog")
        self.visible(".conversation--chat")

    def test_mobile_comrades_sheet_requests_and_browser_back(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go()
        self.click("#profileMenuButton")
        self.click("#contactsDrawerEntry")
        self.visible(".contacts-empty:visible")
        box = self.page.locator("#contactsDialog").bounding_box()
        self.assertAlmostEqual(box["width"], 390, delta=1)
        self.assertAlmostEqual(box["y"] + box["height"], 844, delta=1)
        self.click("#contactsAdd")
        search = self.page.locator("#peopleSearchInput")
        search.fill("@other")
        self.expect(self.page.get_by_role("heading", name="Другие пользователи")).to_be_visible()
        self.click('[aria-label="Отправить заявку: @other"]')
        self.expect(self.page.get_by_role("heading", name="Исходящие заявки")).to_be_visible()
        self.expect(self.page).to_have_url(self.live_server_url + reverse("messenger:home"))
        search.press("Escape")
        self.click('[data-contacts-filter="outgoing"]')
        self.visible('[aria-label="Отменить заявку: @other"]')
        self.click('[data-contacts-section="outgoing"] a[data-user-profile]')
        self.visible("#userProfileOverlay")
        self.click("#userProfileMore")
        self.expect(self.page.locator("#userProfileMenuContactLabel")).to_have_text("Отменить заявку")
        self.click("#userProfileMenuContact")
        self.expect(self.page.locator("#userProfileMenuContactLabel")).to_have_text("Добавить в товарищи")
        self.click("#userProfileClose")
        self.expect(self.page.locator('[data-contacts-section="outgoing"]:visible')).to_contain_text("Нет исходящих заявок.")

        self._comrade_action(self.other, "add_contact", self.owner)
        self._comrade_action(self.peer, "add_contact", self.owner)
        # Reopening fetches the latest list without navigating away.
        self.page.go_back()
        self.hidden("#contactsDialog")
        self.visible("#profileMenuButton")
        self.expect(self.page).to_have_url(self.live_server_url + reverse("messenger:home"))
        self.click("#profileMenuButton")
        self.click("#contactsDrawerEntry")
        self.click('[data-contacts-filter="incoming"]')
        self.click('[aria-label="Отклонить заявку: @peer"]')
        self.hidden('[aria-label="Отклонить заявку: @peer"]')
        self.click('[aria-label="Принять заявку: @other"]')
        self.expect(self.page.locator('[data-contacts-section="incoming"]:visible')).to_contain_text("Нет входящих заявок.")
        self.click('[data-contacts-filter="all"]')
        self.visible('.contact-list-row button:has-text("@other")')
        self.click('[aria-label="Удалить из товарищей: @other"]')
        self.expect(self.page.locator('[data-contacts-section="all"]:visible')).to_contain_text("Пока нет товарищей")
        self.click("#contactsClose")
        self.hidden("#contactsDialog")

    def test_archive_has_no_help_or_secondary_copy(self):
        archive_url = self.live_server_url + reverse("messenger:home") + "?archived=1"
        for width, height in ((1360, 900), (390, 844)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.goto(archive_url, wait_until="domcontentloaded")
                self.visible(".archive-page-heading")
                self.visible(".chat-empty strong")
                for removed_text in (
                    "Чатов: 0 · Непрочитанных: 0",
                    "Здесь появятся чаты, которые вы отправите в архив.",
                    "Откройте переписку в списке слева.",
                ):
                    self.expect(self.page.get_by_text(removed_text, exact=True)).to_have_count(0)
                self.click("#archiveFolderMenuButton")
                self.visible("#archiveFolderContext")
                self.expect(self.page.locator("#archiveHelpDialog, [data-archive-command='help']")).to_have_count(0)
                self.visible('#archiveFolderContext [data-archive-command="read_all"]')
                self.visible('#archiveFolderContext [data-archive-command="select"]')
                self.click('#archiveFolderContext [data-open-settings="archive"]')
                self.visible("#telegramSettings")

        ChatParticipant.objects.filter(chat=self.direct, user=self.owner).update(is_archived=True)
        self.page.goto(archive_url, wait_until="domcontentloaded")
        self.visible(f'#chatList [data-chat-id="{self.direct.pk}"]')
        self.expect(self.page.locator("#archiveHeadingCount")).to_have_count(0)

    def test_native_select_colors_follow_account_theme(self):
        from apps.accounts.two_factor import encrypt_secret
        import pyotp

        self.owner.platform_role = User.PlatformRole.OWNER
        self.owner.two_factor_secret = encrypt_secret(pyotp.random_base32())
        self.owner.save(update_fields=["platform_role", "two_factor_secret"])
        pages = [
            (reverse("administration:user_detail", args=[self.peer.pk]), 'select[name="role"]'),
            (reverse("administration:users"), 'select[name="status"]'),
            (reverse("administration:submit_report", args=["user", self.peer.pk]), 'select[name="reason"]'),
        ]
        for theme, ink, surface in (
            ("dark", "rgb(238, 229, 216)", "rgb(33, 29, 26)"),
            ("light", "rgb(42, 36, 29)", "rgb(255, 250, 241)"),
        ):
            User.objects.filter(pk=self.owner.pk).update(theme=theme)
            for path, selector in pages:
                with self.subTest(theme=theme, path=path):
                    self.page.goto(self.live_server_url + path, wait_until="domcontentloaded")
                    control = self.page.locator(selector)
                    self.expect(control).to_be_visible()
                    self.expect(control).to_have_css("color-scheme", theme)
                    self.expect(control).to_have_css("background-color", surface)
                    for option in control.locator("option").all():
                        self.expect(option).to_have_css("color", ink)
                        self.expect(option).to_have_css("background-color", surface)

    def test_contact_alias_and_channel_post_view_counter(self):
        from .models import ChannelPostView

        self._make_comrades(self.peer)
        self.go(query="?profile=peer")
        self.visible("#userProfileOverlay")
        self.click("#userProfileMore")
        self.click("#userProfileRenameContact")
        self.page.locator("#userProfileAliasInput").fill("Личное имя")
        self.click("#userProfileAliasSave")
        self.expect(self.page.locator("#userProfileName")).to_have_text("Личное имя")
        self.visible("#userProfileOriginalNameRow")
        self.click("#userProfileClose")
        self.expect(self.page.locator(f'#chatList [data-chat-id="{self.direct.pk}"] strong')).to_have_text("Личное имя")
        self.go(self.direct)
        self.expect(self.page.locator(".conversation-header__text strong")).to_have_text("Личное имя")
        self.click(".conversation-header__identity")
        self.click("#userProfileMore")
        self.click("#userProfileRenameContact")
        self.click("#userProfileAliasReset")
        self.expect(self.page.locator("#userProfileName")).to_have_text("peer")
        self.hidden("#userProfileOriginalNameRow")

        post = Message.objects.create(chat=self.channel, sender=self.owner, text="Просмотры канала")
        self.go(self.channel)
        count = self.page.locator(f'#message-{post.pk} [data-channel-view-count]')
        self.expect(count).to_have_text("1", timeout=15000)
        self.page.reload(wait_until="domcontentloaded")
        self.expect(count).to_have_text("1", timeout=15000)
        self.assertEqual(ChannelPostView.objects.filter(post=post).count(), 1)
        self.manage()
        self.click('[data-community-settings-open="statistics"]')
        self.visible("#communityStatsChannel")
        self.expect(self.page.locator('[data-channel-stat="views"]')).to_have_text("1")
        self.expect(self.page.locator('[data-channel-stat="reach"]')).to_have_text("1")
        self.expect(self.page.locator("#communityStatsViews .community-stats-chart-row")).to_have_count(7)

    def test_selected_text_quote_survives_sending_and_reload(self):
        self.go(self.direct)
        source = self.page.locator(f'#message-{self.direct_message.pk} .message__text')
        source.evaluate("""element => {
            const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
            const node = walker.nextNode();
            const start = node.textContent.indexOf("direct");
            const range = document.createRange();
            range.setStart(node, start);
            range.setEnd(node, start + 6);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
        }""")
        source.dispatch_event("contextmenu", {"clientX": 700, "clientY": 300, "button": 2})
        self.visible('[data-message-action="quote"]')
        self.page.wait_for_function("""() => {
            const menu = document.getElementById("messageContextMenu").getBoundingClientRect();
            const action = document.querySelector('[data-message-action="quote"]').getBoundingClientRect();
            return menu.top >= -1 && menu.left >= -1 &&
                menu.bottom <= innerHeight + 1 && menu.right <= innerWidth + 1 &&
                action.top >= 0 && action.bottom <= innerHeight;
        }""")
        self.click('[data-message-action="quote"]')
        self.expect(self.page.locator("#composerReplyPreview")).to_have_text("direct")
        self.page.locator("#messageInput").fill("Reply with a quote")
        self.click("#sendButton")
        self.expect(self.page.locator(".message-reply-quote")).to_have_text("direct")
        self.hidden("#composerReply")
        self.page.reload(wait_until="domcontentloaded")
        self.expect(self.page.locator(".message-reply-quote")).to_have_text("direct")

    def test_common_group_avatars_and_fallbacks(self):
        from apps.accounts.test_avatar_history import picture

        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=storage))
        self.group.avatar.save("shared-avatar.png", picture("shared-avatar.png", "blue"), save=True)
        other = Chat.objects.create(type=Chat.Type.GROUP, title="Без фото")
        for user in (self.owner, self.peer):
            ChatParticipant.objects.create(chat=other, user=user)
        for width, height in ((1360, 900), (390, 844)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                self.go(query="?profile=peer")
                self.click("#userProfileCommonGroups summary")
                groups = self.page.locator("#userProfileCommonGroupsList")
                photo = groups.get_by_role("link", name="UI test group", exact=True)
                image = photo.locator("img")
                self.expect(image).to_have_attribute("src", self.group.avatar.url)
                self.page.wait_for_function(
                    '() => document.querySelector("#userProfileCommonGroupsList img")?.naturalWidth > 0'
                )
                fallback = groups.get_by_role("link", name="Без фото", exact=True)
                self.expect(fallback.locator(".tg-peer-group-avatar")).to_have_text("БЕ")
                self.expect(fallback.locator("img")).to_have_count(0)

    def test_profile_more_menu_stays_inside_sheet_and_scrolls(self):
        from apps.accounts.comrades import change_comradeship

        change_comradeship(self.owner, self.peer, "request")
        change_comradeship(self.peer, self.owner, "accept")
        for width, height in ((1360, 490), (390, 844), (320, 420)):
            with self.subTest(width=width, height=height):
                self.page.set_viewport_size({"width": width, "height": height})
                self.go(query="?profile=peer")
                self.click("#userProfileMore")
                menu = self.page.locator("#userProfileMoreMenu")
                self.expect(menu).to_be_visible()

                def assert_inside_sheet():
                    self.page.wait_for_function("""() => {
                        const menu = document.getElementById("userProfileMoreMenu");
                        const sheet = menu.closest(".tg-profile");
                        const rect = menu.getBoundingClientRect();
                        const bounds = sheet.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0
                            && rect.left >= Math.max(0, bounds.left) + 6
                            && rect.right <= Math.min(innerWidth, bounds.right) - 6
                            && rect.top >= Math.max(0, bounds.top) + 6
                            && rect.bottom <= Math.min(innerHeight, bounds.bottom) - 6;
                    }""")

                assert_inside_sheet()
                self.click("#userProfileAutoDelete")
                self.visible("#userProfileTimerOptions")
                assert_inside_sheet()
                final_item = menu.locator("#userProfileMenuBlock")
                final_item.scroll_into_view_if_needed()
                self.assertTrue(final_item.evaluate("""item => {
                    const r = item.getBoundingClientRect();
                    const m = item.closest(".tg-peer-menu").getBoundingClientRect();
                    return r.top >= m.top && r.bottom <= m.bottom;
                }"""))
                assert_inside_sheet()
                self.page.keyboard.press("Escape")
                self.hidden("#userProfileMoreMenu")
                self.visible("#userProfileOverlay")

    def test_foreign_profile_controls(self):
        self.go(query="?profile=peer")
        self.visible("#userProfileOverlay")
        self.visible("#userProfileMessage")
        self.visible("#userProfileMute")
        self.visible("#userProfileContact")
        self.visible("#userProfileCommonGroups")
        self.expect(self.page.locator("#userProfileCommonGroupsLabel")).to_have_text("1 общая группа")
        self.click("#userProfileCommonGroups summary")
        self.expect(self.page.locator("#userProfileCommonGroupsList").get_by_role("link", name="UI test group", exact=True)).to_be_visible()
        self.click("#userProfileContact")
        self.expect(self.page.locator("#userProfileContactLabel")).to_have_text("Отменить заявку")
        self.click("#userProfileMute")
        self.click('#userProfileMuteMenu [data-peer-mute="forever"]')
        self.expect(self.page.locator("#userProfileMuteLabel")).to_have_text("Без звука")
        self.click("#userProfileMore")
        self.click("#userProfileAutoDelete")
        self.click('#userProfileTimerOptions [data-peer-timer="86400"]')
        self.expect(self.page.locator("#userProfileAutoDeleteLabel")).to_have_text("Автоудаление · 1 день")
        self.click("#userProfileMore")
        self.click("#userProfileProtection")
        self.expect(self.page.locator("#userProfileProtectionLabel")).to_have_text("Разрешить копирование")
        self.click("#userProfileBlock")
        self.expect(self.page.locator("#userProfileBlockLabel")).to_have_text("Разблокировать")
        self.click("#userProfileBlock")
        self.expect(self.page.locator("#userProfileBlockLabel")).to_have_text("Заблокировать")
        self.click("#userProfileMore")
        self.visible("#userProfileReport")
        self.page.keyboard.press("Escape")
        self.hidden("#userProfileMoreMenu")
        self.visible("#userProfileOverlay")
        self.click("#userProfileClose")
        self.hidden("#userProfileOverlay")
        self.go(query="?profile=other")
        self.visible("#userProfileMessage")
        self.hidden("#userProfileMute")
        self.hidden("#userProfileCommonGroups")
        self.click("#userProfileMore")
        self.hidden("#userProfileAutoDelete")
        self.hidden("#userProfileProtection")

    def test_two_factor_enrollment_and_recovery_login(self):
        import pyotp

        self.go(query="?settings=privacy")
        settings_url = self.page.url
        self.page.evaluate("window.securityDialogTestDocument = true")
        window = self.page.locator("#telegramSettings .tg-settings-window").element_handle()
        self.click('[data-settings-target="security-factor"]')
        self.visible('[data-settings-screen="security-factor"]')
        self.expect(self.page.locator("#settingsTopbarTitle")).to_have_text("Двухфакторная аутентификация")
        self.assertTrue(window.evaluate("element => element === document.querySelector('#telegramSettings .tg-settings-window')"))
        self.page.locator('[data-settings-screen="security-factor"] input[name="password"]').fill("Password-1945!")
        self.page.get_by_role("button",name="Настроить двухфакторную защиту").click()
        self.visible("#totpSetupSecret")
        secret = self.page.locator("#totpSetupSecret").input_value()
        self.page.locator('input[name="otp"]').fill(pyotp.TOTP(secret).now())
        self.page.get_by_role("button",name="Включить защиту").click()
        self.visible("#recoveryCodes")
        codes = self.page.locator("#recoveryCodes").inner_text().split()
        self.assertEqual(len(codes),10)
        self.page.get_by_role("button",name="Я сохранил коды").click()
        self.hidden('[data-settings-screen="security-factor"]')
        self.expect(self.page).to_have_url(settings_url)
        self.expect(self.page.locator("[data-account-security-factor-label]")).to_have_text("Включена")
        self.visible('[data-settings-screen="privacy"]')
        self.assertTrue(self.page.evaluate("window.securityDialogTestDocument"))
        self.expect(self.page.locator("#recoveryCodes")).to_have_count(0)
        self.page.goto(self.live_server_url + reverse("accounts:two_factor"))
        self.expect(self.page.locator("#recoveryRemaining")).to_have_text("10")
        self.context.clear_cookies()
        self.page.goto(self.live_server_url + reverse("accounts:login"))
        self.page.locator("#id_username").fill(self.owner.username)
        self.page.locator("#id_password").fill("Password-1945!")
        self.page.get_by_role("button",name="Войти",exact=True).click()
        self.expect(self.page).to_have_url(self.live_server_url + reverse("accounts:login_factor"))
        self.visible("#id_otp")
        self.expect(self.page.locator("#id_password")).to_have_count(0)
        self.page.locator("#id_otp").fill(codes[0])
        self.page.get_by_role("button",name="Подтвердить",exact=True).click()
        self.visible("#profileMenuButton")
        self.page.goto(self.live_server_url + reverse("accounts:two_factor"))
        self.expect(self.page.locator("#recoveryRemaining")).to_have_text("9")
        self.go(query="?settings=privacy")
        url = self.page.url
        self.click('[data-settings-target="security-factor"]')
        modal = self.page.locator('[data-settings-screen="security-factor"]:visible')
        modal.locator('input[name="password"]').fill("Password-1945!")
        modal.locator('input[name="otp"]').fill(codes[1])
        modal.get_by_role("button", name="Отключить защиту").click()
        self.expect(modal.get_by_role("button", name="Настроить двухфакторную защиту")).to_be_visible()
        self.page.keyboard.press("Escape")
        self.hidden('[data-settings-screen="security-factor"]')
        self.expect(self.page.locator("[data-account-security-factor-label]")).to_have_text("Выключена")
        self.expect(self.page).to_have_url(url)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_change_email_overlay_keeps_privacy_settings_open(self):
        from django.core import mail

        self.page.set_viewport_size({"width": 390, "height": 844})
        self.go(query="?settings=privacy")
        url = self.page.url
        self.page.evaluate("window.securityDialogTestDocument = true")
        self.click('[data-settings-target="security-email"]')
        modal = self.page.locator('[data-settings-screen="security-email"]:visible')
        self.expect(self.page.locator("#settingsTopbarTitle")).to_have_text("Электронная почта")
        self.expect(modal.locator(".tg-settings-password-form")).to_be_visible()
        self.expect(self.page.locator("#accountSecurityDialog")).to_have_count(0)
        modal.locator('input[name="email"]').fill("replacement@example.net")
        modal.locator('input[name="password"]').fill("Wrong-password")
        modal.get_by_role("button", name="Отправить ссылку").click()
        self.expect(modal.get_by_text("Неверный пароль.")).to_be_visible()
        self.expect(modal.locator('input[name="password"]')).to_have_value("")
        modal.locator('input[name="password"]').fill("Password-1945!")
        modal.get_by_role("button", name="Отправить ссылку").click()
        self.expect(modal.get_by_text("Ссылка отправлена.", exact=False)).to_be_visible()
        self.assertEqual(mail.outbox[-1].to, ["replacement@example.net"])
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.email, "owner@example.net")
        self.page.keyboard.press("Escape")
        self.hidden('[data-settings-screen="security-email"]')
        self.visible('[data-settings-screen="privacy"]')
        self.expect(self.page).to_have_url(url)
        self.assertTrue(self.page.evaluate("window.securityDialogTestDocument"))

    def test_notification_preferences_persist_after_reload(self):
        self.go(query="?settings=main")
        self.click('[data-settings-target="notifications"]')
        self.visible('[data-settings-screen="notifications"]')
        mention = '[data-notification-preference="mention"]'
        badge = '[data-notification-preference="badge"]'
        self.expect(self.page.locator(mention)).to_be_checked()
        # The native input is covered by its visible decorative track.
        # Exercise the associated label rather than forcing a hidden click.
        self.click('label:has(' + mention + ')')
        self.click('label:has(' + badge + ')')
        self.expect(self.page.locator(mention)).not_to_be_checked()
        status = self.page.locator("#notificationPreferencesStatus")
        self.expect(status).to_contain_text("Настройки синхронизируются")
        self.expect(status).to_have_css("padding-left", "22px")
        self.expect(status).to_have_css("padding-right", "22px")
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.notification_preferences["mention"])
        self.assertFalse(self.owner.notification_preferences["badge"])
        self.page.reload(wait_until="domcontentloaded")
        self.visible('[data-settings-screen="notifications"]')
        self.expect(self.page.locator(mention)).not_to_be_checked()
        self.expect(self.page.locator(badge)).not_to_be_checked()
        self.click("#settingsSectionBack")
        self.visible('[data-settings-screen="main"]')

    def test_data_settings_removed_and_folders_and_stickers_stay_in_drawer(self):
        for viewport in ({"width": 1360, "height": 900}, {"width": 390, "height": 844}):
            with self.subTest(viewport=viewport):
                self.page.set_viewport_size(viewport)
                self.go(query="?settings=main")
                self.visible("#telegramSettings")
                settings_links = self.page.locator("#telegramSettings .tg-settings-list .tg-settings-row__label")
                self.expect(settings_links).to_have_text([
                    "Конфиденциальность и безопасность", "Уведомления", "Настройки чатов",
                ])
                self.click("#telegramSettings .tg-settings-topbar [data-settings-close]")
                self.hidden("#telegramSettings")
                self.click("#profileMenuButton")
                drawer = self.page.locator("#profileMenu")
                self.expect(drawer.get_by_role("link", name="Папки чатов")).to_be_visible()
                self.expect(drawer.get_by_role("link", name="Наборы стикеров")).to_be_visible()

    def test_confirming_mark_all_read_does_not_reopen_dismissed_settings(self):
        incoming = Message.objects.create(chat=self.direct, sender=self.peer, text="Unread")
        row = self.page.locator(f"[data-chat-row][data-chat-id='{self.direct.pk}']")
        self.go(query="?settings=privacy")
        self.visible('[data-settings-screen="privacy"]')
        self.click("#telegramSettings .tg-settings-topbar [data-settings-close]")
        self.hidden("#telegramSettings")
        current_url = self.page.url
        self.assertNotIn("settings=", current_url)
        self.expect(row).to_have_attribute("data-chat-unread", "true")
        self.page.evaluate("window.markReadOriginalPage = true")
        read_url = self.live_server_url + reverse("messenger:mark_all_chats_read")
        with self.page.expect_response(lambda response: response.url == read_url and response.request.method == "POST") as posted:
            self.click("#markAllChatsReadForm button")
        self.assertEqual(posted.value.status, 200)
        self.expect(row).to_have_attribute("data-chat-unread", "false")
        self.expect(self.page).to_have_url(current_url)
        self.hidden("#telegramSettings")
        self.assertTrue(self.page.evaluate("window.markReadOriginalPage === true"))
        member = ChatParticipant.objects.get(chat=self.direct, user=self.owner)
        self.assertEqual(member.read_through_id, incoming.pk)

    def test_settings_sections_and_return_navigation(self):
        self.go(query="?settings=main")
        self.visible("#telegramSettings")
        self.click('[data-settings-target="privacy"]')
        self.visible('[data-settings-screen="privacy"]')
        for name in ("password","auto-delete","blocked","sessions","inactive"):
            self.click('[data-settings-target="' + name + '"]')
            self.visible('[data-settings-screen="' + name + '"]')
            self.click("#settingsSectionBack")
            self.visible('[data-settings-screen="privacy"]')
        self.click("#settingsSectionBack")
        self.visible('[data-settings-screen="main"]')
        self.click('[data-settings-target="chat"]')
        self.visible('[data-settings-screen="chat"]')
        self.click('[data-settings-target="archive"]')
        self.visible('[data-settings-screen="archive"]')
        self.click("#settingsSectionBack")
        self.visible('[data-settings-screen="chat"]')
        self.click("#settingsSectionBack")
        self.visible('[data-settings-screen="main"]')
        self.click("#settingsMenuButton")
        self.visible("#settingsMenu")
        self.click("#settingsMenuButton")
        self.hidden("#settingsMenu")
        self.click('#telegramSettings .tg-settings-topbar [data-settings-close]')
        self.hidden("#telegramSettings")

    def test_chat_header_menu_report_overlay_aligns_and_keeps_draft(self):
        from apps.administration.models import PlatformReport
        from .chat_links import chat_url

        for width, height in ((1360, 900), (390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            for chat, kind, target, label in (
                (self.direct, "user", self.peer.pk, "@peer"),
                (self.group, "community", self.group.pk, self.group.title),
                (self.channel, "community", self.channel.pk, self.channel.title),
            ):
                with self.subTest(width=width, chat=chat.type):
                    path = reverse("messenger:chat", args=[chat.pk])
                    self.page.goto(self.live_server_url + path, wait_until="domcontentloaded")
                    current_url = self.live_server_url + chat_url(chat, self.owner)
                    self.expect(self.page).to_have_url(current_url)
                    draft = self.page.locator("#messageInput")
                    draft.fill("Stay in this chat")
                    self.click("#chatMenuButton")
                    self.visible("#chatMenu")
                    menu = self.page.locator("#chatMenu")
                    report = menu.get_by_role("link", name="Пожаловаться")
                    self.expect(report).to_have_attribute("href", reverse("administration:submit_report", args=[kind, target]))
                    self.expect(report).to_have_css("display", "grid")
                    self.expect(report).to_have_css("text-decoration-line", "none")
                    self.expect(report).to_have_css("min-height", "39px" if width == 1360 else "44px")
                    self.expect(menu.locator("[data-report-open] + .chat-menu__separator + [data-clear-chat-history]")).to_be_visible()
                    alignment = menu.locator(".chat-menu__label:visible").evaluate_all("""labels => labels.map(label => ({
                        left: label.getBoundingClientRect().left,
                        align: getComputedStyle(label).textAlign,
                    }))""")
                    self.assertGreater(len(alignment), 10)
                    self.assertLess(max(item["left"] for item in alignment) - min(item["left"] for item in alignment), 1)
                    self.assertTrue(all(item["align"] in {"left", "start"} for item in alignment))
                    report.click()
                    self.visible("#reportDialog[open]")
                    self.hidden("#chatMenu")
                    self.expect(self.page).to_have_url(current_url)
                    self.expect(self.page.locator("#reportDialog .report-target")).to_have_text(label)
                    self.page.locator('#reportDialog select[name="reason"]').select_option("spam")
                    self.page.locator('#reportDialog textarea[name="details"]').fill(f"Test {chat.type}")
                    self.click('#reportDialog button[type="submit"]')
                    self.hidden("#reportDialog")
                    self.expect(self.page.locator("#toast")).to_have_text(
                        "Жалоба отправлена." if width == 1360 else "Жалоба уже отправлена."
                    )
                    self.expect(self.page).to_have_url(current_url)
                    self.expect(draft).to_have_value("Stay in this chat")
                    self.expect(self.page.locator("#chatMenuButton")).to_be_focused()
                    self.assertEqual(PlatformReport.objects.filter(
                        reporter=self.owner, kind=kind, target_id=target, details=f"Test {chat.type}",
                    ).count(), 1)

    def test_report_overlay_escape_does_not_close_peer_profile(self):
        self.go(self.direct)
        self.menu("[data-user-profile]")
        self.visible("#userProfileOverlay")
        self.click("#userProfileMore")
        self.click("#userProfileReport")
        self.visible("#reportDialog[open]")
        self.expect(self.page.locator("#reportDialog .report-target")).to_have_text("@peer")
        self.page.keyboard.press("Escape")
        self.hidden("#reportDialog")
        self.visible("#userProfileOverlay")

    def test_manager_editor_uses_picker_and_preserves_chat(self):
        from .models import ChatFolder

        self.page.set_viewport_size({"width":390,"height":844})
        self.go(query="?manage_folders=1")
        dialog = self.page.locator("#chatFoldersDialog")
        self.visible("#chatFoldersDialog")
        self.expect(dialog.get_by_role("heading",name="Рекомендуемые папки")).to_be_visible()
        original_url = self.page.url
        self.click("#chatFoldersNew")
        self.visible("#chatFoldersEditor")
        self.expect(self.page.locator("#chatFolderName")).to_be_focused()
        self.page.locator("#chatFolderName").fill("Работа")
        self.click("#chatFolderInclude")
        self.visible("#chatFolderPickerPane")
        self.hidden("#chatFoldersEditor")
        self.page.locator("input[data-folder-category='groups']").check()
        self.page.locator("#chatFolderSearch").fill("channel")
        self.page.get_by_role("checkbox",name="UI test channel",exact=False).check()
        self.click("#chatFolderPickerDone")
        self.expect(dialog.locator("#chatFolderIncludedSummary")).to_contain_text("UI test channel")
        self.page.keyboard.press("Escape")
        self.visible("#chatFolderConfirmPane")
        self.click("#chatFolderConfirmCancel")
        self.visible("#chatFoldersEditor")
        self.click("#chatFolderExclude")
        self.page.locator("input[data-folder-flag='exclude_muted']").check()
        self.page.keyboard.press("Escape")
        self.expect(dialog.locator("#chatFolderExcludedSummary")).not_to_contain_text("Без уведомлений")
        self.click("#chatFolderExclude")
        self.page.locator("input[data-folder-flag='exclude_archived']").check()
        self.page.locator("#chatFolderSearch").fill("group")
        self.page.get_by_role("checkbox",name="UI test group",exact=False).check()
        self.click("#chatFolderPickerDone")
        dialog.get_by_role("radio",name="Работа",exact=True).check()
        dialog.get_by_role("radio",name="Синий",exact=True).check()
        self.click("#chatFolderSave")
        self.visible("[data-folder-card-id]")
        folder = ChatFolder.objects.get(name="Работа",owner=self.owner)
        self.assertEqual(folder.categories,["groups"])
        self.assertEqual(folder.included_chat_ids,[self.channel.pk])
        self.assertEqual(folder.excluded_chat_ids,[self.group.pk])
        self.assertEqual(folder.icon,"💼")
        self.assertEqual(folder.color,5)
        self.assertFalse(folder.exclude_muted)
        self.assertTrue(folder.exclude_archived)
        self.expect(self.page).to_have_url(original_url)
        dialog.get_by_role("button",name="Добавить папку Личные",exact=True).click()
        personal = dialog.get_by_role("button",name="Изменить папку Личные",exact=True)
        self.expect(personal).to_be_visible()
        self.click("#chatFoldersReorder")
        dialog.get_by_role("button",name="Переместить выше: Личные").click()
        self.click("#chatFoldersReorderSave")
        self.expect(dialog).to_have_attribute("aria-busy","false")
        self.expect(dialog.locator("[data-folder-card-id]").first).to_contain_text("Личные")
        self.assertEqual(ChatFolder.objects.filter(owner=self.owner).first().name,"Личные")
        dialog.get_by_role("button",name="Действия с папкой Работа",exact=True).click()
        self.expect(dialog.get_by_role("button",name="Поделиться",exact=True)).to_have_count(0)
        dialog.get_by_role("button",name="Удалить",exact=True).click()
        self.visible("#chatFolderConfirmPane")
        self.click("#chatFolderConfirmCancel")
        self.visible("#chatFoldersListPane")
        dialog.get_by_role("button",name="Действия с папкой Работа",exact=True).click()
        dialog.get_by_role("button",name="Удалить",exact=True).click()
        self.click("#chatFolderDeleteConfirm")
        self.expect(dialog.locator(f'[data-folder-card-id="{folder.pk}"]')).to_have_count(0)
        self.assertFalse(ChatFolder.objects.filter(pk=folder.pk).exists())
        self.assertTrue(ChatParticipant.objects.filter(chat=self.channel,user=self.owner).exists())
        self.page.keyboard.press("Escape")
        self.hidden("#chatFoldersDialog")

    def test_group_wizard_refreshes_comrades_and_preserves_selection_across_search(self):
        from apps.accounts.comrades import change_comradeship

        self.go()
        candidate = '[data-member-row]:has(input[value="other"])'
        self.expect(self.page.locator(candidate)).to_have_count(0)
        change_comradeship(self.owner, self.other, "request")
        change_comradeship(self.other, self.owner, "accept")

        self.click("#profileMenuButton")
        self.click('[data-community-open="group"]')
        self.page.locator("#communityTitleInput").fill("Fresh comrades group")
        self.click("#communityDetailsNext")
        self.visible(candidate)
        self.click(candidate)
        self.expect(self.page.locator("#communitySelectedCount")).to_have_text("1 выбрано")

        with self.page.expect_response(lambda response: "candidates=1" in response.url and "q=peer" in response.url):
            self.page.locator("#communityMemberSearch").fill("peer")
        peer = '[data-member-row]:has(input[value="peer"])'
        self.visible(peer)
        self.hidden(candidate)
        self.click(peer)
        self.expect(self.page.locator("#communitySelectedCount")).to_have_text("2 выбрано")
        self.click("#communityCreateGroup")
        self.expect(self.page).to_have_url(re.compile(r"/group/"))
        group = Chat.objects.get(title="Fresh comrades group")
        self.assertEqual(set(group.participants.values_list("pk", flat=True)),
                         {self.owner.pk, self.other.pk, self.peer.pk})
