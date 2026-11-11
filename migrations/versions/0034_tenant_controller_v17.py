"""Append the queue return grant (F7g) as immutable tenant-controller-v17.

Owner request (2026-11-11, live test as the secretary): a called patient who is not at
the desk (bathroom, outside) goes back to the waiting line without losing their place.
``queue.return_to_waiting`` is its own capability (a semantic command with a revision
fence and a placement choice that reverses a call), not a facet of ``queue.call_next``
(server-selected, advances the line, no revision fence); v16 is immutable and already
adopted in development, so the grant needs a new manifest.

``tenant-controller-v17`` = immutable v16 plus exactly the delegable grant in
``_V17_GRANTS``. Existing roots move only through platform-approved adoption (v1-v16 ->
v17); v17 self-adoption is rejected. This migration adopts nothing.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption); the delegated
  capability is Queue's.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive. One private catalog row; the two adoption target
  CHECK constraints widen to v6-v17; two definer functions are re-created from their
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

revision: str = "0034_tenant_controller_v17"
down_revision: str | None = "0033_queue_entry_returns"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V17_GRANTS: tuple[tuple[str, str], ...] = (("queue.return_to_waiting", "operational"),)

_V1_TO_V15 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12',"
    "'tenant-controller-v13','tenant-controller-v14','tenant-controller-v15'"
)
_V1_TO_V16 = _V1_TO_V15 + ",'tenant-controller-v16'"
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14',"
    "'tenant-controller-v15','tenant-controller-v16','tenant-controller-v17'"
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
            for key, plane in _V17_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v17',17,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v16'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v17') THEN
                RAISE EXCEPTION 'v17 requires immutable v16 policy';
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
            # Known-policy guard: v17 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v15','tenant-controller-v16')",
                "'tenant-controller-v15','tenant-controller-v16','tenant-controller-v17')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v16')",
                "WHERE policy_key='tenant-controller-v17')",
            ),
            # Adoptable sources for new consent: v1-v16 (v17 self-adoption rejected).
            (
                "'tenant-controller-v14','tenant-controller-v15') THEN",
                "'tenant-controller-v14','tenant-controller-v15','tenant-controller-v16') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v16',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v17',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v16',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v17',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                f"({_V1_TO_V15}))",
                f"({_V1_TO_V15}))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v17'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V16}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
