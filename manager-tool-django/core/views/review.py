"""Views: Weekly Review — look back 7 days, see what slipped and what's next,
and write a short reflection that is saved to the journal."""

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from core.models import ActionItem, Decision, Delegation, JournalEntry, OneOnOneSession
from core.services.audit import log_mutation
from core.services.due import due_items, group_due
from core.views._common import _require_manager

# Marks journal entries written from this page. The upsert only ever
# touches entries carrying this tag, so a weekly reflection the manager
# wrote by hand in the Journal is never overwritten.
REVIEW_TAG = "weekly-review"
REFLECTION_MAX = 10_000


def _week_bounds(today):
    """(monday_iso, sunday_iso) of today's ISO week — TEXT bounds for
    JournalEntry.entry_date."""
    monday = today - timedelta(days=today.weekday())
    return monday.isoformat(), (monday + timedelta(days=6)).isoformat()


def _review_entry(manager_id, today):
    monday_iso, sunday_iso = _week_bounds(today)
    return (
        JournalEntry.objects.for_manager(manager_id)
        .filter(tags=REVIEW_TAG, entry_type="weekly",
                entry_date__gte=monday_iso, entry_date__lte=sunday_iso)
        .order_by("created_at", "id")
        .first()
    )


@login_required
@require_http_methods(["GET", "POST"])
def weekly_review(request):
    from core.views.todos import _with_local_completed  # naive-TIMESTAMP safe

    manager, err = _require_manager(request)
    if err:
        return err
    mid = manager.id
    today = timezone.localdate()

    if request.method == "POST":
        content = (request.POST.get("content") or "").strip()[:REFLECTION_MAX]
        if not content:
            messages.warning(request, "Nothing to save: the reflection was empty.")
            return redirect(reverse("weekly-review"))
        now = timezone.now()
        with transaction.atomic():
            entry = _review_entry(mid, today)
            if entry is None:
                entry = JournalEntry.objects.create(
                    manager_id=mid, entry_date=today.isoformat(), entry_type="weekly",
                    content=content, tags=REVIEW_TAG, created_at=now, updated_at=now,
                )
                action = "create"
            else:
                entry.content = content
                entry.updated_at = now
                entry.save(update_fields=["content", "updated_at"])
                action = "update"
        log_mutation(mid, action, "JournalEntry", entry.id, "Saved weekly review reflection")
        messages.success(request, "Weekly reflection saved to your journal.")
        return redirect(reverse("weekly-review"))

    # Aware cutoff for TIMESTAMP columns (never __date: see dashboard recap).
    cutoff = timezone.now() - timedelta(days=7)
    week_ago_iso = (today - timedelta(days=7)).isoformat()
    done_todos = _with_local_completed(
        ActionItem.objects.active_for_manager(mid)
        .filter(status="completed", completed_at__gte=cutoff)
        .order_by("-completed_at")
    )
    done_delegations = (
        Delegation.objects.for_manager(mid)
        .filter(status="completed", completed_at__gte=cutoff)
        .select_related("team_member").order_by("-completed_at")
    )
    meetings = (
        OneOnOneSession.objects.for_manager(mid)
        .filter(status="completed", session_date__gte=week_ago_iso,
                session_date__lte=today.isoformat())
        .select_related("team_member").order_by("-session_date")
    )
    decisions = (
        Decision.objects.for_manager(mid)
        .filter(status__in=["validated", "revised", "reversed"], updated_at__gte=cutoff)
        .order_by("-updated_at")
    )
    groups = group_due(due_items(mid, today, horizon_days=7), today)
    slipped = next((rows for label, rows in groups if label == "Overdue"), [])
    coming = [(label, rows) for label, rows in groups if label != "Overdue"]

    entry = _review_entry(mid, today)
    last_week = _review_entry(mid, today - timedelta(days=7))
    return render(request, "review.html", {
        "done_todos": done_todos,
        "done_delegations": list(done_delegations),
        "meetings": list(meetings),
        "decisions": list(decisions),
        "slipped": slipped,
        "coming": coming,
        "entry": entry,
        "last_week": last_week,
        "week_of": _week_bounds(today)[0],
    })
