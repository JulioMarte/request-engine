"""Append the T4 and «cita de otra persona» grants as immutable tenant-controller-v14.

Owner decisions:

* 2026-11-11: staff move an appointment booked under the wrong person to the right
  patient instead of cancelling and rebooking: ``appointments.change_subject`` (HUMAN
  staff only, enforced by the operation; delegable to reception);
* 2026-11-10 (``request-engine-app/docs/planes/
  datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`` §4, §6 T4): a closed day
  offers held alternative times to every affected patient, paced, with a staff call
  list: ``appointments.closure_offers_start`` (the panel, or the owner's bot for the
  business Party it represents), ``appointments.closure_offers_read`` (progress and
  call list) and ``appointments.closure_offers_manage`` (stop, record a call; HUMAN
  staff only). The patient's answer reuses ``appointments.reschedule`` /
  ``appointments.read`` (no new patient-assistant grant).

``tenant-controller-v14`` = immutable v13 plus exactly the delegable grants in
``_V14_GRANTS``. Existing roots move only through platform-approved adoption (v1-v13 ->
v14); v14 self-adoption is rejected. This migration adopts nothing.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption); the delegated
  capabilities are Booking's.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive. One private catalog row; the two adoption target
  CHECK constraints widen to v6-v14; two definer functions are re-created from their
  installed text through unique anchors (identity, locks, ownership and ACLs preserved).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT of consent/apply unchanged; only accepted keys change.
* Tenant/RLS/roles: no new table, privilege, role or runtime callable.
* Roll-forward: no principal, grant or adoption fact is backfilled. Downgrade refused.
* Falsification: tests/db/test_initial_controller_policy.py,
  tests/db/test_tenant_controller_v9_adoption.py and
  tests/architecture/test_owner_authority_coverage.py.
"""

import json

from alembic import op
from sqlalchemy import text

revision: str = "0025_tenant_controller_v14"
down_revision: str | None = "0024_closure_offers"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V14_GRANTS: tuple[tuple[str, str], ...] = (
    ("appointments.change_subject", "operational"),
    ("appointments.closure_offers_start", "operational"),
    ("appointments.closure_offers_read", "operational"),
    ("appointments.closure_offers_manage", "operational"),
)

_V1_TO_V12 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12'"
)
_V1_TO_V13 = _V1_TO_V12 + ",'tenant-controller-v13'"
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14'"
)


def _replace_function_text(signature: str, replacements: tuple[tuple[str, str], ...]) -> None:
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    for old, new in replacements:
        if definition.count(old) != 1:
            raise RuntimeError(f"Expected unique migration anchor in {signature}: {old}")
        definition = definition.replace(old, new, 1)
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    delta = json.dumps(
        [
            {"capability_key": key, "authority_plane": plane, "delegable": True}
            for key, plane in _V14_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v14',14,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v13'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v14') THEN
                RAISE EXCEPTION 'v14 requires immutable v13 policy';
            END IF;
        END $$;
        ALTER TABLE request_engine.controller_policy_adoption_requests
            DROP CONSTRAINT controller_policy_adoption_requests_target_policy_key_check,
            ADD CONSTRAINT controller_policy_adoption_requests_target_policy_key_check
                CHECK(target_policy_key IN ({_TARGETS}));
        ALTER TABLE request_engine.controller_policy_adoption_facts
            DROP CONSTRAINT controller_policy_adoption_facts_target_policy_key_check,
            ADD CONSTRAINT controller_policy_adoption_facts_target_policy_key_check
                CHECK(target_policy_key IN ({_TARGETS}));
    """)
    _replace_function_text(
        "request_cmd.request_controller_policy_adoption(uuid,bigint,text,text,text,uuid)",
        (
            # Known-policy guard: v14 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v12','tenant-controller-v13')",
                "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v13')",
                "WHERE policy_key='tenant-controller-v14')",
            ),
            # Adoptable sources for new consent: v1-v13 (v14 self-adoption rejected).
            (
                "'tenant-controller-v11','tenant-controller-v12') THEN",
                "'tenant-controller-v11','tenant-controller-v12','tenant-controller-v13') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v13',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v14',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v13',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v14',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                f"({_V1_TO_V12}))",
                f"({_V1_TO_V12}))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v14'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V13}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
