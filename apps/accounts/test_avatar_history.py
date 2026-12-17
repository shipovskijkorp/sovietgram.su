from io import BytesIO
from tempfile import TemporaryDirectory

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import AvatarHistory, User
from .privacy import set_privacy_rule


def picture(name, color):
    buffer = BytesIO()
    Image.new("RGB", (24, 24), color).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class RetiredAvatarHistoryTests(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=work.name))
        self.alice = User.objects.create_user("historyalice", "historyalice@example.net", "Password-1945!")
        self.bob = User.objects.create_user("historybob", "historybob@example.net", "Password-1945!")
        self.client.force_login(self.alice)
        self.alice.avatar.save("active.png", picture("active.png", "red"), save=True)

    def test_replacement_does_not_archive_previous_avatar(self):
        for ajax in (True, False):
            with self.subTest(ajax=ajax):
                previous_name, storage = self.alice.avatar.name, self.alice.avatar.storage
                data = {"username": self.alice.username, "first_name": "Alice",
                        "avatar": picture("new.png", "blue")}
                if not ajax:
                    data["email"] = self.alice.email
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(
                        reverse("accounts:profile"), data,
                        **({"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"} if ajax else {}),
                    )
                self.assertEqual(response.status_code, 200 if ajax else 302, response.content)
                self.alice.refresh_from_db()
                self.assertNotEqual(self.alice.avatar.name, previous_name)
                self.assertTrue(storage.exists(self.alice.avatar.name))
                self.assertFalse(storage.exists(previous_name))
                self.assertFalse(self.alice.avatar_history.exists())
                if ajax:
                    self.assertEqual(response.json()["profile_photos"], [
                        {"id": "current", "url": self.alice.avatar_url, "current": True}
                    ])

    def test_legacy_rows_are_preserved_but_routes_and_gallery_are_gone(self):
        legacy = AvatarHistory(user=self.alice, is_shared=True)
        legacy.image.save("legacy.png", picture("legacy.png", "green"), save=True)
        outsider = Client()
        outsider.force_login(self.bob)
        profile = reverse("accounts:public_profile", args=[self.alice.username])
        set_privacy_rule(self.alice, "profile_photo", "everyone")
        for client in (self.client, outsider):
            with self.subTest(owner=client is self.client):
                payload = client.get(profile, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
                self.assertNotIn("gallery_manage_url", payload)
                self.assertEqual(payload["profile_photos"], [
                    {"id": "current", "url": self.alice.avatar_url, "current": True}
                ])
                for path in ("/profile/avatar/history/", f"/profile/avatar/history/{legacy.pk}/image/",
                             f"/u/{self.alice.username}/photos/", f"/u/{self.alice.username}/photos/{legacy.pk}/"):
                    self.assertEqual(client.get(path).status_code, 404)
                self.assertEqual(client.post(f"/profile/avatar/history/{legacy.pk}/action/",
                                             {"account_id": self.alice.pk, "action": "delete"}).status_code, 404)
        self.assertNotContains(Client().get(profile), "/photos/")
        self.assertTrue(AvatarHistory.objects.filter(pk=legacy.pk).exists())
        self.assertTrue(legacy.image.storage.exists(legacy.image.name))
        set_privacy_rule(self.alice, "profile_photo", "nobody")
        payload = outsider.get(profile, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()
        self.assertEqual(payload["profile_photos"], [])
        self.assertEqual(payload["avatar_url"], "")
        self.assertEqual(outsider.get(self.alice.avatar_url).status_code, 404)

    def test_cleanup_keeps_a_file_referenced_in_legacy_export(self):
        previous_name = self.alice.avatar.name
        storage = self.alice.avatar.storage
        photo = AvatarHistory.objects.create(user=self.alice, image=previous_name)
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(reverse("accounts:remove_avatar"),
                                      HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(result.status_code, 200)
        self.alice.refresh_from_db()
        self.assertFalse(self.alice.avatar)
        self.assertTrue(storage.exists(previous_name))
        self.assertTrue(AvatarHistory.objects.filter(pk=photo.pk).exists())

    def test_removal_keeps_legacy_data_and_cleans_current_avatar(self):
        legacy = AvatarHistory(user=self.alice)
        legacy.image.save("legacy.png", picture("legacy.png", "green"), save=True)
        current, storage = self.alice.avatar.name, self.alice.avatar.storage
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(reverse("accounts:remove_avatar"),
                                      HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(result.status_code, 200)
        self.alice.refresh_from_db()
        self.assertFalse(self.alice.avatar)
        self.assertFalse(storage.exists(current))
        self.assertFalse(self.alice.avatar_history.filter(image=current).exists())
        self.assertTrue(self.alice.avatar_history.filter(pk=legacy.pk).exists())
        self.assertTrue(storage.exists(legacy.image.name))
        for route in ("accounts:profile", "accounts:storage", "messenger:home"):
            self.assertNotContains(self.client.get(reverse(route)), "История фотографий")
            self.assertNotContains(self.client.get(reverse(route)), "Управление фотографиями")
