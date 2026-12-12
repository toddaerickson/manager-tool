"""Views: todos."""

from datetime import date, timedelta
from datetime import timezone as dt_timezone

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from core.models import (
    ActionItem,
    ActionItemManager,
    Delegation,
    TeamMember,
)
from core.forms import (
    ActionItemForm,
)
from core.services.audit import log_mutation
from core.views._common import _require_manager

# ============================================================
# Phase 5.3 — Action Items / "To Do"
# ============================================================


OPEN_STATUSES = ActionItem.OPEN_STATUSES


def _show_delegated(request) -> bool:
    """The "Show Delegated?" header checkbox state. Threaded through
    every HTMX endpoint as a `?delegated=1` query param so list
    rebuilds keep rendering the merged view."""
    return request.GET.get("delegated") == "1"


def _pending_rows(manager_id: int, show_delegated: bool) -> list:
    """Normalized row dicts for the pending table.

    Always the manager's own pending to-dos; with show_delegated, active
    Delegations are merged in (due = check-in date) so the one list
    shows everything in flight. Sorted in Python — dated items first in
    date order — because SQL NULL ordering differs between SQLite and
    PG.
    """
    # Local calendar date (America/New_York). Same as date.today() in a
    # Django process (settings set TZ), but doesn't depend on that.
    today_iso = timezone.localdate().isoformat()
    flag_qs = "?delegated=1" if show_delegated else ""
    rows = []
    pending = (
        ActionItem.objects.active_for_manager(manager_id)
        .filter(status__in=OPEN_STATUSES)
    )
    for t in pending:
        rows.append({
            "kind": "todo",
            "id": t.id,
            "starred": t.starred,
            "description": t.description,
            "due_date": t.due_date,
            "due_time": t.due_time,
            "overdue": bool(t.due_date and t.due_date < today_iso),
            "member_name": None,
            "edit_url": reverse("todos-edit", args=[t.id]) + flag_qs,
        })
    if show_delegated:
        delegations = (
            Delegation.objects.for_manager(manager_id)
            .filter(status="active")
            .select_related("team_member")
        )
        for d in delegations:
            rows.append({
                "kind": "delegation",
                "id": d.id,
                "starred": False,
                "description": d.task,
                "due_date": d.check_in_date,
                "due_time": None,
                "overdue": bool(d.check_in_date and d.check_in_date < today_iso),
                "member_name": d.team_member.name if d.team_member else "—",
                "edit_url": reverse("delegations-edit", args=[d.id]),
            })
    # Overdue first (owner decision 2026-12-11: late work must not hide
    # under starred items), then starred, then by date/time. Merged
    # delegation rows carry `overdue` too and sort the same way.
    rows.sort(key=lambda r: (
        not r["overdue"],
        not r["starred"],
        r["due_date"] is None, r["due_date"] or "",
        r["due_time"] is None, r["due_time"] or "",
        r["id"],
    ))
    return rows


def _local(dt):
    """completed_at is TIMESTAMP (no tz) in the PG baseline, so psycopg
    returns it naive (stored as UTC); SQLite returns it aware. Normalise
    to an aware local datetime before any date maths or display —
    timezone.localtime() raises on a naive value."""
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, dt_timezone.utc)
    return timezone.localtime(dt)


def _with_local_completed(items):
    items = list(items)
    for t in items:
        t.completed_local = _local(t.completed_at)
    return items


def _completed(manager_id: int):
    """Done today (local time) — the To Do page's undo shelf. Everything
    older lives in the Done archive (todos_done)."""
    start_of_today = timezone.localtime().replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    return _with_local_completed(
        ActionItem.objects.active_for_manager(manager_id)
        .filter(status="completed", completed_at__gte=start_of_today)
        .order_by("-completed_at")
    )


def _done_context(manager_id: int) -> dict:
    return {
        "completed": _completed(manager_id),
        "done_count": ActionItem.objects.active_for_manager(manager_id)
        .filter(status="completed").count(),
    }


def _recently_deleted(manager_id: int):
    return ActionItem.objects.recently_deleted_for_manager(manager_id)


def _list_context(manager_id: int, show_delegated: bool) -> dict:
    return {
        "rows": _pending_rows(manager_id, show_delegated),
        "show_delegated": show_delegated,
    }


@login_required
def todos_list(request):
    """Pending to-dos (+ optionally active delegations), a collapsible
    Recently completed section, and a Recently deleted section (1-day
    undo window)."""
    manager, err = _require_manager(request)
    if err:
        return err
    # Opportunistic purge: hard-delete rows whose 1-day undo window has
    # expired. Mirrors the purge_deleted_team_members cron, including the
    # per-row actor="system" audit entry — the loop only runs when a row
    # actually expired, so the page-load cost is one usually-empty query.
    cutoff = timezone.now() - timedelta(days=ActionItemManager.UNDO_WINDOW_DAYS)
    expired = ActionItem.objects.for_manager(manager.id).filter(
        deleted_at__lt=cutoff,
    )
    for t in expired:
        log_mutation(manager.id, "delete", "ActionItem", t.id,
                     f"Purged expired deleted to-do: {t.description[:60]}",
                     actor="system")
    expired.delete()
    show_delegated = _show_delegated(request)
    return render(request, "todos.html", {
        **_list_context(manager.id, show_delegated),
        "today_iso": timezone.localdate().isoformat(),
        **_done_context(manager.id),
        "deleted": _recently_deleted(manager.id),
        "form": ActionItemForm(manager_id=manager.id),
    })


# A second identical Add within this many seconds is a double tap.
ADD_DUP_WINDOW_SECONDS = 10


@login_required
@require_http_methods(["POST"])
def todos_add(request):
    """HTMX endpoint: create + return updated pending list partial.
    On error, returns the form fragment with errors."""
    manager, err = _require_manager(request)
    if err:
        return err
    show_delegated = _show_delegated(request)
    form = ActionItemForm(request.POST, manager_id=manager.id)
    if not form.is_valid():
        return render(request, "_partials/todo_form.html", {
            "form": form,
            "show_delegated": show_delegated,
        }, status=422)
    item = form.save(commit=False)
    now = timezone.now()
    # Double-submit guard (mirrors events._recently_created_dup): the same
    # text added again within ADD_DUP_WINDOW_SECONDS is a second tap, not a
    # second to-do. Answer with the normal success response (form reset).
    duplicate = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(description=item.description, status="pending",
                created_at__gte=now - timedelta(seconds=ADD_DUP_WINDOW_SECONDS))
        .exists()
    )
    if not duplicate:
        item.manager_id = manager.id
        item.status = "pending"
        item.created_at = now
        item.save()
        log_mutation(manager.id, "create", "ActionItem", item.id,
                     f"Added to-do: {item.description[:60]}")
    return render(request, "_partials/todo_list_after_add.html", {
        **_list_context(manager.id, show_delegated),
        "form": ActionItemForm(manager_id=manager.id),
    })


def _flag_qs(request) -> str:
    return "?delegated=1" if _show_delegated(request) else ""


def _plain_post_redirect(request):
    """Where a non-HTMX complete/uncomplete goes: back to the page that
    posted it (`next`, same-site only, e.g. a meeting page), else the list."""
    nxt = request.POST.get("next", "")
    if nxt and url_has_allowed_host_and_scheme(
        nxt, allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(nxt)
    return redirect(reverse("todos") + _flag_qs(request))


@login_required
@require_http_methods(["POST"])
def todos_complete(request, todo_id: int):
    """HTMX: set status='completed' + completed_at=now. Row swaps out
    of pending list. The Completed section refreshes via oob swap."""
    manager, err = _require_manager(request)
    if err:
        return err
    updated = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(pk=todo_id, status__in=OPEN_STATUSES)
        .update(status="completed", completed_at=timezone.now())
    )
    if updated == 0:
        # A plain form from a stale page (second tab, double click) gets
        # sent back rather than shown a bare 404.
        return HttpResponse(status=404) if request.htmx else _plain_post_redirect(request)
    log_mutation(manager.id, "update", "ActionItem", todo_id, "Completed to-do")
    if not request.htmx:
        # Plain form post (edit page, meeting page): no fragment.
        return _plain_post_redirect(request)
    return render(request, "_partials/todo_row_completed.html", {
        **_done_context(manager.id),
        "show_delegated": _show_delegated(request),
    })


@login_required
@require_http_methods(["POST"])
def todos_uncomplete(request, todo_id: int):
    """HTMX: revert status='completed' → 'pending'; clears completed_at.
    Returns updated pending + completed lists via oob."""
    manager, err = _require_manager(request)
    if err:
        return err
    updated = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(pk=todo_id, status="completed")
        .update(status="pending", completed_at=None)
    )
    if updated == 0:
        return HttpResponse(status=404) if request.htmx else _plain_post_redirect(request)
    log_mutation(manager.id, "update", "ActionItem", todo_id, "Reopened to-do")
    if not request.htmx:
        return _plain_post_redirect(request)
    return render(request, "_partials/todo_row_uncompleted.html", {
        **_list_context(manager.id, _show_delegated(request)),
        **_done_context(manager.id),
    })


@login_required
@require_http_methods(["POST"])
def todos_star(request, todo_id: int):
    """HTMX: toggle the priority star. Returns the rebuilt pending
    list because starring changes sort order (starred rows first).
    Single atomic UPDATE (NOT starred) like the sibling toggle views —
    no read-modify-write window."""
    manager, err = _require_manager(request)
    if err:
        return err
    from django.db.models import BooleanField, ExpressionWrapper, Q
    updated = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(pk=todo_id, status__in=OPEN_STATUSES)
        .update(starred=ExpressionWrapper(
            ~Q(starred=True), output_field=BooleanField(),
        ))
    )
    if updated == 0:
        return HttpResponse(status=404)
    return render(request, "_partials/todo_list.html",
                  _list_context(manager.id, _show_delegated(request)))


@login_required
@require_http_methods(["DELETE", "POST"])
def todos_delete(request, todo_id: int):
    """HTMX: soft-delete (deleted_at=now). The row swaps out of the
    pending list; the Recently deleted section refreshes via oob and
    offers Restore for 1 day, after which the purge in todos_list
    hard-deletes the row."""
    manager, err = _require_manager(request)
    if err:
        return err
    updated = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(pk=todo_id)
        .update(deleted_at=timezone.now())
    )
    # Plain form = POST from the edit page; DELETE only ever comes from HTMX.
    plain_form = request.method == "POST" and not request.htmx
    if updated == 0:
        return _plain_post_redirect(request) if plain_form else HttpResponse(status=404)
    log_mutation(manager.id, "delete", "ActionItem", todo_id,
                 "Deleted to-do (recoverable for 1 day)")
    if plain_form:
        # Delete lives on the to-do's own page (a plain form) — the list
        # row's main action is Complete. The list then shows "Deleted …"
        # with a one-click Restore (base.html reads the id from the tag).
        desc = (
            ActionItem.objects.for_manager(manager.id)
            .filter(pk=todo_id).values_list("description", flat=True).first()
        ) or "to-do"
        messages.success(request, f"Deleted “{desc[:60]}”.", extra_tags=f"todo-undo:{todo_id}")
        return _plain_post_redirect(request)
    return render(request, "_partials/todo_row_deleted.html", {
        "deleted": _recently_deleted(manager.id),
        "show_delegated": _show_delegated(request),
    })


@login_required
@require_http_methods(["POST"])
def todos_restore(request, todo_id: int):
    """HTMX: clear deleted_at within the 1-day undo window. Returns the
    updated Recently deleted list + oob pending list."""
    manager, err = _require_manager(request)
    if err:
        return err
    updated = (
        ActionItem.objects.recently_deleted_for_manager(manager.id)
        .filter(pk=todo_id)
        .update(deleted_at=None)
    )
    if updated == 0:
        return HttpResponse(status=404) if request.htmx else _plain_post_redirect(request)
    log_mutation(manager.id, "update", "ActionItem", todo_id,
                 "Restored deleted to-do")
    if not request.htmx:
        # The Restore button in the "Deleted …" message is a plain form.
        return _plain_post_redirect(request)
    return render(request, "_partials/todo_row_restored.html", {
        **_list_context(manager.id, _show_delegated(request)),
        "deleted": _recently_deleted(manager.id),
    })


@login_required
def todos_edit(request, todo_id: int):
    """Full-entry page — clicking a row (or its Edit icon) lands here."""
    manager, err = _require_manager(request)
    if err:
        return err
    show_delegated = _show_delegated(request)
    flag_qs = "?delegated=1" if show_delegated else ""
    t = get_object_or_404(
        ActionItem.objects.active_for_manager(manager.id),
        pk=todo_id,
    )
    if request.method == "POST":
        form = ActionItemForm(request.POST, instance=t, manager_id=manager.id)
        if form.is_valid():
            # The status buttons submit this same form (name="intent"), so
            # edits typed before clicking them are saved, not dropped.
            intent = request.POST.get("intent")
            with transaction.atomic():
                obj = form.save()
                if intent == "complete" and obj.status in OPEN_STATUSES:
                    obj.status, obj.completed_at = "completed", timezone.now()
                    obj.save(update_fields=["status", "completed_at"])
                elif intent == "reopen" and obj.status == "completed":
                    obj.status, obj.completed_at = "pending", None
                    obj.save(update_fields=["status", "completed_at"])
            verb = {"complete": "Saved and completed", "reopen": "Saved and reopened"}.get(intent, "Updated")
            log_mutation(manager.id, "update", "ActionItem", obj.id,
                         f"{verb} to-do: {obj.description[:60]}")
            return redirect(reverse("todos") + flag_qs)
    else:
        form = ActionItemForm(instance=t, manager_id=manager.id)
        if t.due_date:
            form.initial["due_date"] = date.fromisoformat(t.due_date)
    return render(request, "todos_edit.html", {
        "form": form, "todo": t, "show_delegated": show_delegated,
    })


def _promotion_notes(t) -> str:
    """Delegation has no due-time or event fields, so carry them in the
    notes rather than lose them. The prefix stays "Promoted from To Do"."""
    parts = ["Promoted from To Do"]
    if t.due_time:
        parts.append(f"Due time: {t.due_time}")
    if t.event_id and t.event is not None:
        parts.append(f"Linked event: {t.event.title} ({t.event.scheduled_date})")
    return ". ".join(parts) + ("." if len(parts) > 1 else "")


@login_required
@require_http_methods(["GET", "POST"])
def todos_delegate(request, todo_id: int):
    """Promote a to-do into a Delegation.

    GET returns an inline member-picker row (HTMX, inserted after the
    to-do's row). POST creates the Delegation (task = description,
    check-in = due date) and removes the to-do atomically — the work
    now lives in Delegations, single source of truth — then returns the
    rebuilt pending list.
    """
    manager, err = _require_manager(request)
    if err:
        return err
    show_delegated = _show_delegated(request)
    t = get_object_or_404(
        ActionItem.objects.active_for_manager(manager.id),
        pk=todo_id, status="pending",
    )
    if request.method == "GET":
        members = TeamMember.objects.active_for_manager(manager.id).order_by("name")
        return render(request, "_partials/todo_delegate_row.html", {
            "t": t,
            "members": members,
            "show_delegated": show_delegated,
        })
    try:
        member_id = int(request.POST.get("team_member_id") or "")
    except ValueError:
        return HttpResponse(status=400)
    member = get_object_or_404(
        TeamMember.objects.active_for_manager(manager.id),
        pk=member_id,
    )
    with transaction.atomic():
        # Claim the to-do first (compare-and-delete): of two concurrent
        # promotions only one deletes it, the other creates nothing.
        claimed, _ = (
            ActionItem.objects.active_for_manager(manager.id)
            .filter(pk=t.pk, status="pending")
            .delete()
        )
        if not claimed:
            return HttpResponse(status=404)
        d = Delegation.objects.create(
            manager_id=manager.id,
            team_member=member,
            one_on_one_session_id=t.one_on_one_session_id,
            task=t.description,
            autonomy_level="guided",
            check_in_date=t.due_date,
            status="active",
            notes=_promotion_notes(t),
            created_at=timezone.now(),
        )
    log_mutation(manager.id, "delete", "ActionItem", t.pk,
                 f"Promoted to delegation: {t.description[:60]}")
    log_mutation(manager.id, "create", "Delegation", d.id,
                 f"Promoted to-do to delegation for {member.name}: {d.task[:60]}")
    return render(request, "_partials/todo_list.html",
                  _list_context(manager.id, show_delegated))


DONE_PAGE_SIZE = 100


@login_required
def todos_done(request):
    """The Done archive: every completed to-do, newest first, grouped by
    the local day it was completed. Reopen sends it back to the list."""
    from itertools import groupby

    from django.core.paginator import Paginator

    manager, err = _require_manager(request)
    if err:
        return err
    q = (request.GET.get("q") or "").strip()
    done = (
        ActionItem.objects.active_for_manager(manager.id)
        .filter(status="completed")
        .order_by("-completed_at", "-id")
    )
    if q:
        done = done.filter(description__icontains=q)
    page = Paginator(done, DONE_PAGE_SIZE).get_page(request.GET.get("page"))
    today = timezone.localdate()

    def day_label(t):
        if t.completed_local is None:
            return "Date unknown"
        d = t.completed_local.date()
        if d == today:
            return "Today"
        if d == today - timedelta(days=1):
            return "Yesterday"
        return f"{d:%A, %b} {d.day}, {d.year}"

    groups = [(label, list(items)) for label, items in groupby(_with_local_completed(page.object_list), key=day_label)]
    return render(request, "todos_done.html", {
        "groups": groups,
        "page": page,
        "q": q,
        "total": done.count(),
    })
