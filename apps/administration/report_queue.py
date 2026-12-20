"""Presentation and navigation for the permission-checked moderation queue."""
from urllib.parse import urlencode

from django.db.models import Count, Q
from django.urls import reverse

from .models import PlatformReport

STATUSES = (
    (PlatformReport.Status.OPEN, "На рассмотрении"),
    (PlatformReport.Status.RESOLVED, "Решённые"),
    (PlatformReport.Status.DISMISSED, "Отклонённые"),
    ("all", "Все"),
)
ORDERS = (("oldest", "Сначала старые"), ("newest", "Сначала новые"))
MAX_ID = (1 << 63) - 1


def positive_id(value):
    if len(value) > 19 or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if 0 < number <= MAX_ID else None


class ReportQueue:
    def __init__(self, params):
        self.status = params.get("status", "open")
        if self.status not in dict(STATUSES):
            self.status = "open"
        self.order = params.get("order", "")
        if self.order not in dict(ORDERS):
            self.order = "oldest" if self.status == "open" else "newest"
        self.kind = params.get("kind", "")
        if self.kind not in PlatformReport.Kind.values:
            self.kind = ""
        self.reason = params.get("reason", "")
        if self.reason not in PlatformReport.Reason.values:
            self.reason = ""
        self.q = params.get("q", "").strip()[:150]
        self.target = positive_id(params.get("target", ""))
        self.page = positive_id(params.get("page", ""))

    def filtered(self):
        rows = PlatformReport.objects.all()
        if self.kind:
            rows = rows.filter(kind=self.kind)
        if self.reason:
            rows = rows.filter(reason=self.reason)
        if self.target:
            rows = rows.filter(target_id=self.target)
        if self.q:
            number = positive_id(self.q.removeprefix("#"))
            if self.q.startswith("#") and number:
                rows = rows.filter(pk=number)
            else:
                username = self.q.removeprefix("@")
                condition = Q(target_label__icontains=self.q)
                if username:
                    condition |= Q(reporter__username__icontains=username) | Q(target_label__icontains=username)
                if number:
                    condition |= Q(pk=number) | Q(target_id=number)
                rows = rows.filter(condition)
        return rows

    def rows(self):
        rows = self.filtered()
        if self.status != "all":
            rows = rows.filter(status=self.status)
        return rows.order_by("created_at", "pk") if self.order == "oldest" else rows.order_by("-created_at", "-pk")

    def query(self, *, status=None, page=None):
        values = {
            "status": status or self.status,
            "q": self.q,
            "kind": self.kind,
            "reason": self.reason,
            "order": self.order,
            "target": self.target,
            "page": page,
        }
        return "?" + urlencode({key: value for key, value in values.items() if value})

    def url(self, *, status=None, page=None):
        return reverse("administration:reports") + self.query(status=status, page=page)

    def report_url(self, pk):
        return reverse("administration:report_detail", args=[pk]) + self.query(page=self.page)

    def action_url(self, pk):
        return reverse("administration:report_action", args=[pk]) + self.query(page=self.page)

    def tabs(self):
        counts = dict(self.filtered().order_by().values("status").annotate(total=Count("pk")).values_list("status", "total"))
        counts["all"] = sum(counts.values())
        return [
            {"value": value, "label": label, "count": counts.get(value, 0), "url": self.url(status=value)}
            for value, label in STATUSES
        ]

    def neighbors(self, report):
        rows = self.rows()
        before = Q(created_at__lt=report.created_at) | Q(created_at=report.created_at, pk__lt=report.pk)
        after = Q(created_at__gt=report.created_at) | Q(created_at=report.created_at, pk__gt=report.pk)
        if self.order == "oldest":
            previous, following = rows.filter(before).reverse(), rows.filter(after)
        else:
            previous, following = rows.filter(after).reverse(), rows.filter(before)
        return previous.values_list("pk", flat=True).first(), following.values_list("pk", flat=True).first()
