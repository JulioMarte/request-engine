"""Append the queue-turn grants (design ``fila`` Q1/Q2) as immutable tenant-controller-v15.

Owner decisions (2026-11-10 «el asistente trabaja como el personal»; 2026-11-11 the
WhatsApp assistant gives the client a turn number, how many are ahead and a range, and
keeps them informed):

* the assistant takes, reads and gives up a client's turn from the client's own number
  (holder-contact authority, like the waitlist): ``queue.join``, ``queue.status``,
  ``queue.leave`` (until now subject-only exclusions), ``queue.read_own`` (new: the
  holder's turns) and ``queue.arrive`` (new: «ya llegué»);
* the owner (panel, or the owner's bot for the business it represents) configures a
  queue's turn policy: ``queue.configure_policy`` (new).

``tenant-controller-v15`` = immutable v14 plus exactly the delegable grants in
``_V15_GRANTS``. Existing roots move only through platform-approved adoption (v1-v14 ->
v15); v15 self-adoption is rejected. This migration adopts nothing.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption); the delegated
  capabilities are Queue's.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive. One private catalog row; the two adoption target
  CHECK constraints widen to v6-v15; two definer functions are re-created from their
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

revision: str = "0027_tenant_controller_v15"
down_revision: str | None = "0026_queue_turns"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V15_GRANTS: tuple[tuple[str, str], ...] = (
    ("queue.join", "operational"),
    ("queue.status", "operational"),
    ("queue.leave", "operational"),
    ("queue.read_own", "operational"),
    ("queue.arrive", "operational"),
    ("queue.configure_policy", "operational"),
)

_V1_TO_V12 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12'"
)
_V1_TO_V13 = _V1_TO_V12 + ",'tenant-controller-v13'"
_V1_TO_V14 = _V1_TO_V13 + ",'tenant-controller-v14'"
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14',"
    "'tenant-controller-v15'"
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
            for key, plane in _V15_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v15',15,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v14'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v15') THEN
                RAISE EXCEPTION 'v15 requires immutable v14 policy';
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
            # Known-policy guard: v15 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v13','tenant-controller-v14')",
                "'tenant-controller-v13','tenant-controller-v14','tenant-controller-v15')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v14')",
                "WHERE policy_key='tenant-controller-v15')",
            ),
            # Adoptable sources for new consent: v1-v14 (v15 self-adoption rejected).
            (
                "'tenant-controller-v12','tenant-controller-v13') THEN",
                "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v14',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v15',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v14',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v15',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                f"({_V1_TO_V13}))",
                f"({_V1_TO_V13}))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v15'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V14}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
