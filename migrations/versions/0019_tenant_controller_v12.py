"""Append the third-party authority grants as immutable tenant-controller-v12.

Owner decisions (2026-11-10, ``request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`` §3, §6 T0/T1):

* the clinic registers the parent or legal guardian of a minor once, with the birth
  certificate and the parent's ID (or the court order); so the owner must hold, and be
  able to delegate to staff, ``parties.manage_representations`` (still HUMAN-only and
  AUTHORITY_CHANGE: never agent-executable);
* the patient agent loses the operator override and the engine, not the agent's code,
  decides who may act: the agent must be able to hold ``channels.attest_inbound_contact``,
  which no owner policy contained (so nobody could delegate it);
* the holder authorizes another adult from their own number:
  ``parties.authorize_representative`` and ``parties.read_own_representations`` (new);
* a request nobody answered goes to staff: ``requests.list_unanswered_third_party_consent``
  and ``requests.review_third_party_consent`` (new, HUMAN-only).

``tenant-controller-v12`` = immutable v11 plus exactly the delegable grants in
``_V12_GRANTS``. Existing roots move only through platform-approved adoption (v1-v11 ->
v12); v12 self-adoption is rejected.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption). Delegated
  capabilities are owned by Tenancy (Party authority, channel attestation) and Requests.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive. One private catalog row; the two adoption target
  CHECK constraints widen to v6-v12; two definer functions are re-created from their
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

revision: str = "0019_tenant_controller_v12"
down_revision: str | None = "0018_holder_authorization"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry.
_V12_GRANTS: tuple[tuple[str, str], ...] = (
    ("channels.attest_inbound_contact", "operational"),
    ("parties.manage_representations", "operational"),
    ("parties.authorize_representative", "operational"),
    ("parties.read_own_representations", "operational"),
    ("requests.list_unanswered_third_party_consent", "operational"),
    ("requests.review_third_party_consent", "operational"),
)

_V1_TO_V11 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10','tenant-controller-v11'"
)
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11',"
    "'tenant-controller-v12'"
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
            for key, plane in _V12_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v12',12,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v11'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v12') THEN
                RAISE EXCEPTION 'v12 requires immutable v11 policy';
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
            # Known-policy guard: v12 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v10','tenant-controller-v11')",
                "'tenant-controller-v10','tenant-controller-v11','tenant-controller-v12')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v11')",
                "WHERE policy_key='tenant-controller-v12')",
            ),
            # Adoptable sources for new consent: v1-v11 (v12 self-adoption rejected).
            (
                "'tenant-controller-v9','tenant-controller-v10') THEN",
                "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v11',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v12',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v11',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v12',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                "'tenant-controller-v9','tenant-controller-v10'))",
                "'tenant-controller-v9','tenant-controller-v10'))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v12'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V11}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
