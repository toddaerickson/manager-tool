"""Django models for the manager-tool migration target.

Generated from `python manage.py inspectdb` against the Neon dev branch
after applying scripts/migrate_p2_config_to_id_pk.sql, then hand-cleaned:

- TenantManager wired on every tenant-scoped model (audit C1 parity).
- The Streamlit-era `sessions` and `login_attempts` tables were dropped in
  Phase 8 (migration 0006); django-allauth replaces both.
- `managed = False` on Streamlit's schema_migrations ledger — Django uses
  django_migrations instead; the old ledger stays as a frozen artifact.
- ON DELETE behavior matches the actual PG constraints:
  * NO ACTION → models.DO_NOTHING (the DB enforces; Django stays out)
  * ON DELETE SET NULL → models.SET_NULL  (events.parent_event_id and
    one_on_one_sessions.event_id only)
- Meta.indexes mirrors M5's hot-path btree indexes (queried from
  pg_indexes); the partial index on events(manager_id, parent_event_id)
  uses Django's `condition=Q(parent_event_id__isnull=False)`.
  NOTE: Django enforces a 30-char index-name limit (Oracle compat) so a
  few names here are shortened vs. the actual DB names. Since Phase 2
  fake-applies the initial migration, Django never tries to create or
  rename these indexes — the short names exist only in Django's
  migration ledger; the long-named DB indexes do the real work at
  query time. Phase 8 cleanup may align them.

Date-shape note: TextField on `*_date` columns reflects how the data is
stored (TEXT 'YYYY-MM-DD' on both backends — see CLAUDE.md). DO NOT
auto-convert to DateField; the per-PR date-shape grep check exists to
catch helpers that assume string dates.
"""

from django.db import models
from django.db.models import Q

from .managers import TenantManager


# ============================================================
# Auth-adjacent (Manager keeps real data; allauth replaces the rest)
# ============================================================


class Manager(models.Model):
    username = models.TextField(unique=True)
    display_name = models.TextField()
    email = models.TextField(blank=True, null=True)
    password_hash = models.TextField()
    work_schedule = models.TextField(blank=True, null=True)
    timezone = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "managers"


class User(models.Model):
    """Google OAuth user records (distinct from Manager — Phase 3 will
    decide the bridging strategy with django-allauth)."""

    google_id = models.TextField(unique=True)
    email = models.TextField()
    name = models.TextField(blank=True, null=True)
    picture = models.TextField(blank=True, null=True)
    last_login = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "users"


class SchemaMigration(models.Model):
    """Streamlit's migration ledger. Django uses django_migrations; this
    stays as a frozen artifact so re-running Streamlit (during the dual-
    run window) doesn't blow up. Decision: see manager-tool-django/README.md."""

    id = models.TextField(primary_key=True)
    applied_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        managed = False
        db_table = "schema_migrations"


# ============================================================
# Per-tenant config (was composite-PK; now id PK + unique_together)
# ============================================================


class Config(models.Model):
    """Per-manager key/value config. Phase 2 schema change (see
    scripts/migrate_p2_config_to_id_pk.sql) added the id PK and the
    unique index on (manager_id, key). Use `Config.objects.update_or_create(
    manager_id=X, key=Y, defaults={'value': Z})` as the upsert; matches
    the existing Streamlit `set_config()` semantics."""

    id = models.BigAutoField(primary_key=True)
    manager_id = models.IntegerField(db_index=True)
    key = models.TextField()
    value = models.TextField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "config"
        unique_together = (("manager_id", "key"),)


# ============================================================
# Tenant-scoped data (every model below uses TenantManager)
# ============================================================


class SoftDeleteTenantManager(TenantManager):
    """Adds soft-delete-aware queries on top of TenantManager.

    `for_manager(X)` keeps its original semantic (returns ALL rows for
    the manager, including soft-deleted) so existing callers and
    cross-tenant tests don't change shape. Use `active_for_manager(X)`
    in views/services that should never see deleted rows; use
    `recently_deleted_for_manager(X)` for the undo UI. Subclasses set
    UNDO_WINDOW_DAYS to their retention window.
    """

    UNDO_WINDOW_DAYS = 30

    def active_for_manager(self, manager_id):
        return self.for_manager(manager_id).filter(deleted_at__isnull=True)

    def recently_deleted_for_manager(self, manager_id):
        from django.utils import timezone
        from datetime import timedelta
        cutoff = timezone.now() - timedelta(days=self.UNDO_WINDOW_DAYS)
        return (
            self.for_manager(manager_id)
            .filter(deleted_at__isnull=False, deleted_at__gte=cutoff)
            .order_by("-deleted_at")
        )


class TeamMemberManager(SoftDeleteTenantManager):
    """Members keep a 30-day undo window (hard-deleted by the
    purge_deleted_team_members cron)."""

    UNDO_WINDOW_DAYS = 30


class ActionItemManager(SoftDeleteTenantManager):
    """To-dos keep a 1-day undo window ("Recently deleted" on the To Do
    page). Expired rows are hard-deleted opportunistically on To Do
    page load — no cron needed at this scale."""

    UNDO_WINDOW_DAYS = 1


class TeamMember(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    name = models.TextField()
    email = models.TextField(blank=True, null=True)
    role = models.TextField(blank=True, null=True)
    start_date = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)
    # Soft-delete with 30-day undo window. NULL = active. Streamlit
    # doesn't know about this column (it's Django-only); during the
    # dual-run window Streamlit may show soft-deleted members.
    # Hard-delete after the undo window happens via a management command
    # wired to a Render Cron in Phase 6.
    deleted_at = models.DateTimeField(blank=True, null=True, db_index=True)
    # Comma-separated nicknames ("Bob, Bobby"). Never sent to the AI:
    # they widen what coaching/privacy.py replaces with a token.
    aliases = models.TextField(blank=True, null=True)

    objects = TeamMemberManager()

    def __str__(self):
        # Used by ModelChoiceField in dropdowns (EventForm participant
        # picker); without this, options render as "TeamMember object (1)".
        return self.name

    class Meta:
        db_table = "team_members"
        indexes = [
            models.Index(fields=["manager_id"], name="ix_team_members_manager"),
        ]


class KnownPerson(models.Model):
    """A person (not a current TeamMember) whose name must never be sent
    to the AI provider: former directs (a tombstone written when
    purge_deleted_team_members hard-deletes them, because old notes
    still mention them) and anyone the manager lists by hand (boss,
    peers, clients, candidates). Read by coaching/privacy.py."""

    SOURCE_CHOICES = [("manual", "Added by you"), ("former_direct", "Former direct")]

    manager_id = models.IntegerField(db_index=True)
    name = models.TextField()
    aliases = models.TextField(blank=True, null=True)
    source = models.TextField(choices=SOURCE_CHOICES, default="manual")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    def __str__(self):
        return self.name

    class Meta:
        db_table = "known_people"
        ordering = ["name"]


class Event(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    title = models.TextField()
    event_type = models.TextField()
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING, blank=True, null=True)
    scheduled_date = models.TextField()
    scheduled_time = models.TextField()
    duration_minutes = models.IntegerField(blank=True, null=True)
    location = models.TextField(blank=True, null=True)
    agenda = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    calendar_invite_sent = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)
    # Recurring events (audit PR 4): parent_event has ON DELETE SET NULL
    recurrence_rule = models.TextField(blank=True, null=True)
    parent_event = models.ForeignKey("self", models.SET_NULL, blank=True, null=True)
    recurrence_warned_at = models.TextField(blank=True, null=True)

    objects = TenantManager()

    def __str__(self):
        # Used by ModelChoiceField in dropdowns (e.g., the To Do form's
        # "Related event" picker). Without this, options render as
        # "Event object (1)".
        date = self.scheduled_date or "?"
        title = self.title or "(untitled)"
        return f"{title} ({date})"

    class Meta:
        db_table = "events"
        indexes = [
            models.Index(
                fields=["manager_id", "scheduled_date", "status"],
                name="ix_events_manager_date_status",
            ),
            # Partial index — only rows where parent_event_id IS NOT NULL.
            # This index supersedes the plain ix_events_parent (dropped in
            # migration 0008): the partial index is queried on the join key
            # (parent_event_id) for the same use cases, while also covering
            # manager_id for tenant-scoped lookups.
            models.Index(
                fields=["manager_id", "parent_event"],
                name="ix_events_manager_parent",
                condition=Q(parent_event__isnull=False),
            ),
        ]


class ActionItem(models.Model):
    # The DB CHECK allows pending, in_progress, completed. No UI sets
    # in_progress, but legacy rows may carry it: every "open to-do" query
    # (list, digest, dashboard, analytics, coaching) uses this, so such a
    # row is never invisible or uncounted.
    OPEN_STATUSES = ("pending", "in_progress")

    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    event = models.ForeignKey(Event, models.SET_NULL, blank=True, null=True)
    one_on_one_session = models.ForeignKey(
        "OneOnOneSession", models.SET_NULL, blank=True, null=True,
    )
    description = models.TextField()
    # `assignee` stays in DB for back-compat with existing rows but is
    # no longer exposed in the form — to-dos are the manager's own list,
    # work entrusted to a direct goes in Delegations. Dropped in Phase 8.
    assignee = models.TextField(blank=True, null=True)
    due_date = models.TextField(blank=True, null=True)
    # Optional time-of-day for due_date. NULL = date-only ("by end of
    # day"). Format "HH:MM" — same as Event.scheduled_time. Added Phase
    # 5.3.1 per user feedback.
    due_time = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    # Soft delete — "Recently deleted" undo window on the To Do page.
    # NULL = live row. Same pattern as TeamMember.deleted_at (indexed:
    # the undo-window and purge queries filter on it every page load).
    deleted_at = models.DateTimeField(blank=True, null=True, db_index=True)
    # Priority star — starred rows sort first on the To Do list and
    # dashboard next-actions. A flag, not a level, by design.
    starred = models.BooleanField(default=False)

    objects = ActionItemManager()

    class Meta:
        db_table = "action_items"
        indexes = [
            models.Index(
                fields=["manager_id", "status", "due_date"],
                name="ix_action_mgr_status_due",
            ),
        ]


class OneOnOneSession(models.Model):
    manager = models.ForeignKey(Manager, models.DO_NOTHING)
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    event = models.ForeignKey(Event, models.SET_NULL, blank=True, null=True)
    session_date = models.TextField()
    direct_notes = models.TextField(blank=True, null=True)
    manager_notes = models.TextField(blank=True, null=True)
    followup_notes = models.TextField(blank=True, null=True)
    tags = models.TextField(blank=True, null=True)
    status = models.TextField(
        default="draft",
        choices=[("draft", "Draft"), ("completed", "Completed")],
    )
    # Pre-1:1 AI prep brief (roadmap PR 8). prep_brief_requested_at is
    # the poll timeout anchor: the HTMX pending partial flips to an
    # explicit "failed — retry" state ~60s after it, so a dead
    # generation thread (worker restart mid-call is EXPECTED under
    # gthread) can never leave an eternal "Generating…" spinner.
    prep_brief = models.TextField(blank=True, null=True)
    prep_brief_requested_at = models.DateTimeField(blank=True, null=True)
    # How long the 1:1 actually ran (roadmap PR 10, v2 gap). NULL =
    # not recorded. Distinct from Event.duration_minutes (the SCHEDULED
    # length); autosaved from the meeting detail page.
    actual_duration_minutes = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "one_on_one_sessions"
        unique_together = (("manager", "team_member", "session_date"),)
        indexes = [
            models.Index(fields=["manager"], name="ix_one_on_one_sessions_manager"),
            models.Index(
                fields=["team_member", "-session_date"],
                name="ix_one_on_one_member_date",
            ),
        ]

    DURATION_MAX_MINUTES = 1440

    @staticmethod
    def normalize_duration(raw: str | None, current: int | None) -> int | None:
        """Normalize an actual-duration input (roadmap PR 10, sibling of
        normalize_tags so every write path shares one rule set):
        '' clears (None); a numeric string — decimals included, since
        <input type=number> submits '45.5' — clamps into 0..1440;
        anything unparseable keeps `current`, so garbage can never
        silently null a recorded value."""
        s = (raw or "").strip()
        if s == "":
            return None
        try:
            # float() first: accepts '45.5'; int(float('nan')) raises
            # ValueError and int(float('1e999')) raises OverflowError —
            # both fall through to keeping the stored value.
            return min(max(int(float(s)), 0),
                       OneOnOneSession.DURATION_MAX_MINUTES)
        except (ValueError, OverflowError):
            return current

    @staticmethod
    def normalize_tags(raw: str | None) -> str:
        """Normalize a raw tags input into the canonical CSV storage form.

        Lowercases, trims each tag, drops empties, dedupes preserving first-seen
        order. Returns "" when nothing is left so callers can store NULL via
        `or None`.
        """
        if not raw:
            return ""
        seen: list[str] = []
        for piece in raw.split(","):
            t = piece.strip().lower()
            if t and t not in seen:
                seen.append(t)
        return ",".join(seen)

    @property
    def tags_list(self) -> list[str]:
        if not self.tags:
            return []
        return [t for t in self.tags.split(",") if t]


class Delegation(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING, blank=True, null=True)
    one_on_one_session = models.ForeignKey(
        OneOnOneSession, models.SET_NULL, blank=True, null=True,
        related_name="delegations",
    )
    task = models.TextField()
    outcome_expected = models.TextField(blank=True, null=True)
    autonomy_level = models.TextField(blank=True, null=True)
    check_in_date = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "delegations"
        indexes = [
            models.Index(
                fields=["manager_id", "status", "check_in_date"],
                name="ix_deleg_mgr_status_checkin",
            ),
        ]


class Feedback(models.Model):
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    event = models.ForeignKey(Event, models.SET_NULL, blank=True, null=True)
    feedback_type = models.TextField()
    situation = models.TextField(blank=True, null=True)
    behavior = models.TextField(blank=True, null=True)
    impact = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)

    objects = TenantManager()

    class Meta:
        db_table = "feedback"
        indexes = [
            models.Index(
                fields=["team_member", "created_at"],
                name="ix_feedback_member_created",
            ),
        ]


class Goal(models.Model):
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    quarter = models.TextField()
    description = models.TextField()
    key_results = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    target_date = models.TextField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "goals"
        indexes = [
            models.Index(
                fields=["manager_id", "target_date"],
                name="ix_goals_manager_target",
            ),
        ]


class Skill(models.Model):
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    skill_name = models.TextField()
    proficiency = models.TextField(blank=True, null=True)
    is_strength = models.IntegerField(blank=True, null=True)
    is_growth_area = models.IntegerField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)

    objects = TenantManager()

    class Meta:
        db_table = "skills"


class DevelopmentPlan(models.Model):
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    title = models.TextField()
    description = models.TextField(blank=True, null=True)
    target_date = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)

    objects = TenantManager()

    class Meta:
        db_table = "development_plans"


class Milestone(models.Model):
    plan = models.ForeignKey(DevelopmentPlan, models.DO_NOTHING)
    description = models.TextField()
    target_date = models.TextField(blank=True, null=True)
    completed = models.IntegerField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)

    objects = TenantManager()

    class Meta:
        db_table = "milestones"


class Decision(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    title = models.TextField()
    context = models.TextField(blank=True, null=True)
    alternatives = models.TextField(blank=True, null=True)
    rationale = models.TextField(blank=True, null=True)
    expected_outcome = models.TextField(blank=True, null=True)
    review_date = models.TextField(blank=True, null=True)
    status = models.TextField(blank=True, null=True)
    actual_outcome = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "decisions"


class JournalEntry(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    entry_date = models.TextField()
    entry_type = models.TextField()
    content = models.TextField(blank=True, null=True)
    mood = models.IntegerField(blank=True, null=True)
    energy = models.IntegerField(blank=True, null=True)
    private_notes = models.TextField(blank=True, null=True)
    tags = models.TextField(blank=True, null=True)
    coaching_response = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "journal_entries"
        indexes = [
            models.Index(
                fields=["manager_id", "entry_date"],
                name="ix_journal_mgr_date",
            ),
        ]


class RunningNote(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING, blank=True, null=True)
    note_date = models.TextField()
    content = models.TextField()
    category = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "running_notes"
        indexes = [
            models.Index(
                fields=["team_member", "note_date"],
                name="ix_running_notes_member_date",
            ),
        ]


class CareerConversation(models.Model):
    team_member = models.ForeignKey(TeamMember, models.DO_NOTHING)
    conversation_date = models.TextField()
    topic = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    next_steps = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)

    objects = TenantManager()

    class Meta:
        db_table = "career_conversations"


class SelfAssessment(models.Model):
    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    week_date = models.TextField()
    dimension = models.TextField()
    score = models.IntegerField()
    created_at = models.DateTimeField(blank=True, null=True)

    objects = TenantManager()

    class Meta:
        db_table = "self_assessments"
        unique_together = (("manager_id", "week_date", "dimension"),)


# ============================================================
# Audit log (D3 — HR data mutation tracking)
# ============================================================


class AuditLog(models.Model):
    """Immutable log of data mutations on HR-sensitive models.

    Flagged by /review-as audit on PR #67: feedback, career dev,
    delegations, and goals contain HR-sensitive data. Any create/update/
    delete should be traceable for compliance.

    This is Django-only (no Streamlit equivalent). The table is created
    by a Django migration, not the Streamlit migration runner.
    """

    ACTION_CHOICES = [
        ("create", "Create"),
        ("update", "Update"),
        ("delete", "Delete"),
    ]

    ACTOR_TYPE_CHOICES = [
        ("user", "User"),
        ("system", "System"),
    ]

    manager_id = models.IntegerField(db_index=True)
    action = models.TextField()  # create / update / delete
    entity_type = models.TextField()  # e.g. "TeamMember", "Feedback"
    entity_id = models.IntegerField()
    summary = models.TextField()  # human-readable description
    # Distinguishes operator-driven writes from background-job writes
    # (cron purges, digest sends). Default 'user' so existing rows keep
    # their semantics — only new system writes are tagged.
    actor_type = models.TextField(choices=ACTOR_TYPE_CHOICES, default="user")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        db_table = "audit_log"
        indexes = [
            models.Index(
                fields=["manager_id", "-created_at"],
                name="ix_audit_log_mgr_created",
            ),
            models.Index(
                fields=["entity_type", "entity_id"],
                name="ix_audit_log_entity",
            ),
        ]


# ============================================================
# Inbox (personal-tool roadmap PR 4 — capture triage queue)
# ============================================================


class InboxItem(models.Model):
    """A captured thought awaiting triage. Landing spot for the global
    quick-add box (source='quick') and, in the email-in PR, the IMAP
    poller (source='email'). Each pending item is one-click converted
    into a JournalEntry / ActionItem / RunningNote / Decision, or
    dismissed; triaged_entity_* records where it went.

    status='failed' is reserved for the email poller's poison-message
    path (a malformed email must be VISIBLE here, not just in Sentry).
    message_id is the email Message-ID header, deduped PER MANAGER so a
    re-fetched email can't create a duplicate (multiple NULLs are fine
    for non-email items on both PG and SQLite).
    """

    manager_id = models.IntegerField(blank=True, null=True, db_index=True)
    source = models.TextField(
        default="quick",
        choices=[("quick", "Quick add"), ("email", "Email")],
    )
    subject = models.TextField(blank=True, null=True)
    body = models.TextField()
    from_address = models.TextField(blank=True, null=True)
    # NOT globally unique: an RFC 5322 Message-ID is minted once by the
    # sender, so the same email reaching two managers (list/BCC/forward)
    # carries one id — a global unique would silently drop the second
    # tenant's copy, and the header is sender-controlled (a cross-tenant
    # DoS). Dedupe is per-manager (see Meta.constraints). NULLs coexist.
    message_id = models.TextField(blank=True, null=True)
    received_at = models.DateTimeField(blank=True, null=True)
    status = models.TextField(
        default="pending",
        choices=[
            ("pending", "Pending"), ("triaged", "Triaged"),
            ("dismissed", "Dismissed"), ("failed", "Failed"),
        ],
    )
    triaged_entity_type = models.TextField(blank=True, null=True)
    triaged_entity_id = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        db_table = "inbox_items"
        indexes = [
            models.Index(
                fields=["manager_id", "status"],
                name="ix_inbox_mgr_status",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["manager_id", "message_id"],
                name="uq_inbox_manager_message_id",
            ),
        ]
