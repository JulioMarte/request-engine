"""Staff can move an appointment to the right patient («esta cita es de otra persona»).

Owner request (2026-11-11): reception books under the wrong person (the caller instead of
the patient, a homonym) and today can only cancel and rebook, which loses the slot.
``appointments_change_subject`` (HUMAN staff, ``appointments.change_subject``) keeps the
time, Resources, service and Location and changes ``reservations.subject_party_id``.

Change (expand-only):

* ``reservations.subject_changed_at``: when the subject last changed (NULL = never). The
  attendance answer belongs to the person who gave it, so the current answer is the
  latest response recorded **after** that instant (``attendance_responses`` stays
  append-only history: nothing is deleted). Communications keys the re-planned reminders
  of a changed subject by this instant, so the new patient gets them and the old
  patient's pending ones are withdrawn.
* ``reservation_subject_changes``: append-only provenance (old subject, new subject, who,
  when, optional reason) next to the audit record.
* ``request_read.reservation_status_v1``, ``reservation_day_v1`` and
  ``reservation_calendar_v1`` are re-created from their installed definitions with the
  attendance lateral narrowed to responses after ``subject_changed_at`` (unique anchor,
  same columns, same options/owner/ACL).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Booking (Reservation subject).
* Guarantees: INV-RESERVATION-BOOKED-BY-001 (booked-by provenance stays immutable; the
  booker's authority is recomputed against the new subject), INV-AUTHORITY-001,
  INV-TENANT-001, INV-PROVENANCE-001 (old and new subject recorded).
* Change class: CONTROLLED additive. Existing rows keep ``subject_changed_at`` NULL so
  every current read is unchanged.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: Reservation FOR UPDATE (same root as reschedule),
  new Party FOR SHARE, queue entries FOR SHARE (served guard); write subject +
  ``subject_changed_at`` + revision; append change row, audit and
  ``reservation.subject_changed.v1``.
* Tenant/RLS/roles: the new table is tenant-isolated (RLS forced); the runtime may only
  INSERT and SELECT it (history by privilege).
* Roll-forward only.
* Falsification: tests/e2e/test_reservation_subject_change_http.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0023_reservation_subject_change"
down_revision: str | None = "0022_tenant_controller_v13"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
ALTER TABLE request_engine.reservations
    ADD COLUMN subject_changed_at timestamp with time zone;

CREATE TABLE request_engine.reservation_subject_changes (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    reservation_id uuid NOT NULL,
    old_subject_party_id uuid NOT NULL,
    new_subject_party_id uuid NOT NULL,
    changed_by_principal_id uuid NOT NULL,
    reason text,
    changed_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT reservation_subject_changes_pkey PRIMARY KEY (id),
    CONSTRAINT reservation_subject_changes_distinct_check
        CHECK (old_subject_party_id <> new_subject_party_id),
    CONSTRAINT reservation_subject_changes_reason_check CHECK (
        reason IS NULL OR (reason = btrim(reason) AND char_length(reason) BETWEEN 1 AND 250)
    ),
    CONSTRAINT reservation_subject_changes_reservation_fkey
        FOREIGN KEY (organization_id, reservation_id)
        REFERENCES request_engine.reservations (organization_id, id),
    CONSTRAINT reservation_subject_changes_old_fkey
        FOREIGN KEY (organization_id, old_subject_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT reservation_subject_changes_new_fkey
        FOREIGN KEY (organization_id, new_subject_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT reservation_subject_changes_principal_fkey
        FOREIGN KEY (organization_id, changed_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
ALTER TABLE request_engine.reservation_subject_changes OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.reservation_subject_changes ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.reservation_subject_changes FORCE ROW LEVEL SECURITY;
CREATE POLICY reservation_subject_changes_tenant_policy
    ON request_engine.reservation_subject_changes
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE INDEX reservation_subject_changes_reservation_idx
    ON request_engine.reservation_subject_changes
    USING btree (organization_id, reservation_id, changed_at DESC);
REVOKE ALL ON TABLE request_engine.reservation_subject_changes FROM PUBLIC;
-- History by privilege: the runtime records a change and reads it, never edits it.
GRANT SELECT, INSERT ON TABLE request_engine.reservation_subject_changes
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.reservation_subject_changes TO request_engine_admin;
"""

_VIEWS = (
    "request_read.reservation_status_v1",
    "request_read.reservation_day_v1",
    "request_read.reservation_calendar_v1",
)
# pg_get_viewdef under search_path pg_catalog qualifies every request_engine relation.
_ANCHOR = "WHERE a.organization_id = r.organization_id AND a.reservation_id = r.id\n"
_REPLACEMENT = (
    "WHERE a.organization_id = r.organization_id AND a.reservation_id = r.id"
    " AND (r.subject_changed_at IS NULL OR a.responded_at > r.subject_changed_at)\n"
)


def _narrow_attendance_lateral(view: str) -> None:
    bind = op.get_bind()
    bind.exec_driver_sql("SET LOCAL search_path TO pg_catalog")
    definition = str(
        bind.execute(
            text("SELECT pg_get_viewdef(CAST(:view AS regclass), true)"), {"view": view}
        ).scalar_one()
    )
    options = bind.execute(
        text("SELECT reloptions FROM pg_class WHERE oid = CAST(:view AS regclass)"),
        {"view": view},
    ).scalar_one()
    if definition.count(_ANCHOR) != 1:
        raise RuntimeError(f"Expected unique attendance anchor in {view}")
    definition = definition.replace(_ANCHOR, _REPLACEMENT, 1)
    with_clause = f" WITH ({', '.join(options)})" if options else ""
    bind.exec_driver_sql(
        f"CREATE OR REPLACE VIEW {view}{with_clause} AS {definition}".replace("%", "%%")
    )
    bind.exec_driver_sql("RESET search_path")


def upgrade() -> None:
    op.execute(_SCHEMA)
    for view in _VIEWS:
        _narrow_attendance_lateral(view)


def downgrade() -> None:
    raise RuntimeError("reservation subject changes are history; roll forward")
