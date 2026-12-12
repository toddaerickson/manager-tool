"""Views: Inbox capture triage queue (roadmap PR 4).

Frictionless capture, deferred filing: the quick-add box (sidebar, every
page) and later the email poller drop thoughts here; the /inbox/ page
converts each into the right record with one click.

Triage is double-tap safe: a CAS-style UPDATE ... WHERE status IN
(pending,failed) claims the item inside a transaction BEFORE the target
row is created, so a re-tap (or a slow-mobile re-submit) can't file it
twice, and a create failure rolls the claim back.
"""

from datetime import date

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from core.models import (
    ActionItem,
    Decision,
    InboxItem,
    JournalEntry,
    RunningNote,
    TeamMember,
)
from core.services.audit import log_mutation
from core.views._common import _require_manager


def _pending(mid):
    # -id is the tiebreaker: two items captured in the same clock tick
    # (coarse timestamp) would otherwise sort arbitrarily.
    return (
        InboxItem.objects.for_manager(mid)
        .filter(status__in=["pending", "failed"])
        .order_by("-created_at", "-id")
    )


def _page_context(manager):
    return {
        "items": _pending(manager.id),
        "members": TeamMember.objects.active_for_manager(manager.id)
        .order_by("name"),
    }


def _rows_response(request, manager, *, status=200, created_todo_id=None):
    """Render the triage row list AND out-of-band refresh the sidebar badge.

    Every triage (file or dismiss) changes the pending count, but the badge
    in base.html only loads once (hx-trigger="load"). Passing oob_badge=True
    appends an hx-swap-oob copy of the badge to this fragment so the count
    updates in place — the same OOB idiom the journal-streak / todo-count
    partials use. oob_badge is NOT set on the full-page render (inbox_list),
    where a second id="inbox-badge" would collide with the sidebar's.
    """
    ctx = {
        **_page_context(manager),
        "count": _pending(manager.id).count(),
        "oob_badge": True,
        # Set right after filing to To Do: the fragment offers "Set a due
        # date" (an inbox item becomes an undated to-do otherwise).
        "created_todo_id": created_todo_id,
    }
    return render(request, "_partials/inbox_rows.html", ctx, status=status)


@login_required
def inbox_list(request):
    manager, err = _require_manager(request)
    if err:
        return err
    return render(request, "inbox.html", _page_context(manager))


@login_required
def inbox_badge(request):
    """htmx lazy fragment for the sidebar count — deliberately NOT a
    context processor (a sitewide per-render query for a badge)."""
    manager, err = _require_manager(request)
    if err:
        return err
    count = _pending(manager.id).count()
    return render(request, "_partials/inbox_badge.html", {"count": count})


@login_required
@require_http_methods(["POST"])
def inbox_quick_add(request):
    manager, err = _require_manager(request)
    if err:
        return err
    body = request.POST.get("body", "").strip()
    if not body:
        # 200, not 422: htmx won't swap a 4xx body by default, so the
        # toast would never render. Declining to capture nothing is a
        # successful outcome from the user's view — no item is created.
        return render(request, "_partials/inbox_quick_toast.html", {
            "error": "Nothing to capture.",
        })
    item = InboxItem.objects.create(
        manager_id=manager.id, source="quick", body=body,
        received_at=timezone.now(),
    )
    log_mutation(manager.id, "create", "InboxItem", item.id,
                 f"Inbox capture: {body[:60]}")
    # count drives the OOB badge refresh in the toast partial so the sidebar
    # count reflects the just-captured item without a full page reload.
    return render(request, "_partials/inbox_quick_toast.html", {
        "captured": body,
        "count": _pending(manager.id).count(),
    })


TRIAGE_TARGETS = {"journal", "todo", "note", "decision", "dismiss"}


def _text(item):
    """Subject + body joined for filing into a single text field."""
    if item.subject:
        return f"{item.subject}\n\n{item.body}".strip()
    return item.body


@login_required
@require_http_methods(["POST"])
def inbox_triage(request, item_id: int):
    """One-click convert: target= journal|todo|note|decision|dismiss.
    Returns the refreshed rows partial (htmx swaps the list)."""
    manager, err = _require_manager(request)
    if err:
        return err
    mid = manager.id
    target = request.POST.get("target", "")

    # Validate BEFORE claiming: an invalid action must never take the
    # item out of the queue.
    if target not in TRIAGE_TARGETS:
        return _rows_response(request, manager, status=422)

    # Resolve the note's member before opening the transaction (its own
    # tenant-scoped read).
    member = None
    if target == "note":
        # Safe int-parse of the POSTed member id: a non-numeric value
        # must yield broadcast (None), not a 500 from IntegerField.
        try:
            member_id = int(request.POST.get("member", ""))
        except (TypeError, ValueError):
            member_id = None
        if member_id:
            member = (
                TeamMember.objects.active_for_manager(mid)
                .filter(pk=member_id)
                .first()
            )

    # Claim + create + stamp in ONE transaction: if the target-row
    # create raises, the CAS claim rolls back too, so the item returns
    # to the queue (visible, retryable) instead of a stuck "triaged"
    # row with no target. Nothing renders or audits INSIDE the block:
    # log_mutation swallows its own errors, and a swallowed audit-write
    # failure leaves the connection in an aborted-transaction state that
    # the next query (the list re-render) would trip over as a 500 — and
    # would roll back the already-successful claim. So the block only
    # writes + captures what to audit; the audit + render run after
    # commit. `audit` stays None for the double-tap no-op.
    audit = None
    with transaction.atomic():
        claimed = (
            InboxItem.objects.for_manager(mid)
            .filter(pk=item_id, status__in=["pending", "failed"])
            .update(status="triaged" if target != "dismiss" else "dismissed")
        )
        if claimed == 1:
            item = InboxItem.objects.for_manager(mid).get(pk=item_id)
            if target == "dismiss":
                audit = ("update", "InboxItem", item.id,
                         f"Inbox dismissed: {item.body[:60]}")
            else:
                text = _text(item)
                today = date.today().isoformat()
                if target == "journal":
                    created = JournalEntry.objects.create(
                        manager_id=mid, entry_date=today, entry_type="daily",
                        content=text, created_at=timezone.now(),
                    )
                    entity = "JournalEntry"
                elif target == "todo":
                    created = ActionItem.objects.create(
                        manager_id=mid, description=text, status="pending",
                        created_at=timezone.now(),
                    )
                    entity = "ActionItem"
                elif target == "note":
                    created = RunningNote.objects.create(
                        manager_id=mid, team_member=member, note_date=today,
                        content=text, created_at=timezone.now(),
                    )
                    entity = "RunningNote"
                else:  # decision
                    # First non-blank line as the title; guard against an
                    # empty body (quick-add blocks it today, the email
                    # path won't).
                    lines = [ln for ln in item.body.splitlines() if ln.strip()]
                    title = (item.subject or (lines[0] if lines else "Decision"))[:80]
                    created = Decision.objects.create(
                        manager_id=mid, title=title, context=item.body,
                        status="active", created_at=timezone.now(),
                    )
                    entity = "Decision"

                item.triaged_entity_type = entity
                item.triaged_entity_id = created.id
                item.save(update_fields=["triaged_entity_type",
                                         "triaged_entity_id"])
                audit = ("create", entity, created.id,
                         f"Triaged from inbox: {text[:60]}")
        # claimed != 1 -> already triaged/dismissed (double tap) or not
        # yours: idempotent no-op from the UI's view, audit stays None.

    # Audit + re-render AFTER the txn commits: log_mutation is a separate,
    # fire-and-forget write, so a failure there can't abort the committed
    # triage/dismiss or surface as a 500.
    created_todo_id = None
    if audit is not None:
        log_mutation(mid, *audit)
        if audit[1] == "ActionItem":
            created_todo_id = audit[2]
    return _rows_response(request, manager, created_todo_id=created_todo_id)
