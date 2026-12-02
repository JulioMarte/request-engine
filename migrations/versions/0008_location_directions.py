"""Owner-editable "how to get there" text on ``locations``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Catalog. Written only through the existing semantic Location
  commands ``catalog_location_create`` / ``catalog_location_update`` (capability
  ``catalog.manage`` + operational authority ``operations.manage_profile``); read by
  ``business_get_info`` and the Location configuration reads.
* Guarantees: INV-TENANT-001 unchanged (the column lives on an RLS-protected,
  tenant-bound table). ``directions`` is NOT booking-material: the existing
  ``guard_location_operational_revision`` trigger only treats ``active`` and
  ``timezone`` as material, so editing directions never advances
  ``operational_revision``.
* Change class: CONTROLLED additive. Nullable column without default (catalog-only
  change, no rewrite) plus a CHECK backstop that the application admission mirrors:
  trimmed non-blank text of at most 500 characters. Every existing row is NULL, so
  validating the constraint inline only scans the (small, tenant-configuration-sized)
  table under the ADD COLUMN lock; no NOT VALID staging is needed.
* Grants: ``request_engine_app`` already holds table-level SELECT/INSERT/UPDATE and
  ``request_engine_admin`` ALL on ``request_engine.locations``; table-level grants
  cover the new column, so no grant changes. No read view projects ``locations.*``.
* Authoritative objects: one column and one CHECK on ``request_engine.locations``.
* Downgrade: refused (roll forward), like the other appended revisions.
"""

from alembic import op

revision: str = "0008_location_directions"
down_revision: str | None = "0007_account_creation_rls"
branch_labels: str | None = None
depends_on: str | None = None

_DDL = """
ALTER TABLE request_engine.locations
    ADD COLUMN directions text,
    ADD CONSTRAINT locations_directions_ck CHECK (
        directions IS NULL
        OR (btrim(directions) <> '' AND char_length(directions) <= 500)
    );

COMMENT ON COLUMN request_engine.locations.directions IS
    'Owner-written "how to get there" guidance shown to clients/agents; '
    'not booking-material (does not advance operational_revision).';
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    raise RuntimeError("roll forward: 0008_location_directions has no destructive downgrade")
