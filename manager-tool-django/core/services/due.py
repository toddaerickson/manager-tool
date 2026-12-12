"""Everything due, across models — the data behind Upcoming, the dashboard's
"Due today" card and the Weekly Review.

Kinds: scheduled events (today onward only), open to-dos with a due date,
active delegation check-ins, open goal target dates and active decision
review dates. All `*_date` columns are TEXT 'YYYY-MM-DD', so every bound is
an ISO string computed in Python (never a SQL date expression — see
CLAUDE.md "Date semantics").

Past events are deliberately excluded: completing a 1:1 does not close its
Event row, so a "past scheduled event" usually means a meeting that already
happened, not work that slipped.
"""

from datetime import date, timedelta

from django.urls import reverse

from core.models import ActionItem, Decision, Delegation, Event, Goal

# Goal statuses that mean "done" (forms.GOAL_STATUS_CHOICES). Anything else —
# including NULL — is open.
GOAL_FINAL_STATUSES = ("met", "exceeded", "partially_met", "not_met")

# Display order within a day when dates and times tie.
KIND_ORDER = {"event": 0, "todo": 1, "check-in": 2, "goal": 3, "decision": 4}
KIND_LABEL = {
    "event": "Event", "todo": "To-do", "check-in": "Check-in",
    "goal": "Goal", "decision": "Decision",
}


def _item(kind, *, obj_id, title, date_iso, url, time=None, member=None, starred=False):
    return {
        "kind": kind,
        "kind_label": KIND_LABEL[kind],
        "id": obj_id,
        "title": title,
        "date_iso": date_iso,
        "time": time or None,
        "url": url,
        "member_name": member,
        "starred": bool(starred),
    }


def due_items(manager_id: int, today: date, horizon_days: int | None = 7) -> list[dict]:
    """Open, dated items due on or before today + horizon_days (overdue
    included, except events); horizon_days=None means no upper bound (the
    Upcoming page). Tenant-scoped; never raises on empty data."""
    if manager_id is None:
        raise ValueError("manager_id is required")
    today_iso = today.isoformat()
    # '9999-12-31' sorts after every real ISO date, so "no horizon" stays a
    # plain TEXT comparison.
    end_iso = "9999-12-31" if horizon_days is None else (today + timedelta(days=horizon_days)).isoformat()
    items = []

    events = (
        Event.objects.for_manager(manager_id)
        .filter(status="scheduled", scheduled_date__gte=today_iso,
                scheduled_date__lte=end_iso)
        .select_related("team_member")
    )
    for ev in events:
        items.append(_item(
            "event", obj_id=ev.id, title=ev.title, date_iso=ev.scheduled_date,
            time=ev.scheduled_time, member=ev.team_member.name if ev.team_member else None,
            url=reverse("events-detail", args=[ev.id]),
        ))
        items[-1]["event"] = ev  # event rows reuse _partials/event_row.html

    todos = (
        ActionItem.objects.active_for_manager(manager_id)
        .filter(status__in=ActionItem.OPEN_STATUSES, due_date__isnull=False,
                due_date__lte=end_iso)
        .exclude(due_date="")
    )
    for t in todos:
        items.append(_item(
            "todo", obj_id=t.id, title=t.description, date_iso=t.due_date,
            time=t.due_time, starred=t.starred,
            url=reverse("todos-edit", args=[t.id]),
        ))

    checkins = (
        Delegation.objects.for_manager(manager_id)
        .filter(status="active", check_in_date__isnull=False,
                check_in_date__lte=end_iso)
        .exclude(check_in_date="")
        .select_related("team_member")
    )
    for d in checkins:
        items.append(_item(
            "check-in", obj_id=d.id, title=d.task, date_iso=d.check_in_date,
            member=d.team_member.name if d.team_member else None,
            url=reverse("delegations-edit", args=[d.id]),
        ))

    goals = (
        Goal.objects.for_manager(manager_id)
        .exclude(status__in=GOAL_FINAL_STATUSES)
        .filter(target_date__isnull=False, target_date__lte=end_iso)
        .exclude(target_date="")
        .select_related("team_member")
    )
    for g in goals:
        items.append(_item(
            "goal", obj_id=g.id, title=g.description, date_iso=g.target_date,
            member=g.team_member.name if g.team_member_id else None,
            url=reverse("goals-edit", args=[g.id]),
        ))

    decisions = (
        Decision.objects.for_manager(manager_id)
        .filter(status="active", review_date__isnull=False, review_date__lte=end_iso)
        .exclude(review_date="")
    )
    for dc in decisions:
        items.append(_item(
            "decision", obj_id=dc.id, title=dc.title, date_iso=dc.review_date,
            url=reverse("decisions-edit", args=[dc.id]),
        ))

    for it in items:
        it["overdue"] = it["date_iso"] < today_iso
    items.sort(key=lambda it: (
        it["date_iso"], it["time"] is None, it["time"] or "",
        KIND_ORDER[it["kind"]], it["id"],
    ))
    return items


def group_due(items: list[dict], today: date) -> list[tuple[str, list[dict]]]:
    """[(heading, items)] in Overdue → Today → Tomorrow → This week → Later
    order; empty groups are dropped. `items` must already be sorted."""
    today_iso = today.isoformat()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()
    week_end_iso = (today + timedelta(days=7)).isoformat()
    buckets = {"Overdue": [], "Today": [], "Tomorrow": [], "This week": [], "Later": []}
    for it in items:
        d = it["date_iso"]
        if d < today_iso:
            buckets["Overdue"].append(it)
        elif d == today_iso:
            buckets["Today"].append(it)
        elif d == tomorrow_iso:
            buckets["Tomorrow"].append(it)
        elif d <= week_end_iso:
            buckets["This week"].append(it)
        else:
            buckets["Later"].append(it)
    return [(label, rows) for label, rows in buckets.items() if rows]
