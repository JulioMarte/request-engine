"""Organization channel policies for business-initiated patient notices and follow-up recall.

Business need (owner plan ``atencion-autonoma`` phases 2 and 3, 2026-11-08): the engine
tells a patient when the business (not the patient) moved or cancelled an appointment,
when a closed day or provider block now covers an appointment, and when a per-service
follow-up recall falls due. Communications creates these intents with the purposes
``reservation_changed``, ``reservation_cancelled`` and ``follow_up_due``. An
organization must be able to order their channels or switch each purpose off through
the existing ``communications_set_channel_policy`` operation, whose table CHECK keeps a
closed purpose vocabulary.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications (transactional delivery intent and channel policy).
* Guarantees: INV-TENANT-001 (unchanged), INV-OUTBOX-001 (unchanged),
  the new INV-PATIENT-NOTICE-001.
* Change class: CONTROLLED additive. One CHECK replaced by a strict superset; no
  table, column, function, role, RLS or privilege change.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged; the configure command keeps its
  authority, idempotency and optimistic-revision protocol.
* Roll-forward: nothing is backfilled. Downgrade restores the previous CHECK and
  refuses while a row for one of the new purposes exists.
* Falsification: tests/e2e/test_patient_notices_http.py stores a disabled
  ``reservation_cancelled`` row (accepted only by the new CHECK) and proves a staff
  cancellation then creates no task; the configure command itself is unchanged.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0015_patient_notice_purposes"
down_revision: str | None = "0014_agent_representations"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS = (
    "'appointment_confirmation'::text, 'appointment_reminder'::text, "
    "'attendance_confirmation_request'::text, 'slot_offer_available'::text, "
    "'operational_recovery_impact'::text, 'operational_recovery_rescheduled'::text, "
    "'third_party_consent'::text"
)
_ADDED = "'reservation_changed'::text, 'reservation_cancelled'::text, 'follow_up_due'::text"


def _replace_check(purposes: str) -> None:
    op.execute(
        f"""
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_check CHECK (
        purpose = ANY (ARRAY[{purposes}])
    );
"""
    )


def upgrade() -> None:
    _replace_check(f"{_PREVIOUS}, {_ADDED}")


def downgrade() -> None:
    in_use = (
        op.get_bind()
        .execute(
            text(
                "SELECT count(*) FROM request_engine.organization_channel_policies "
                "WHERE purpose IN ('reservation_changed', 'reservation_cancelled', "
                "'follow_up_due')"
            )
        )
        .scalar_one()
    )
    if in_use:
        raise RuntimeError("channel policies exist for patient notice purposes; roll forward")
    _replace_check(_PREVIOUS)
