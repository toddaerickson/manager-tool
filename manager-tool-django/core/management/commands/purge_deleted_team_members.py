"""Hard-delete TeamMember rows that were soft-deleted more than 30 days
ago, and to-dos soft-deleted more than 1 day ago (both undo windows
have expired).

The To Do page also purges expired to-dos when it loads; this cron is
what guarantees a deleted to-do is really gone for a manager who
doesn't open that page.

Wired to a Render Cron in Phase 6. Idempotent — safe to run repeatedly.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from core.models import KnownPerson, TeamMember, TeamMemberManager
from core.services.audit import log_mutation
from core.services.purge import expired_todos, purge_expired_todos


class Command(BaseCommand):
    help = "Hard-delete TeamMembers soft-deleted >30 days ago and to-dos >1 day ago."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be deleted without actually deleting.",
        )

    def handle(self, *args, **opts):
        cutoff = timezone.now() - timedelta(days=TeamMemberManager.UNDO_WINDOW_DAYS)
        qs = TeamMember.objects.filter(deleted_at__lt=cutoff)
        if opts["dry_run"]:
            self.stdout.write(
                f"DRY-RUN: would hard-delete {qs.count()} TeamMember row(s)"
            )
            self.stdout.write(
                f"DRY-RUN: would hard-delete {expired_todos().count()} to-do row(s)"
            )
            return

        # Audit each delete BEFORE the row goes away — we need
        # manager_id / id / name to land in the trail. Iterating is fine
        # at current scale (the purge only sees rows >30 days old).
        # actor="system" tags this as cron-driven so /audit/?actor=user
        # stays a clean operator view.
        rows = list(qs)
        # Tombstone + delete in one transaction: old notes still mention
        # these people, so their names must stay on the list
        # coaching/privacy.py hides from the AI. A purge that deleted the
        # member but lost the tombstone would silently start sending
        # their name; rolling both back is the safe failure.
        with transaction.atomic():
            for tm in rows:
                tombstone_former_direct(tm)
                log_mutation(
                    tm.manager_id, "delete", "TeamMember", tm.id,
                    f"Cron purge of soft-deleted member: {tm.name}",
                    actor="system",
                )
            qs.delete()
        self.stdout.write(f"Hard-deleted {len(rows)} TeamMember row(s)")
        self.stdout.write(f"Hard-deleted {purge_expired_todos()} to-do row(s)")



def tombstone_former_direct(tm):
    """Keep a purged member's name + nicknames (nothing else) so the AI
    privacy filter keeps replacing them in old notes. Idempotent; when a
    tombstone with this name already exists (two former directs with the
    same name), the new nicknames are merged in, never dropped."""
    if tm.manager_id is None:
        return
    kp, created = KnownPerson.objects.get_or_create(
        manager_id=tm.manager_id, name=tm.name, source="former_direct",
        defaults={"aliases": tm.aliases},
    )
    if created or not tm.aliases:
        return
    existing = [a.strip() for a in (kp.aliases or "").split(",") if a.strip()]
    seen = {a.casefold() for a in existing}
    for alias in (a.strip() for a in tm.aliases.split(",")):
        if alias and alias.casefold() not in seen:
            existing.append(alias)
            seen.add(alias.casefold())
    kp.aliases = ", ".join(existing)
    kp.save(update_fields=["aliases"])
