"""Hard-delete to-dos whose 1-day undo window has expired.

Shared by the nightly purge cron (every manager) and the To Do page's
opportunistic purge (one manager)."""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core.models import ActionItem, ActionItemManager
from core.services.audit import log_mutation
def expired_todos():
    cutoff = timezone.now() - timedelta(days=ActionItemManager.UNDO_WINDOW_DAYS)
    # Cross-tenant on purpose (a cron over every manager), like the
    # TeamMember purge above; each audit row carries its own manager_id.
    return ActionItem.objects.filter(deleted_at__lt=cutoff)


def purge_expired_todos(manager_id=None) -> int:
    """Hard-delete to-dos past the 1-day undo window, auditing each first.
    With manager_id, only that manager's rows (the To Do page's
    opportunistic purge)."""
    qs = expired_todos()
    if manager_id is not None:
        qs = qs.filter(manager_id=manager_id)
    rows = list(qs)
    if not rows:
        return 0
    with transaction.atomic():
        for t in rows:
            log_mutation(t.manager_id, "delete", "ActionItem", t.id,
                         f"Purged expired deleted to-do: {t.description[:60]}",
                         actor="system")
        ActionItem.objects.filter(pk__in=[t.pk for t in rows]).delete()
    return len(rows)
