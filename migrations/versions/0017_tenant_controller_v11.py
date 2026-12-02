"""Append routine staff authority as immutable tenant-controller-v11.

Owner decision (2026-11-10, firm): the assistant works like staff, correcting a
person's name is something every staff user must be able to do, and restrictions
are opt-in by the owner, never the default. A capability audit found that a v10
clinic owner held none of the Party correction commands (``parties.rename`` and its
undo ``parties.rollback_identity``, contact/document corrections), none of the
waitlist and third-party-consent commands the WhatsApp assistant uses through the
holder-contact authority of migrations 0010/0013, and several everyday floor and
configuration commands. Because staff and agent authority replacement is capped at
the actor's *delegable* ceiling, nobody in such a clinic could ever obtain them:
not the owner, not front-desk staff, not the assistant.

``tenant-controller-v11`` = immutable v10 plus exactly the delegable grants listed
in ``_V11_GRANTS`` (each the capability of a current owner HTTP operation; see
``docs/architecture/initial-controller-policy.md`` "v11 routine staff authority").
Authority over authority stays out: ``parties.verify_contact_possession`` and
``parties.manage_representations`` (AUTHORITY_CHANGE), operational recovery
execution/autonomy, the historical operational copilot, cross-tenant identity
exchange and subject-only commands without a staff path are not added.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (initial controller policy and its adoption). The
  delegated capabilities are owned by Tenancy (Party registry, staff contacts,
  identity bindings), Booking, Waitlist, Requests, Queue/Delivery, Live Capacity and
  Communications.
* Guarantees: initial-controller-policy immutability, explicit authority, legacy
  controller-policy adoption (dual consent, no backfill, no revoked-grant restore).
* Change class: CONTROLLED additive. One private catalog row is inserted; the two
  adoption target CHECK constraints widen to v6-v11; two existing definer
  functions are re-created from their installed text through unique anchors
  (identity, recovery, lock order, ownership and ACLs preserved; the transactional
  migration aborts if any anchor differs).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT and lock order of consent/apply are unchanged;
  only the accepted source/target policy keys change (new consent targets v11;
  apply admits v1-v10 -> v11 while keeping every earlier recorded transition).
  v11 self-adoption is rejected.
* Tenant/RLS/roles: no new table, privilege, role or runtime callable.
* Failure/concurrency: unchanged; the catalog is global private configuration.
* Roll-forward: no principal, grant, root fact, request or adoption fact is
  backfilled or retargeted. Only organizations provisioned after the application
  selects v11 receive it; existing roots move only through platform-approved
  adoption. Downgrade is refused (immutable policy history).
* Falsification: tests/db/test_initial_controller_policy.py (exact v11 delta
  against the independent reviewed oracle ``owner_authority_oracle``, fresh v11
  root grant counts), tests/db/test_tenant_controller_v9_adoption.py (v10 -> v11
  adoption adds exactly the delta, v11 self-adoption rejected) and
  tests/architecture/test_owner_authority_coverage.py (every current staff
  capability is in the owner policy or a documented exclusion).
"""

import json

from alembic import op
from sqlalchemy import text

revision: str = "0017_tenant_controller_v11"
down_revision: str | None = "0016_patient_quiet_hours"
branch_labels: str | None = None
depends_on: str | None = None

# (capability_key, authority_plane). Written out, never computed from the registry:
# new registry entries never become controller permissions implicitly.
_V11_GRANTS: tuple[tuple[str, str], ...] = (
    # Party corrections a receptionist makes daily; all undone by rollback_identity.
    ("parties.rename", "operational"),
    ("parties.rollback_identity", "operational"),
    ("parties.read_revisions", "operational"),
    ("parties.add_contact_point", "operational"),
    ("parties.deactivate_contact_point", "operational"),
    ("parties.confirm_contact_point", "operational"),
    ("parties.classify_contact_point", "operational"),
    ("parties.add_document", "operational"),
    ("parties.add_administrative_identifier", "operational"),
    ("parties.lookup_administrative_identifier", "operational"),
    ("parties.read_relationships", "operational"),
    ("parties.manage_relationships", "operational"),
    ("parties.deactivate", "operational"),
    # Customer journeys the assistant runs for an attested holder (0010, 0013).
    ("appointments.read_own", "operational"),
    ("waitlist.join", "operational"),
    ("waitlist.leave", "operational"),
    ("waitlist.read", "operational"),
    ("waitlist.read_own", "operational"),
    ("waitlist.accept_offer", "operational"),
    ("waitlist.decline_offer", "operational"),
    ("requests.request_third_party_consent", "operational"),
    ("requests.respond_third_party_consent", "operational"),
    ("requests.read_third_party_consent", "operational"),
    # Floor work of professionals and the front desk.
    ("service_session.pause", "operational"),
    ("service_session.resume", "operational"),
    ("service_session.read", "operational"),
    ("queue.staff_history_read", "operational"),
    ("resource_activity.start", "operational"),
    ("resource_activity.end", "operational"),
    ("resource_activity.read", "operational"),
    # Live-capacity configuration of the owner's own business (revisable).
    ("live_capacity.read", "operational"),
    ("live_capacity.customer_read", "operational"),
    ("live_capacity.evaluate_intake", "operational"),
    ("live_capacity.configure_estimate", "operational"),
    ("live_capacity.configure_scope", "operational"),
    ("workload.list", "operational"),
    ("workload.create", "operational"),
    ("workload.update", "operational"),
    ("workload.deactivate", "operational"),
    ("queue.classify_expected_workload", "operational"),
    # Reads and self-service.
    ("communications.read_summary", "operational"),
    ("staff.manage_own_admin_contact", "operational"),
    ("staff.confirm_own_admin_contact", "operational"),
    ("identity.binding.read", "tenant_control"),
)

_V1_TO_V10 = (
    "'tenant-controller-v1','tenant-controller-v2','tenant-controller-v3',"
    "'tenant-controller-v4','tenant-controller-v5','tenant-controller-v6',"
    "'tenant-controller-v7','tenant-controller-v8','tenant-controller-v9',"
    "'tenant-controller-v10'"
)
_TARGETS = (
    "'tenant-controller-v6','tenant-controller-v7','tenant-controller-v8',"
    "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11'"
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
    # Preserve installed recovery/identity locks, ownership and ACLs. No old consent
    # is retargeted; completed and pending v6-v10 receipts keep their target.
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    delta = json.dumps(
        [
            {"capability_key": key, "authority_plane": plane, "delegable": True}
            for key, plane in _V11_GRANTS
        ]
    )
    op.get_bind().execute(
        text(
            "INSERT INTO request_engine.initial_controller_policies(policy_key,revision,grants) "
            "SELECT 'tenant-controller-v11',11,grants || CAST(:delta AS jsonb) "
            "FROM request_engine.initial_controller_policies "
            "WHERE policy_key='tenant-controller-v10'"
        ),
        {"delta": delta},
    )
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS(SELECT 1 FROM request_engine.initial_controller_policies
                          WHERE policy_key='tenant-controller-v11') THEN
                RAISE EXCEPTION 'v11 requires immutable v10 policy';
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
            # Known-policy guard: v11 is a recognised (but non-adoptable) source.
            (
                "'tenant-controller-v9','tenant-controller-v10')",
                "'tenant-controller-v9','tenant-controller-v10','tenant-controller-v11')",
            ),
            # The target policy row must exist.
            (
                "WHERE policy_key='tenant-controller-v10')",
                "WHERE policy_key='tenant-controller-v11')",
            ),
            # Adoptable sources for new consent: v1-v10 (v11 self-adoption rejected).
            (
                "'tenant-controller-v8','tenant-controller-v9') THEN",
                "'tenant-controller-v8','tenant-controller-v9','tenant-controller-v10') THEN",
            ),
            (
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v10',v_revision,",
                "VALUES(v_id,v_org,v_actor,p_binding_id,v_policy,'tenant-controller-v11',v_revision,",
            ),
            (
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v10',v_revision,1::bigint,",
                "RETURN QUERY SELECT v_id,v_policy,'tenant-controller-v11',v_revision,1::bigint,",
            ),
        ),
    )
    _replace_function_text(
        "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)",
        (
            (
                "'tenant-controller-v8','tenant-controller-v9'))",
                "'tenant-controller-v8','tenant-controller-v9'))\n"
                "                OR (v_request.target_policy_key='tenant-controller-v11'\n"
                "                    AND v_request.source_policy_key IN\n"
                f"                    ({_V1_TO_V10}))",
            ),
        ),
    )


def downgrade() -> None:
    raise RuntimeError("initial controller policy history is immutable; roll forward")
