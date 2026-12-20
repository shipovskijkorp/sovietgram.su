from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Q, Value, When
from django.http import Http404, HttpResponseBadRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.vary import vary_on_headers

from apps.accounts.identity import lock_identity_namespace, proposed_email
from apps.accounts.models import User
from apps.messenger.models import Chat, ChatInviteLink, ChatJoinRequest, ChatParticipant, Message
from apps.messenger.community_permissions import is_banned
from apps.messenger.services import delete_message_content

from .identity import AccountIdentityForm, change_identity
from .models import PlatformAudit, PlatformReport
from .permissions import check_locked_actor, panel_permission, permits

COLLECTIVES = (Chat.Type.GROUP, Chat.Type.CHANNEL)
MAX_ID = 9223372036854775807


def panel(request, screen, *, status_code=200, **context):
    return render(request, "administration/panel.html", {
        "screen": screen,
        "can_users": permits(request.user, "users"),
        "can_communities": permits(request.user, "communities"),
        "can_audit": permits(request.user, "audit"),
        "can_roles": permits(request.user, "roles"),
        "can_operations": permits(request.user, "operations"),
        **context,
    }, status=status_code)


def page(request, queryset):
    return Paginator(queryset, 40).get_page(request.GET.get("page", 1))


def query_text(request):
    return request.GET.get("q", "").strip()[:150]


def log(actor, action, kind, pk, label, reason):
    PlatformAudit.objects.create(actor=actor, actor_label=actor.username, action=action,
        target_kind=kind, target_id=pk, target_label=str(label)[:180], reason=reason[:300])


def post_reason(request):
    if request.POST.get("account_id") != str(request.user.pk):
        return None
    reason = request.POST.get("reason", "").strip()
    return reason if len(reason) <= 300 else None


def ordinary(user):
    return not (user.platform_role or user.is_staff or user.is_superuser)


def valid_id(pk):
    if not 0 < pk <= MAX_ID:
        raise Http404


@panel_permission("dashboard")
@require_GET
def dashboard(request):
    now = timezone.now()
    metrics = [
        ("Открытые жалобы", PlatformReport.objects.filter(status="open").count()),
        ("Решённые жалобы", PlatformReport.objects.filter(status="resolved").count()),
    ]
    if permits(request.user, "users"):
        metrics += [
            ("Аккаунты", User.objects.count()),
            ("Активные за 24 ч", User.objects.filter(is_active=True, last_seen_at__gte=now-timedelta(days=1)).count()),
            ("Заблокированные", User.objects.filter(platform_suspended_at__isnull=False).count()),
            ("Группы", Chat.objects.filter(type=Chat.Type.GROUP).count()),
            ("Каналы", Chat.objects.filter(type=Chat.Type.CHANNEL).count()),
            ("Персонал", User.objects.exclude(platform_role="").count()),
        ]
    return panel(request, "dashboard", metrics=metrics, recent=PlatformReport.objects.filter(status="open")[:8])


@panel_permission("operations")
@require_GET
def operations_status(request):
    from config.operations import collect_status

    return panel(request, "operations", operations=collect_status())


@panel_permission("users")
@require_GET
def users(request):
    q = query_text(request)
    status = request.GET.get("status", "")
    rows = User.objects.order_by("-pk")
    if q:
        condition = Q(username__icontains=q.lstrip("@")) | Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(email__iexact=q)
        if q.isascii() and q.isdigit() and len(q) < 19:
            condition |= Q(pk=int(q))
        rows = rows.filter(condition)
    if status == "suspended":
        rows = rows.filter(platform_suspended_at__isnull=False)
    elif status == "active":
        rows = rows.filter(is_active=True)
    elif status == "admin":
        rows = rows.exclude(platform_role="")
    elif status == "inactive":
        rows = rows.filter(is_active=False, platform_suspended_at__isnull=True)
    return panel(request, "users", rows=page(request, rows), q=q, status=status)


def _can_edit_identity(actor, target):
    return actor.pk != target.pk and ordinary(target) and target.is_active and not target.platform_suspended_at


def _user_panel(request, target, *, identity_form=None, reset_form=None, status_code=200):
    from .account_access import account_security_context

    can_edit = _can_edit_identity(request.user, target)
    return panel(
        request, "user", status_code=status_code, target=target, ordinary=ordinary(target),
        can_assign=permits(request.user, "roles") and target.pk != request.user.pk
        and target.platform_role != "owner" and not target.is_staff and not target.is_superuser,
        reports_count=PlatformReport.objects.filter(kind="user", target_id=target.pk).count(),
        identity_form=(identity_form if identity_form is not None else AccountIdentityForm()) if can_edit else None,
        identity_proposal=proposed_email(target) if can_edit else None,
        account_security=account_security_context(request, target, form=reset_form),
    )


@panel_permission("users")
@require_GET
@vary_on_headers("X-Account-Security")
def user_detail(request, pk):
    valid_id(pk)
    target = get_object_or_404(User, pk=pk)
    if request.headers.get("X-Account-Security") == "events":
        from .account_access import account_security_context

        security = account_security_context(request, target)
        if security is None:
            raise PermissionDenied
        return render(request, "administration/_account_security_events.html", {
            "target": target, "security": security,
        })
    return _user_panel(request, target)


@panel_permission("users")
@require_POST
@csrf_protect
@sensitive_post_parameters("email")
def user_identity(request, pk):
    valid_id(pk)
    if post_reason(request) is None:
        return HttpResponseBadRequest("Проверьте активный аккаунт и длину пояснения (до 300 символов).")
    form = AccountIdentityForm(request.POST)
    with transaction.atomic():
        lock_identity_namespace()
        locked = {row.pk: row for row in User.objects.select_for_update()
                  .filter(pk__in={pk, request.user.pk}).order_by("pk")}
        actor, target = locked.get(request.user.pk), locked.get(pk)
        if not actor or not target:
            raise Http404
        check_locked_actor(request, actor, "users")
        if not _can_edit_identity(actor, target):
            raise PermissionDenied
        old_username = target.username
        if form.is_valid():
            try:
                with transaction.atomic():
                    changed = change_identity(target, form)
                    if changed:
                        summary = ", ".join(changed)
                        if reason := form.cleaned_data["reason"]:
                            summary += f": {reason}"
                        log(actor, "identity_change", "user", target.pk, old_username, summary)
            except (IntegrityError, ValidationError):
                target.refresh_from_db()
                form.add_error(None, "Не удалось сохранить данные: один из адресов недоступен.")
            else:
                if changed:
                    message = "Данные сохранены."
                    if "запрос на смену почты" in changed:
                        message += " Для новой почты нужно подтверждение пользователя."
                    messages.success(request, message, extra_tags="account-identity-notice")
                    return redirect(reverse("administration:user_detail", args=[pk]) + "#account-identity")
    return _user_panel(request, target, identity_form=form, status_code=400)


@panel_permission("users")
@require_POST
@transaction.atomic
def user_action(request, pk):
    valid_id(pk)
    reason = post_reason(request)
    if reason is None:
        return HttpResponseBadRequest("Проверьте активный аккаунт и длину пояснения (до 300 символов).")
    locked = {row.pk: row for row in User.objects.select_for_update().filter(pk__in={pk, request.user.pk}).order_by("pk")}
    actor, target = locked.get(request.user.pk), locked.get(pk)
    if not actor or not target:
        raise Http404
    check_locked_actor(request, actor, "users")
    action = request.POST.get("action")
    if actor.pk == target.pk:
        raise PermissionDenied
    fields = ["security_version"]
    if action == "role":
        check_locked_actor(request, actor, "roles")
        role = request.POST.get("role", "")
        if role not in {"", "admin", "moderator"} or target.platform_role == "owner" or target.is_staff or target.is_superuser:
            raise PermissionDenied
        if role and (not target.is_active or target.platform_suspended_at or not target.two_factor_enabled):
            return HttpResponseBadRequest("Для административной роли необходим активный аккаунт с 2FA.")
        previous = target.platform_role or "member"
        if target.platform_role == role:
            return redirect("administration:user_detail", pk=pk)
        target.platform_role = role
        fields.append("platform_role")
        reason = f"{previous} -> {role or 'member'}" + (f": {reason}" if reason else "")
    else:
        if not ordinary(target):
            raise PermissionDenied
        if action in {"suspend", "restore"}:
            if action == "suspend":
                if target.platform_suspended_at:
                    return HttpResponseBadRequest("Аккаунт уже заблокирован.")
                target.platform_suspension_was_active = target.is_active
                target.is_active = False
                target.platform_suspended_at = timezone.now()
                target.platform_suspension_reason = reason
            else:
                if not target.platform_suspended_at:
                    return HttpResponseBadRequest("Аккаунт не был заблокирован платформой.")
                # Legacy platform bans only applied to active accounts.
                target.is_active = target.platform_suspension_was_active is not False
                target.platform_suspended_at = None
                target.platform_suspension_reason = ""
                target.platform_suspension_was_active = None
            fields += ["is_active", "platform_suspended_at", "platform_suspension_reason",
                       "platform_suspension_was_active"]
        elif action == "revoke_sessions":
            if not target.is_active:
                return HttpResponseBadRequest("Аккаунт неактивен.")
        else:
            return HttpResponseBadRequest("Неизвестное действие.")
    target.security_version += 1
    target.save(update_fields=fields)
    log(actor, action, "user", target.pk, target.username, reason)
    messages.success(request, "Изменения сохранены. Прежние сеансы аккаунта аннулированы.")
    return redirect("administration:user_detail", pk=pk)


@panel_permission("communities")
@require_GET
def communities(request):
    q = query_text(request)
    status = request.GET.get("status", "")
    rows = Chat.objects.filter(type__in=COLLECTIVES).annotate(member_count=Count("memberships", filter=Q(memberships__is_hidden=False))).order_by("-pk")
    if q:
        condition = Q(title__icontains=q) | Q(username__icontains=q.lstrip("@"))
        if q.isascii() and q.isdigit() and len(q) < 19:
            condition |= Q(pk=int(q))
        rows = rows.filter(condition)
    if status == "group" or status == "channel":
        rows = rows.filter(type=status)
    elif status == "restricted":
        rows = rows.filter(platform_public_restricted=True)
    return panel(request, "communities", rows=page(request, rows), q=q, status=status)


@panel_permission("communities")
@require_GET
def community_detail(request, pk):
    valid_id(pk)
    target = get_object_or_404(Chat, pk=pk, type__in=COLLECTIVES)
    members = target.memberships.filter(is_hidden=False)
    return panel(request, "community", target=target, member_count=members.count(),
        owners=members.filter(role=ChatParticipant.Role.OWNER).select_related("user")[:10],
        invite_count=target.invite_links.filter(revoked_at__isnull=True).count())


@panel_permission("communities")
@require_GET
def community_members(request, pk):
    valid_id(pk)
    target = get_object_or_404(Chat.objects.only("type", "title"), pk=pk, type__in=COLLECTIVES)
    q = query_text(request)
    members = target.memberships.filter(is_hidden=False).select_related("user").only(
        "role", "admin_title", "user__username", "user__first_name", "user__last_name",
    )
    if q:
        members = members.filter(
            Q(user__username__icontains=q.lstrip("@")) |
            Q(user__first_name__icontains=q) |
            Q(user__last_name__icontains=q)
        )
    members = members.order_by(
        Case(
            When(role=ChatParticipant.Role.OWNER, then=Value(0)),
            When(role=ChatParticipant.Role.ADMIN, then=Value(1)),
            default=Value(2),
        ),
        "user__username", "pk",
    )
    response = panel(request, "community_members", target=target, rows=page(request, members), q=q)
    log(request.user, "view_community_members", "community", target.pk, target.title,
        "Просмотр списка участников")
    return response


@panel_permission("communities")
@require_POST
@transaction.atomic
def community_action(request, pk):
    valid_id(pk)
    reason = post_reason(request)
    if reason is None:
        return HttpResponseBadRequest("Проверьте аккаунт и длину пояснения (до 300 символов).")
    if request.POST.get("action") == "restrict_public":
        lock_identity_namespace()
    actor = get_object_or_404(User.objects.select_for_update(), pk=request.user.pk)
    check_locked_actor(request, actor, "communities")
    target = get_object_or_404(Chat.objects.select_for_update(), pk=pk, type__in=COLLECTIVES)
    action = request.POST.get("action")
    if action == "restrict_public":
        if not target.platform_public_restricted:
            target.platform_public_restricted = True
            target.username = None
            target.save(update_fields=["platform_public_restricted", "username", "updated_at"])
        else:
            return redirect("administration:community_detail", pk=pk)
    elif action == "restore_public":
        if not target.platform_public_restricted:
            return redirect("administration:community_detail", pk=pk)
        target.platform_public_restricted = False
        target.save(update_fields=["platform_public_restricted", "updated_at"])
    elif action == "revoke_invites":
        now = timezone.now()
        ChatInviteLink.objects.filter(chat=target, revoked_at__isnull=True).update(revoked_at=now)
        ChatJoinRequest.objects.filter(chat=target, status="pending").update(status="rejected", decided_at=now, decided_by=actor)
    else:
        return HttpResponseBadRequest("Неизвестное действие.")
    log(actor, action, "community", target.pk, target.title, reason)
    messages.success(request, "Изменения сохранены.")
    return redirect("administration:community_detail", pk=pk)


def visible_target(request, kind, pk):
    valid_id(pk)
    if kind == "user":
        target = get_object_or_404(User, pk=pk, is_active=True)
        if target.pk == request.user.pk:
            raise Http404
        return target, "@" + target.username
    if kind == "community":
        target = get_object_or_404(Chat, pk=pk, type__in=COLLECTIVES)
        if not target.username and not target.memberships.filter(user=request.user, is_hidden=False).exists():
            raise Http404
        return target, target.title or "Сообщество"
    if kind == "message":
        from apps.messenger.views import _visible_message_queryset
        message = get_object_or_404(Message.objects.select_related("chat", "sender"), pk=pk, is_deleted=False)
        if message.sender_id == request.user.pk or not message.chat.memberships.filter(user=request.user, is_hidden=False).exists() or is_banned(message.chat, request.user.pk):
            raise Http404
        target = get_object_or_404(_visible_message_queryset(message.chat, request.user), pk=pk, is_deleted=False)
        return target, f"Сообщение #{pk} от @{target.sender.username}"
    raise Http404


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def submit_report(request, kind, pk):
    _, label = visible_target(request, kind, pk)
    ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    error = ""
    if request.method == "POST":
        if request.POST.get("account_id") != str(request.user.pk):
            error = "Аккаунт изменился."
            return JsonResponse({"ok": False, "error": error}, status=409) if ajax else HttpResponse(error, status=409)
        reason = request.POST.get("reason", "")
        details = request.POST.get("details", "").strip()
        if reason not in PlatformReport.Reason.values or len(details) > 1000:
            error = "Проверьте причину и описание."
        else:
            with transaction.atomic():
                actor = get_object_or_404(User.objects.select_for_update(), pk=request.user.pk, is_active=True)
                _, label = visible_target(request, kind, pk)
                if PlatformReport.objects.filter(reporter=actor, kind=kind, target_id=pk, status="open").exists():
                    if ajax:
                        return JsonResponse({"ok": True, "message": "Жалоба уже отправлена."})
                    return redirect("administration:my_reports")
                if PlatformReport.objects.filter(reporter=actor, created_at__gte=timezone.now()-timedelta(hours=1)).count() >= 10:
                    error = "Лимит жалоб: 10 за час."
                    return JsonResponse({"ok": False, "error": error}, status=429) if ajax else HttpResponse(error, status=429)
                PlatformReport.objects.create(reporter=actor, kind=kind, target_id=pk, target_label=label[:180], reason=reason, details=details)
            if ajax:
                return JsonResponse({"ok": True, "message": "Жалоба отправлена."})
            messages.success(request, "Жалоба отправлена.")
            return redirect("administration:my_reports")
        if ajax:
            return JsonResponse({"ok": False, "error": error}, status=400)
    template = "administration/_report_form.html" if request.GET.get("fragment") == "1" else "administration/report.html"
    return render(request, template, {
        "label": label, "kind": kind, "reasons": PlatformReport.Reason.choices, "error": error,
    }, status=400 if error else 200)


@login_required
@never_cache
@require_GET
def my_reports(request):
    return render(request, "administration/my_reports.html", {
        "rows":page(request, PlatformReport.objects.filter(reporter=request.user).order_by("-pk")),
    })


@panel_permission("reports")
@require_GET
def reports(request):
    from .report_queue import ORDERS, ReportQueue

    queue = ReportQueue(request.GET)
    rows = page(request, queue.rows().select_related("reporter", "decided_by"))
    queue.page = rows.number
    for report in rows:
        report.queue_url = queue.report_url(report.pk)
    return panel(
        request, "reports", rows=rows, queue=queue, report_tabs=queue.tabs(),
        kinds=PlatformReport.Kind.choices, reasons=PlatformReport.Reason.choices, orders=ORDERS,
        previous_page=queue.url(page=rows.previous_page_number()) if rows.has_previous() else None,
        next_page=queue.url(page=rows.next_page_number()) if rows.has_next() else None,
    )


@panel_permission("reports")
@require_GET
def report_detail(request, pk):
    from .report_queue import ReportQueue

    valid_id(pk)
    report = get_object_or_404(PlatformReport.objects.select_related("reporter", "decided_by"), pk=pk)
    evidence = None
    if report.kind == "message" and report.status == "open":
        evidence = Message.objects.filter(pk=report.target_id, is_deleted=False).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        ).select_related("sender").first()

    queue = ReportQueue(request.GET)
    previous_pk, next_pk = queue.neighbors(report)
    related = PlatformReport.objects.filter(kind=report.kind, target_id=report.target_id).exclude(pk=pk)
    related_count = related.count()
    related_queue = ReportQueue({"status": "all", "kind": report.kind, "target": str(report.target_id)})
    return panel(
        request, "report", report=report, evidence=evidence, related_count=related_count,
        related_url=related_queue.url(), queue_url=queue.url(page=queue.page),
        report_action_url=queue.action_url(pk),
        previous_report=queue.report_url(previous_pk) if previous_pk else None,
        next_report=queue.report_url(next_pk) if next_pk else None,
    )


@panel_permission("reports")
@require_POST
@transaction.atomic
def report_action(request, pk):
    valid_id(pk)
    reason = post_reason(request)
    if reason is None:
        return HttpResponseBadRequest("Проверьте аккаунт и длину пояснения (до 300 символов).")
    actor = get_object_or_404(User.objects.select_for_update(), pk=request.user.pk)
    check_locked_actor(request, actor, "reports")
    report = get_object_or_404(PlatformReport.objects.select_for_update(), pk=pk)
    if report.status != "open":
        return HttpResponse("Жалоба уже рассмотрена.", status=409)
    action = request.POST.get("action")
    if action == "delete_message":
        if report.kind != "message":
            return HttpResponseBadRequest("Жалоба не на сообщение.")
        chat_id = Message.objects.filter(pk=report.target_id).values_list("chat_id", flat=True).first()
        if not chat_id:
            return HttpResponse("Сообщение уже недоступно.", status=409)
        get_object_or_404(Chat.objects.select_for_update(), pk=chat_id)
        message = get_object_or_404(Message.objects.select_for_update(), pk=report.target_id, chat_id=chat_id, is_deleted=False)
        if message.expires_at and message.expires_at <= timezone.now():
            return HttpResponse("Сообщение уже недоступно.", status=409)
        if request.POST.get("revision") != str(message.sync_revision):
            return HttpResponse("Сообщение изменилось. Откройте жалобу заново перед удалением.", status=409)
        delete_message_content(message)
        log(actor, "delete_reported_message", "message", message.pk, report.target_label, reason)
        report.status = "resolved"
    elif action in {"resolved", "dismissed"}:
        report.status = action
    else:
        return HttpResponseBadRequest("Неизвестное действие.")
    report.decided_at = timezone.now()
    report.decided_by = actor
    report.decision = reason
    report.save(update_fields=["status", "decided_at", "decided_by", "decision"])
    log(actor, "report_" + report.status, "report", report.pk, report.target_label, reason)
    messages.success(request, "Жалоба рассмотрена.")
    from .report_queue import ReportQueue

    queue = ReportQueue(request.GET)
    if request.POST.get("after") == "next":
        _, next_pk = queue.neighbors(report)
        return redirect(queue.report_url(next_pk) if next_pk else queue.url(page=queue.page))
    return redirect(queue.report_url(pk))


@panel_permission("audit")
@require_GET
def audit(request):
    return panel(request, "audit", rows=page(request, PlatformAudit.objects.order_by("-pk")))
