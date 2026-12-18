from django.test import TestCase
from django.urls import reverse

from .models import User


class RemovedDataSettingsTests(TestCase):
    def test_storage_and_account_export_no_longer_serve_get_or_post(self):
        user = User.objects.create_user("testuser", "user@example.net", "Password-1945!", media_preload=False)
        self.client.force_login(user)
        for path in ("/settings/storage/", "/settings/export/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.post(path, {"account_id": user.pk, "media_preload": "on"}).status_code, 404)
        user.refresh_from_db()
        self.assertFalse(user.media_preload)
        self.assertContains(self.client.get(reverse("messenger:home")), 'data-media-preload="false"')
