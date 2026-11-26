"""Append the waiting-room screen read (``queue.display_read``) as immutable tenant-controller-v21.

Owner decision (2026-11-26, ``request-engine-app/docs/planes/pantalla-de-sala-de-espera.md``
§13.2): each business authorizes a waiting-room screen with a read-only engine credential
that holds **only** ``queue.display_read``. The app provisions that INTEGRATION Principal
with the owner's session, and the engine lets a controller hand an integration only
operational capabilities it holds as delegable (``replace_integration_authority_state``).
The owner must therefore hold ``queue.display_read`` delegable. v20 is immutable, so the
grant needs a new manifest.

``tenant-controller-v21`` = immutable v20 plus exactly the delegable grant in
``_V21_GRANTS``. Existing roots move only through platform-approved adoption (v1-v20 ->
v21); v21 self-adoption is rejected. This migration adopts nothing.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption); the delegated
  capability is Queue's.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive (0042/0054 pattern): one catalog row, adoption target
  CHECKs widen to v6-v21, two definer functions re-created through unique anchors.
* Roll-forward: nothing is backfilled. Downgrade refused.
* Falsification: tests/db/test_initial_controller_policy.py,
  tests/db/test_tenant_controller_v9_adoption.py,
  tests/architecture/test_owner_authority_coverage.py and
  tests/e2e/test_queue_display_integration.py (an owner provisions a display-only
  integration).
"""

import json

from alembic import op
from sqlalchemy import text

revision: str = "0061_tenant_controller_v21"
down_revision: str | None = "0060_queue_display_settings"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V21_GRANTS: tuple[tuple[str, str], ...] = (("queue.display_read", "operational"),)

_V1_TO_V18 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12',"
    "'tenant-controller-v13','tenant-controller-v14','tenant-controller-v15',"
    "'tenant-controller-v16','tenant-controller-v17','tenant-controller-v18'"
)
_V1_TO_V19 = _V1_TO_V18 + ",'tenant-controller-v19'"
_V1_TO_V20 = _V1_TO_V19 + ",'tenant-controller-v20'"
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12','tenant-controller-v13','tenant-controller-v14',"
    "'tenant-controller-v15','tenant-controller-v16','tenant-controller-v17',"
    "'tenant-controller-v18','tenant-controller-v19','tenant-controller-v20',"
    "'tenant-controller-v21'"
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
            for key, plane in _V21_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v21',21,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v20'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v21') THEN
                RAISE EXCEPTION 'v21 requires immutable v20 policy';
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
            # Known-policy guard: v21 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v18','tenant-controller-v19','tenant-controller-v20')",
                "'tenant-controller-v18','tenant-controller-v19','tenant-controller-v20',"
                "'tenant-controller-v21')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v20')",
                "WHERE policy_key='tenant-controller-v21')",
            ),
            # Adoptable sources for new consent: v1-v20 (v21 self-adoption rejected).
            (
                "'tenant-controller-v17','tenant-controller-v18','tenant-controller-v19') THEN",
                "'tenant-controller-v17','tenant-controller-v18','tenant-controller-v19',"
                "'tenant-controller-v20') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v20',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v21',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v20',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v21',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                f"({_V1_TO_V19}))",
                f"({_V1_TO_V19}))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v21'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V20}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
