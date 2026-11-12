"""The database projection of the notification purpose catalog (N0, migration 0038).

Protected guarantee: one source of truth for notification purposes. The Python catalog
(``communications/domain/purpose_catalog.py``) and the ``notification_purposes`` rows
seeded by the migration must describe the same purposes with the same category,
priority, channels, reply link and quiet-hours behavior; the organization channel
policy accepts exactly the catalog's purposes (FK, not a stale CHECK list); the app
login can read the catalog but never change it.

Plausible defects: a purpose added to Python but not to the database (or the reverse);
a quiet-hours behavior changed in one place only; the app login rewriting the catalog;
an organization policy row accepted for an unknown purpose.
"""

from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import Connection

from request_engine.modules.communications.domain.purpose_catalog import PURPOSE_CATALOG

PgConnection = Connection[Any]
pytestmark = [pytest.mark.postgres, pytest.mark.invariant]


def test_database_catalog_equals_the_python_catalog(admin_conn: PgConnection) -> None:
    rows = admin_conn.execute(
        "SELECT key, category, priority, default_channels, allowed_channels, replyable, "
        "reply_kind, quiet_hours FROM request_engine.notification_purposes ORDER BY key"
    ).fetchall()
    expected = sorted(
        (
            spec.key,
            spec.category.value,
            spec.priority,
            list(spec.default_channels),
            list(spec.allowed_channels),
            spec.replyable,
            spec.reply_kind.value if spec.reply_kind is not None else None,
            spec.quiet_hours.value,
        )
        for spec in PURPOSE_CATALOG
    )
    assert [tuple(row) for row in rows] == expected


def test_channel_policy_purpose_is_a_catalog_reference(admin_conn: PgConnection) -> None:
    definition = admin_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'organization_channel_policies_purpose_fkey'"
    ).fetchone()
    assert definition is not None
    assert "REFERENCES notification_purposes(key)" in definition[0]
    stale = admin_conn.execute(
        "SELECT 1 FROM pg_constraint WHERE conname = 'organization_channel_policies_purpose_check'"
    ).fetchone()
    assert stale is None


def test_app_login_reads_but_cannot_change_the_catalog(
    app_role_conn: PgConnection,
) -> None:
    count = app_role_conn.execute(
        "SELECT count(*) FROM request_engine.notification_purposes"
    ).fetchone()
    assert count is not None and count[0] == len(PURPOSE_CATALOG)
    app_role_conn.rollback()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_role_conn.execute(
            "UPDATE request_engine.notification_purposes SET priority = 0 "
            "WHERE key = 'payment_overdue'"
        )
    app_role_conn.rollback()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_role_conn.execute(
            "INSERT INTO request_engine.notification_purposes (key, category, priority, "
            "default_channels, allowed_channels, replyable, quiet_hours) VALUES "
            "(%s, 'promotional', 90, ARRAY['email'], ARRAY['email'], false, 'shift')",
            (f"probe_{uuid4().hex[:8]}",),
        )
    app_role_conn.rollback()
