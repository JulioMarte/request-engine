"""Append the notification-preference grants (N2) as immutable tenant-controller-v19.

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.4): a person opts out of a notice category by chat (the patient assistant records it
with the holder's own authority) and staff read or record a client's choice. The owner
must hold the new Communications capabilities to use them and to hand them on:
``communications.preferences_read_own`` and ``communications.preferences_set_own`` to
the patient assistant (standing grant, with ``X-RE-Inbound-Contact``), and
``communications.preferences_read|manage`` to staff (directly, or to the business agent
only through each person's delegation). v18 is immutable, so the grants need a new
manifest.

``tenant-controller-v19`` = immutable v18 plus exactly the delegable grants in
``_V19_GRANTS``. Existing roots move only through platform-approved adoption (v1-v18 ->
v19); v19 self-adoption is rejected. This migration adopts nothing.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption); the delegated
  capabilities are Communications'.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive (0037 pattern): one catalog row, adoption target
  CHECKs widen to v6-v19, two definer functions re-created through unique anchors.
* Roll-forward: nothing is backfilled. Downgrade refused.
* Falsification: tests/db/test_initial_controller_policy.py,
  tests/db/test_tenant_controller_v9_adoption.py and
  tests/architecture/test_owner_authority_coverage.py.
"""

import json

from alembic import op
from sqlalchemy import text

revision: str = "0042_tenant_controller_v19"
down_revision: str | None = "0041_communication_preferences"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V19_GRANTS: tuple[tuple[str, str], ...] = (
    ("communications.preferences_read_own", "operational"),
    ("communications.preferences_set_own", "operational"),
    ("communications.preferences_read", "operational"),
    ("communications.preferences_manage", "operational"),
)

_V1_TO_V16 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12',"
    "'tenant-controller-v13','tenant-controller-v14','tenant-controller-v15',"
    "'tenant-controller-v16'"
)
_V1_TO_V17 = _V1_TO_V16 + ",'tenant-controller-v17'"
_V1_TO_V18 = _V1_TO_V17 + ",'tenant-controller-v18'"
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14',"
    "'tenant-controller-v15','tenant-controller-v16','tenant-controller-v17',"
    "'tenant-controller-v18','tenant-controller-v19'"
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
            for key, plane in _V19_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v19',19,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v18'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v19') THEN
                RAISE EXCEPTION 'v19 requires immutable v18 policy';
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
            # Known-policy guard: v19 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v17','tenant-controller-v18')",
                "'tenant-controller-v17','tenant-controller-v18','tenant-controller-v19')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v18')",
                "WHERE policy_key='tenant-controller-v19')",
            ),
            # Adoptable sources for new consent: v1-v18 (v19 self-adoption rejected).
            (
                "'tenant-controller-v16','tenant-controller-v17') THEN",
                "'tenant-controller-v16','tenant-controller-v17','tenant-controller-v18') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v18',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v19',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v18',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v19',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                f"({_V1_TO_V17}))",
                f"({_V1_TO_V17}))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v19'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V18}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
