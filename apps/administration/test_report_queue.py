from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pyotp
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.two_factor import encrypt_secret

from .models import PlatformAudit, PlatformReport


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SOVIETGRAM_BACKGROUND_MAINTENANCE=True,
)
class ReportQueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = User.objects.create_user(
            "reportmod", "reportmod@example.net", "Moderation-password!6",
            platform_role="moderator", two_factor_secret=encrypt_secret(pyotp.random_base32()),
        )
        cls.reporter = User.objects.create_user("testreporter", "reporter@example.net", "Member-password!6")

    def setUp(self):
        self.client.force_login(self.mod)
        self.queue = reverse("administration:reports")

    def make_report(self, target, label, *, kind="user", reason="spam", status="open", reporter=None):
        return PlatformReport.objects.create(
            reporter=reporter, target_id=target, target_label=label,
            kind=kind, reason=reason, status=status, details="Текст обращения",
        )

    def test_queue_filters_and_status_counts_stay_in_scope(self):
        chosen = self.make_report(80, "North project", reporter=self.reporter)
        self.make_report(81, "North channel", kind="community", reporter=self.reporter)
        self.make_report(82, "South project", reason="abuse", reporter=self.reporter)
        self.make_report(83, "North archived", status="dismissed", reporter=self.reporter)
        filters = {"q": "north", "kind": "user", "reason": "spam", "order": "newest"}
        response = self.client.get(self.queue, filters)
        self.assertEqual(list(response.context["rows"]), [chosen])
        self.assertContains(response, "North project")
        self.assertNotContains(response, "North channel")
        self.assertEqual({tab["value"]: tab["count"] for tab in response.context["report_tabs"]}, {
            "open": 1, "resolved": 0, "dismissed": 1, "all": 2,
        })
        archived_tab = response.context["report_tabs"][2]["url"]
        self.assertContains(self.client.get(archived_tab), "North archived")
        self.assertEqual(list(self.client.get(self.queue, {"q": f"#{chosen.pk}"}).context["rows"]), [chosen])
        self.assertEqual(self.client.get(self.queue, {"q": "@testreporter"}).context["rows"].paginator.count, 3)
        self.assertEqual(list(self.client.get(self.queue, {"q": "80"}).context["rows"]), [chosen])

    def test_oldest_first_is_chronological_and_bad_filter_values_are_safe(self):
        newer = self.make_report(20, "Newer")
        older = self.make_report(21, "Older")
        PlatformReport.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=1))
        PlatformReport.objects.filter(pk=newer.pk).update(created_at=timezone.now())
        self.make_report(22, "Archived", status="resolved")
        response = self.client.get(self.queue, {"status": "invalid", "kind": "invalid", "reason": "invalid", "order": "invalid", "target": "9999999999999999999"})
        self.assertEqual([row.pk for row in response.context["rows"]], [older.pk, newer.pk])
        response = self.client.get(self.queue, {"order": "newest"})
        self.assertEqual([row.pk for row in response.context["rows"]], [newer.pk, older.pk])

    def test_pagination_and_detail_retain_search_sort_and_page(self):
        for i in range(41):
            self.make_report(100 + i, "Test queue")
        response = self.client.get(self.queue, {"q": "queue", "kind": "user", "reason": "spam", "order": "newest"})
        next_page = self.client.get(response.context["next_page"])
        self.assertEqual(next_page.context["rows"].number, 2)
        row = next_page.context["rows"].object_list[0]
        detail = self.client.get(row.queue_url)
        params = parse_qs(urlsplit(detail.context["queue_url"]).query)
        self.assertEqual(params, {
            "status": ["open"], "q": ["queue"], "kind": ["user"], "reason": ["spam"],
            "order": ["newest"], "page": ["2"],
        })

    def test_related_and_decision_navigation_stay_in_scope(self):
        before = self.make_report(20, "North before")
        current = self.make_report(21, "North current")
        self.make_report(21, "North different namespace", kind="community")
        self.make_report(23, "South skip")
        next_row = self.make_report(24, "North next")
        related = self.make_report(21, "Former label", status="dismissed")
        detail_url = reverse("administration:report_detail", args=[current.pk])
        response = self.client.get(detail_url, {"q": "north", "kind": "user"})
        self.assertEqual(response.context["related_count"], 1)
        self.assertEqual(urlsplit(response.context["previous_report"]).path, reverse("administration:report_detail", args=[before.pk]))
        related_response = self.client.get(response.context["related_url"])
        self.assertEqual({row.pk for row in related_response.context["rows"]}, {current.pk, related.pk})
        self.assertContains(response, "Сохранить и открыть следующую")
        self.assertNotContains(response, "Удалить и закрыть жалобу")
        post_url = response.context["report_action_url"]
        result = self.client.post(post_url, {
            "account_id": self.mod.pk, "action": "resolved", "reason": "Проверено", "after": "next",
        })
        self.assertRedirects(result, response.context["next_report"])
        self.assertEqual(urlsplit(result.url).path, reverse("administration:report_detail", args=[next_row.pk]))
        current.refresh_from_db()
        self.assertEqual(current.status, "resolved")
        self.assertEqual(current.decision, "Проверено")
        self.assertTrue(PlatformAudit.objects.filter(action="report_resolved", target_id=current.pk).exists())
        self.assertEqual(self.client.post(post_url, {"account_id": self.mod.pk, "action": "dismissed", "reason": "Повтор"}).status_code, 409)

    def test_queue_and_actions_require_permissions_and_matching_account(self):
        item = self.make_report(20, "Moderator only")
        detail = reverse("administration:report_detail", args=[item.pk])
        endpoint = reverse("administration:report_action", args=[item.pk])
        plain = Client()
        plain.force_login(self.reporter)
        self.assertEqual(plain.get(self.queue).status_code, 403)
        self.assertEqual(plain.get(detail).status_code, 403)
        self.assertEqual(self.client.post(endpoint, {
            "account_id": self.reporter.pk, "action": "resolved", "reason": "Не тот аккаунт",
        }).status_code, 400)
        item.refresh_from_db()
        self.assertEqual(item.status, "open")
