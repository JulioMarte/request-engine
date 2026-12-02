"""Queue turn estimates log and turn notice purposes (design ``fila`` Q2).

Owner request (2026-11-11): the client is told an honest range, kept informed of
delays and called when it is their turn; the engine learns and measures how often the
range was right so it can widen it by itself.

* ``queue_estimate_log``: every range given to a client (ticket read or notice) - an
  advisory fact, never authority. Coverage («the call fell inside the range») is measured
  from it; the estimator widens a queue's ranges when its recent coverage drops below 70 %.
* ``organization_channel_policies.purpose`` accepts the turn notices
  ``queue_turn_approaching``, ``queue_turn_window_changed``, ``queue_turn_next``,
  ``queue_called``, ``queue_doctor_delayed`` and ``queue_day_cancelled`` so an owner can
  order channels or switch each one off with the existing configure operation.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (estimate log); Communications (channel policy vocabulary).
* Guarantees: INV-TENANT-001 (RLS forced), INV-PATIENT-NOTICE-001 (closed purpose
  vocabulary, strict superset), INV-QUEUE-ESTIMATE-001 (advisory only: the log never feeds
  order, policy or authority).
* Change class: CONTROLLED additive; one CHECK replaced by a strict superset.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: the log is append-only, written in the reading or
  notice transaction without locks beyond the entry's tenant row visibility.
* Roll-forward only.
* Falsification: tests/e2e/test_queue_turn_notices_http.py.
"""

from alembic import op

revision: str = "0028_queue_estimates_notices"
down_revision: str | None = "0027_tenant_controller_v15"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS = (
    "'appointment_confirmation'::text, 'appointment_reminder'::text, "
    "'attendance_confirmation_request'::text, 'slot_offer_available'::text, "
    "'operational_recovery_impact'::text, 'operational_recovery_rescheduled'::text, "
    "'third_party_consent'::text, 'reservation_changed'::text, "
    "'reservation_cancelled'::text, 'follow_up_due'::text"
)
_ADDED = (
    "'queue_turn_approaching'::text, 'queue_turn_window_changed'::text, "
    "'queue_turn_next'::text, 'queue_called'::text, 'queue_doctor_delayed'::text, "
    "'queue_day_cancelled'::text"
)

_LOG = """
CREATE TABLE request_engine.queue_estimate_log (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    queue_entry_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    issued_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    issued_via text NOT NULL,
    state text NOT NULL,
    basis text,
    sample_count integer NOT NULL,
    ahead_total integer NOT NULL,
    ahead_on_site integer NOT NULL,
    ahead_remote integer NOT NULL,
    earliest_at timestamp with time zone NOT NULL,
    likely_at timestamp with time zone NOT NULL,
    latest_at timestamp with time zone NOT NULL,
    recommended_arrival_at timestamp with time zone NOT NULL,
    CONSTRAINT queue_estimate_log_pkey PRIMARY KEY (id),
    CONSTRAINT queue_estimate_log_via_check
        CHECK (issued_via IN ('ticket_read', 'notice', 'join')),
    CONSTRAINT queue_estimate_log_state_check
        CHECK (state IN ('known', 'cold_start', 'doctor_not_started')),
    CONSTRAINT queue_estimate_log_range_check
        CHECK (earliest_at <= likely_at AND likely_at <= latest_at),
    CONSTRAINT queue_estimate_log_counts_check CHECK (
        sample_count >= 0 AND ahead_total >= 0 AND ahead_on_site >= 0 AND ahead_remote >= 0
    ),
    CONSTRAINT queue_estimate_log_entry_fkey
        FOREIGN KEY (organization_id, queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id),
    CONSTRAINT queue_estimate_log_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id)
);
CREATE INDEX queue_estimate_log_entry_idx
    ON request_engine.queue_estimate_log USING btree
       (organization_id, queue_entry_id, issued_at DESC);
CREATE INDEX queue_estimate_log_queue_idx
    ON request_engine.queue_estimate_log USING btree
       (organization_id, service_queue_id, issued_at);
ALTER TABLE request_engine.queue_estimate_log OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.queue_estimate_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.queue_estimate_log FORCE ROW LEVEL SECURITY;
CREATE POLICY queue_estimate_log_tenant_policy ON request_engine.queue_estimate_log
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.queue_estimate_log FROM PUBLIC;
GRANT SELECT, INSERT ON TABLE request_engine.queue_estimate_log TO request_engine_app;
GRANT ALL ON TABLE request_engine.queue_estimate_log TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(
        f"""
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_check CHECK (
        purpose = ANY (ARRAY[{_PREVIOUS}, {_ADDED}])
    );
"""
    )
    op.execute(_LOG)


def downgrade() -> None:
    raise RuntimeError("queue estimate history is advisory history; roll forward")
