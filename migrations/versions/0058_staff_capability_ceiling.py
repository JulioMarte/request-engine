"""Staff capability lists hold up to 512 keys (was 128).

Finding (2026-11-24): the app's «Administrador» role (the delegable ceiling minus a short
exception list) is 135 capabilities, so ``staff_authority_plan``/``replace`` answered 422
(``List should have at most 128 items``) and no one could be made administrator, by panel,
seed or invitation. The tenant_control + operational vocabulary has 172 keys today; 512 keeps
about three times that headroom and still bounds one request. Python owns the same number as
``MAX_STAFF_CAPABILITIES`` (tenancy/application/staff_authority.py).

Changes:

* ``staff_invitations_intended_capabilities_check`` and
  ``staff_invitation_proposals_intended_capabilities_check`` (created by 0046 with
  ``<= 128``) are replaced by the same expression with ``<= 512``. Nothing else changes:
  the NULL-element rule, the row guards (ceiling, immutability) and acceptance are intact.

Not changed (deliberately): Agent standing authority, Agent policy and Integration authority
keep their 128 ceiling (``replace_integration_authority`` included). They are workload
principals; Agent and Integration standing authority is restricted to the operational plane
and least privilege, and no current role needs more than 128 for them. Raising them is a
separate decision.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (staff invitations and proposals).
* Guarantees: INV-STAFF-INVITATION-ROLE-001 and INV-STAFF-INVITATION-PROPOSAL-001 preserved
  (ceiling and atomic acceptance untouched); only the size bound widens.
* Change class: CONTROLLED widening. Every existing row (<= 128) satisfies the new CHECK.
* Locks: ``DROP CONSTRAINT`` + ``ADD CONSTRAINT`` take ACCESS EXCLUSIVE on two small tables
  and re-validate their rows once; acceptable pre-production and for their size.
* Roll-forward only.
* Falsification: tests/db/test_staff_capability_ceiling.py.
"""

from alembic import op

revision: str = "0058_staff_capability_ceiling"
down_revision: str | None = "0057_reservation_visit_kind"
branch_labels: str | None = None
depends_on: str | None = None

_SQL = """
ALTER TABLE request_engine.staff_invitations
    DROP CONSTRAINT staff_invitations_intended_capabilities_check,
    ADD CONSTRAINT staff_invitations_intended_capabilities_check
        CHECK (cardinality(intended_capabilities) <= 512
               AND array_position(intended_capabilities, NULL) IS NULL);

ALTER TABLE request_engine.staff_invitation_proposals
    DROP CONSTRAINT staff_invitation_proposals_intended_capabilities_check,
    ADD CONSTRAINT staff_invitation_proposals_intended_capabilities_check
        CHECK (cardinality(intended_capabilities) <= 512
               AND array_position(intended_capabilities, NULL) IS NULL);
"""


def upgrade() -> None:
    op.get_bind().exec_driver_sql(_SQL)
