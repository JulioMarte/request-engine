"""v8/v9 roots reach the current controller policy only through exact-delta adoption.

Adapted at the 2026-10-23 rebaseline (docs/audits/postgresql-rebaseline-0047.md):
the former physical 0043 -> head populated-upgrade half lost its subject when the
history collapsed (no pre-0044 database can upgrade into the new 0001). The
authority half remains current truth. Since migration 0022 the adoption target is
tenant-controller-v21 (= v20 + the waiting-room screen read, migration 0061;
v20 = v19 + the complete arrival-order queue, migration 0054;
v19 = v18 + notification preferences, migration 0042;
v18 =v17 + receivables, migration 0037;
v17 = v16 + return a called turn to waiting, migration 0034;
v16 = v15 + desk placement and priority kinds, migration 0032;
v15 = v14 + queue turns by WhatsApp and the turn policy, migration 0027;
v14 = v13 + «cita de otra persona» and closure offers, migration 0025;
v13 = v12 + the reviewed T2/T3 delta, owner decisions 2026-11-10):
on the current head a v8 root gains exactly the v9 front-desk, v10 appointment-note,
v11, v12 and v13 deltas, a v9 root the v10 + v11 + v12 + v13 deltas, a v10 root the
v11 + v12 + v13 deltas (the path existing businesses take to obtain ``parties.rename``
and the guardian registration), a v11 root the v12 + v13 deltas, a v12 root (the live
dev business) exactly the v13 delta, a v13 root cannot adopt itself, provisioning a
v7/v8 root grants none of it, and
adoption touches no other
organization and rewrites no immutable policy row. Adoption runs through the
restricted runtime primitives; this proves database authority, not HTTP
authentication or WebAuthn admission.
"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from agent_governance_support import native_identity, principal_revision, provision_root
from owner_authority_oracle import (
    V11_ADDED,
    V12_ADDED,
    V13_ADDED,
    V14_ADDED,
    V15_ADDED,
    V16_ADDED,
    V17_ADDED,
    V18_ADDED,
    V19_ADDED,
    V20_ADDED,
    V21_ADDED,
)
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import URL

pytestmark = [pytest.mark.postgres, pytest.mark.security, pytest.mark.provenance]
ROOT = Path(__file__).resolve().parents[2]
_SNAPSHOT_TABLES = (
    "principals",
    "principal_authority_grants",
    "organization_root_provisioning_facts",
    "controller_policy_adoption_requests",
    "controller_policy_adoption_facts",
    "staff_memberships",
    "representations",
)
# Independent reviewed oracle; deliberately not read from the policy catalog.
_V9_DELTA = sorted(
    (
        "queue.configure",
        "queue.list",
        "queue.staff_read",
        "queue.check_in",
        "queue.call_next",
        "queue.skip",
        "queue.mark_no_show",
        "queue.operator_select",
        "queue.recall_hold",
        "queue.release_recall_hold",
        "service_session.start",
        "service_session.complete",
        "appointments.confirm_attendance",
        "appointments.record_arrival_estimate",
        "organization.manage_profile",
    )
)
# v10 appointment-note delta (migration 0003), reviewed independently.
_V10_DELTA = ["appointments.annotate"]
# v11 routine-staff delta (migration 0017), from the reviewed coverage oracle.
_V11_DELTA = sorted(V11_ADDED)
# v12 third-party authority delta (migration 0019), from the reviewed coverage oracle.
_V12_DELTA = sorted(V12_ADDED)
# v13 T2/T3 delta (migration 0022), from the reviewed coverage oracle.
_V13_DELTA = sorted(V13_ADDED)
# v14 delta (migration 0025): «cita de otra persona» and closure offers (T4).
_V14_DELTA = sorted(V14_ADDED)
# v15 delta (migration 0027): queue turns by WhatsApp and the queue turn policy.
_V15_DELTA = sorted(V15_ADDED)
# v16 delta (migration 0032): desk placement and priority kinds (F7g).
_V16_DELTA = sorted(V16_ADDED)
# v17 delta (migration 0034): return a called turn to waiting (F7g).
_V17_DELTA = sorted(V17_ADDED)
# v18 delta (migration 0037): receivables and payment reminders (cobros).
_V18_DELTA = sorted(V18_ADDED)
# v19 delta (migration 0042): notification preferences and consent (N2).
_V19_DELTA = sorted(V19_ADDED)
# v20 delta (migration 0054): the complete arrival-order queue (ADR 0030).
_V20_DELTA = sorted(V20_ADDED)
# v21 delta (migration 0061): the waiting-room screen read.
_V21_DELTA = sorted(V21_ADDED)
_V8_TO_V21_DELTA = sorted(
    (
        *_V9_DELTA,
        *_V10_DELTA,
        *_V11_DELTA,
        *_V12_DELTA,
        *_V13_DELTA,
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V9_TO_V21_DELTA = sorted(
    (
        *_V10_DELTA,
        *_V11_DELTA,
        *_V12_DELTA,
        *_V13_DELTA,
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V10_TO_V21_DELTA = sorted(
    (
        *_V11_DELTA,
        *_V12_DELTA,
        *_V13_DELTA,
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V11_TO_V21_DELTA = sorted(
    (
        *_V12_DELTA,
        *_V13_DELTA,
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V12_TO_V21_DELTA = sorted(
    (
        *_V13_DELTA,
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V13_TO_V21_DELTA = sorted(
    (
        *_V14_DELTA,
        *_V15_DELTA,
        *_V16_DELTA,
        *_V17_DELTA,
        *_V18_DELTA,
        *_V19_DELTA,
        *_V20_DELTA,
        *_V21_DELTA,
    )
)
_V14_TO_V21_DELTA = sorted(
    (*_V15_DELTA, *_V16_DELTA, *_V17_DELTA, *_V18_DELTA, *_V19_DELTA, *_V20_DELTA, *_V21_DELTA)
)
_V15_TO_V21_DELTA = sorted(
    (*_V16_DELTA, *_V17_DELTA, *_V18_DELTA, *_V19_DELTA, *_V20_DELTA, *_V21_DELTA)
)
_TENANT_CONTROL = {"identity.binding.read"}


def _conninfo(database: str) -> str:
    return make_conninfo(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        user=os.environ.get("PGUSER", "request_engine"),
        password=os.environ.get("PGPASSWORD", "request_engine"),
        dbname=database,
    )


def _upgrade(database: str, revision: str) -> None:
    url = URL.create(
        "postgresql+psycopg",
        username=os.environ.get("PGUSER", "request_engine"),
        password=os.environ.get("PGPASSWORD", "request_engine"),
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=int(os.environ.get("PGPORT", "5432")),
        database=database,
    ).render_as_string(hide_password=False)
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=ROOT,
        env={**os.environ, "MIGRATION_DATABASE_URL": url},
        check=True,
        capture_output=True,
        text=True,
    )


def test_older_roots_reach_v21_only_through_adoption_with_exact_delta() -> None:
    database = f"re_controller_v9_adoption_{uuid4().hex}"
    with psycopg.connect(_conninfo("postgres"), autocommit=True) as cluster:
        assert cluster.info.server_version >= 180000
        cluster.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            _upgrade(database, "head")
            with psycopg.connect(_conninfo(database), autocommit=True) as conn:
                _prove_adoption_at_head(conn)
        finally:
            cluster.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
            )


def _root(conn: Connection[Any], policy: str) -> tuple[UUID, UUID, UUID]:
    with conn.transaction():
        conn.execute("SET LOCAL ROLE request_platform_control")
        conn.execute("SELECT request_platform.select_initial_controller_policy(%s)", (policy,))
        conn.execute("RESET ROLE")
        org, _, root, _ = provision_root(conn)
    row = conn.execute(
        "SELECT controller_binding_id FROM request_engine.organization_root_provisioning_facts "
        "WHERE organization_id=%s",
        (org,),
    ).fetchone()
    assert row is not None
    return org, root, row[0]


def _consent(conn: Connection[Any], org: UUID, root: UUID, binding: UUID) -> tuple[Any, ...]:
    revision = principal_revision(conn, root)
    with conn.transaction():
        conn.execute("SELECT set_config('request_engine.organization_id',%s,true)", (str(org),))
        conn.execute(
            "SELECT set_config('request_engine.authenticated_principal_id',%s,true)", (str(root),)
        )
        conn.execute(
            "SELECT set_config('request_engine.authority_revision',%s,true)", (str(revision),)
        )
        conn.execute("SET LOCAL ROLE request_engine_app")
        row = conn.execute(
            "SELECT * FROM request_cmd.request_controller_policy_adoption(%s,%s,%s,%s,%s,%s)",
            (binding, revision, "Run the front desk", uuid4().hex * 2, uuid4().hex * 2, uuid4()),
        ).fetchone()
    assert row is not None
    return tuple(row)


def _approver(conn: Connection[Any]) -> tuple[UUID, UUID]:
    authority, identity, _ = native_identity(conn)
    owner, binding = uuid4(), uuid4()
    conn.execute(
        "INSERT INTO request_engine.principals(id,principal_plane,principal_kind,external_subject) "
        "VALUES (%s,'platform','human',%s)",
        (owner, f"v9-upgrade-approver-{owner}"),
    )
    conn.execute(
        "INSERT INTO request_engine.identity_bindings(id,principal_id,principal_plane,"
        "identity_authority_id,subject_id,status) VALUES (%s,%s,'platform',%s,%s,'active')",
        (binding, owner, authority, str(identity)),
    )
    conn.execute(
        "INSERT INTO request_engine.principal_authority_grants(principal_id,principal_plane,"
        "authority_plane,capability_key,delegable,provenance_kind,provenance_reference) "
        "VALUES (%s,'platform','platform','platform.organization.adopt_initial_controller_policy',"
        "false,'trust_bootstrap','v9 upgrade approver')",
        (owner,),
    )
    return owner, binding


def _apply(
    conn: Connection[Any], approver: tuple[UUID, UUID], consent: tuple[Any, ...]
) -> tuple[Any, ...]:
    owner, binding = approver
    with conn.transaction():
        conn.execute(
            "SELECT set_config('request_engine.authenticated_principal_id',%s,true)", (str(owner),)
        )
        conn.execute(
            "SELECT set_config('request_engine.authority_revision',%s,true)",
            (str(principal_revision(conn, owner)),),
        )
        conn.execute(
            "SELECT set_config('request_engine.identity_binding_id',%s,true)", (str(binding),)
        )
        conn.execute("SELECT set_config('request_engine.correlation_id',%s,true)", (str(uuid4()),))
        conn.execute("SET LOCAL ROLE request_platform_control")
        row = conn.execute(
            "SELECT * FROM request_platform.apply_controller_policy_adoption(%s,%s,%s,%s)",
            (consent[0], consent[4], "c" * 64, "d" * 64),
        ).fetchone()
    assert row is not None
    return tuple(row)


def _snapshot(conn: Connection[Any]) -> dict[str, set[str]]:
    return {
        table: {
            str(row[0])
            for row in conn.execute(
                sql.SQL("SELECT to_jsonb(t)::text FROM request_engine.{} t").format(
                    sql.Identifier(table)
                )
            ).fetchall()
        }
        for table in _SNAPSHOT_TABLES
    }


def _active(conn: Connection[Any], root: UUID) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT capability_key FROM request_engine.principal_authority_grants "
            "WHERE principal_id=%s AND status='active'",
            (root,),
        ).fetchall()
    }


def _prove_adoption_at_head(conn: Connection[Any]) -> None:
    _, legacy_root, _ = _root(conn, "tenant-controller-v7")
    adopt_org, adopt_root, adopt_binding = _root(conn, "tenant-controller-v8")
    v9_org, v9_root, v9_binding = _root(conn, "tenant-controller-v9")
    v10_org, v10_root, v10_binding = _root(conn, "tenant-controller-v10")
    v11_org, v11_root, v11_binding = _root(conn, "tenant-controller-v11")
    v12_org, v12_root, v12_binding = _root(conn, "tenant-controller-v12")
    v13_org, v13_root, v13_binding = _root(conn, "tenant-controller-v13")
    v14_org, v14_root, v14_binding = _root(conn, "tenant-controller-v14")
    v15_org, v15_root, v15_binding = _root(conn, "tenant-controller-v15")
    v16_org, v16_root, v16_binding = _root(conn, "tenant-controller-v16")
    v17_org, v17_root, v17_binding = _root(conn, "tenant-controller-v17")
    v18_org, v18_root, v18_binding = _root(conn, "tenant-controller-v18")
    v19_org, v19_root, v19_binding = _root(conn, "tenant-controller-v19")
    v20_org, v20_root, v20_binding = _root(conn, "tenant-controller-v20")
    current_org, current_root, current_binding = _root(conn, "tenant-controller-v21")
    idle_org, idle_root, _ = _root(conn, "tenant-controller-v8")
    # Catches: provisioning an older selected policy silently granting a newer delta.
    for root in (legacy_root, adopt_root, idle_root):
        assert not _active(conn, root) & set(_V8_TO_V21_DELTA)
    assert not _active(conn, v9_root) & set(_V9_TO_V21_DELTA)
    assert not _active(conn, v10_root) & set(_V10_TO_V21_DELTA)
    assert not _active(conn, v11_root) & set(_V11_TO_V21_DELTA)
    assert not _active(conn, v12_root) & set(_V12_TO_V21_DELTA)
    assert not _active(conn, v13_root) & set(_V13_TO_V21_DELTA)
    assert not _active(conn, v14_root) & set(_V14_TO_V21_DELTA)
    assert not _active(conn, v15_root) & set(_V15_TO_V21_DELTA)
    assert not _active(conn, v16_root) & set(_V17_DELTA)
    assert not _active(conn, v17_root) & set(_V18_DELTA)
    assert not _active(conn, v18_root) & set(_V19_DELTA)
    assert not _active(conn, v19_root) & set(_V20_DELTA)
    assert not _active(conn, v20_root) & set(_V21_DELTA)
    assert set(_V8_TO_V21_DELTA) <= _active(conn, current_root)
    policies_before = conn.execute(
        "SELECT policy_key,revision,grants FROM request_engine.initial_controller_policies "
        "ORDER BY revision"
    ).fetchall()
    assert [row[0] for row in policies_before][-1] == "tenant-controller-v21"

    # Catches: v21 self-adoption being accepted (a no-op upgrade receipt).
    with pytest.raises(psycopg.Error) as self_adoption:
        _consent(conn, current_org, current_root, current_binding)
    assert self_adoption.value.sqlstate == "55000"

    approver = _approver(conn)
    after_approver = _snapshot(conn)
    adopt_active_before = _active(conn, adopt_root)
    adopt_revision_before = principal_revision(conn, adopt_root)
    consent = _consent(conn, adopt_org, adopt_root, adopt_binding)
    # Catches: consent still targeting v12 (roots would never gain the T2/T3 grants).
    assert consent[1:3] == ("tenant-controller-v8", "tenant-controller-v21")
    applied = _apply(conn, approver, consent)
    # Catches: apply rejecting v8 -> v13, or a delta wider/narrower than reviewed.
    assert (applied[4], applied[5]) == ("tenant-controller-v8", "tenant-controller-v21")
    assert list(applied[8]) == _V8_TO_V21_DELTA
    assert _active(conn, adopt_root) == adopt_active_before | set(_V8_TO_V21_DELTA)
    assert principal_revision(conn, adopt_root) > adopt_revision_before
    new_grants = conn.execute(
        "SELECT capability_key,authority_plane,delegable,granted_by_principal_id "
        "FROM request_engine.principal_authority_grants WHERE provenance_reference=%s "
        "ORDER BY capability_key",
        (f"adoption:{consent[0]}",),
    ).fetchall()
    assert new_grants == [
        (key, "tenant_control" if key in _TENANT_CONTROL else "operational", True, approver[0])
        for key in _V8_TO_V21_DELTA
    ]

    # Catches: adoption touching any other organization's rows or rewriting old grants.
    after = _snapshot(conn)
    added_grants = (
        after["principal_authority_grants"] - after_approver["principal_authority_grants"]
    )
    assert after_approver["principal_authority_grants"] <= after["principal_authority_grants"]
    assert len(added_grants) == len(_V8_TO_V21_DELTA)
    for table in ("organization_root_provisioning_facts", "staff_memberships", "representations"):
        assert after[table] == after_approver[table]
    changed_principals = after["principals"] - after_approver["principals"]
    assert len(changed_principals) == 1 and str(adopt_root) in next(iter(changed_principals))
    assert conn.execute(
        "SELECT initial_controller_policy_key "
        "FROM request_engine.organization_root_provisioning_facts WHERE organization_id=%s",
        (adopt_org,),
    ).fetchone() == ("tenant-controller-v8",)

    # Catches: a v9 root unable to adopt v13, or receiving more than v10..v13.
    v9_active_before = _active(conn, v9_root)
    v9_consent = _consent(conn, v9_org, v9_root, v9_binding)
    assert v9_consent[1:3] == ("tenant-controller-v9", "tenant-controller-v21")
    v9_applied = _apply(conn, approver, v9_consent)
    assert (v9_applied[4], v9_applied[5]) == ("tenant-controller-v9", "tenant-controller-v21")
    assert list(v9_applied[8]) == _V9_TO_V21_DELTA
    assert _active(conn, v9_root) == v9_active_before | set(_V9_TO_V21_DELTA)

    # Catches: an existing v10 business (the live case) unable to obtain name
    # correction and guardian registration, or receiving more than v11 + v12 + v13.
    v10_active_before = _active(conn, v10_root)
    v10_consent = _consent(conn, v10_org, v10_root, v10_binding)
    assert v10_consent[1:3] == ("tenant-controller-v10", "tenant-controller-v21")
    v10_applied = _apply(conn, approver, v10_consent)
    assert (v10_applied[4], v10_applied[5]) == ("tenant-controller-v10", "tenant-controller-v21")
    assert list(v10_applied[8]) == _V10_TO_V21_DELTA
    assert _active(conn, v10_root) == v10_active_before | set(_V10_TO_V21_DELTA)
    assert {"parties.rename", "parties.rollback_identity"} <= _active(conn, v10_root)
    assert {"parties.manage_representations", "channels.attest_inbound_contact"} <= (
        _active(conn, v10_root)
    )

    # Catches: a v11 root (adopted before 0019) unable to reach v13 or receiving more.
    v11_active_before = _active(conn, v11_root)
    v11_consent = _consent(conn, v11_org, v11_root, v11_binding)
    assert v11_consent[1:3] == ("tenant-controller-v11", "tenant-controller-v21")
    v11_applied = _apply(conn, approver, v11_consent)
    assert (v11_applied[4], v11_applied[5]) == ("tenant-controller-v11", "tenant-controller-v21")
    assert list(v11_applied[8]) == _V11_TO_V21_DELTA
    assert _active(conn, v11_root) == v11_active_before | set(_V11_TO_V21_DELTA)

    # Catches: a v12 root (the live dev business) unable to reach v14 or receiving more
    # than exactly the subject-profile, intake-link, subject-change and closure grants.
    v12_active_before = _active(conn, v12_root)
    v12_consent = _consent(conn, v12_org, v12_root, v12_binding)
    assert v12_consent[1:3] == ("tenant-controller-v12", "tenant-controller-v21")
    v12_applied = _apply(conn, approver, v12_consent)
    assert (v12_applied[4], v12_applied[5]) == ("tenant-controller-v12", "tenant-controller-v21")
    assert list(v12_applied[8]) == _V12_TO_V21_DELTA
    assert _active(conn, v12_root) == v12_active_before | set(_V12_TO_V21_DELTA)

    # Catches: a v13 root unable to reach v14 or receiving more than exactly the v14 delta.
    v13_active_before = _active(conn, v13_root)
    v13_consent = _consent(conn, v13_org, v13_root, v13_binding)
    assert v13_consent[1:3] == ("tenant-controller-v13", "tenant-controller-v21")
    v13_applied = _apply(conn, approver, v13_consent)
    assert (v13_applied[4], v13_applied[5]) == ("tenant-controller-v13", "tenant-controller-v21")
    assert list(v13_applied[8]) == _V13_TO_V21_DELTA
    assert _active(conn, v13_root) == v13_active_before | set(_V13_TO_V21_DELTA)

    # Catches: a v14 root unable to reach v18 or receiving more than the v15..v18 deltas.
    v14_active_before = _active(conn, v14_root)
    v14_consent = _consent(conn, v14_org, v14_root, v14_binding)
    assert v14_consent[1:3] == ("tenant-controller-v14", "tenant-controller-v21")
    v14_applied = _apply(conn, approver, v14_consent)
    assert (v14_applied[4], v14_applied[5]) == ("tenant-controller-v14", "tenant-controller-v21")
    assert list(v14_applied[8]) == _V14_TO_V21_DELTA
    assert _active(conn, v14_root) == v14_active_before | set(_V14_TO_V21_DELTA)

    # Catches: a v15 root unable to reach v18 or receiving more than the v16..v18 deltas.
    v15_active_before = _active(conn, v15_root)
    v15_consent = _consent(conn, v15_org, v15_root, v15_binding)
    assert v15_consent[1:3] == ("tenant-controller-v15", "tenant-controller-v21")
    v15_applied = _apply(conn, approver, v15_consent)
    assert (v15_applied[4], v15_applied[5]) == ("tenant-controller-v15", "tenant-controller-v21")
    assert list(v15_applied[8]) == _V15_TO_V21_DELTA
    assert _active(conn, v15_root) == v15_active_before | set(_V15_TO_V21_DELTA)

    # Catches: a v16 root unable to reach v18 or receiving more than the v17 + v18 deltas.
    v16_active_before = _active(conn, v16_root)
    v16_consent = _consent(conn, v16_org, v16_root, v16_binding)
    assert v16_consent[1:3] == ("tenant-controller-v16", "tenant-controller-v21")
    v16_applied = _apply(conn, approver, v16_consent)
    assert (v16_applied[4], v16_applied[5]) == ("tenant-controller-v16", "tenant-controller-v21")
    assert list(v16_applied[8]) == sorted(
        (*_V17_DELTA, *_V18_DELTA, *_V19_DELTA, *_V20_DELTA, *_V21_DELTA)
    )
    assert _active(conn, v16_root) == (
        v16_active_before
        | set(_V17_DELTA)
        | set(_V18_DELTA)
        | set(_V19_DELTA)
        | set(_V20_DELTA)
        | set(_V21_DELTA)
    )

    # Catches: a v17 root (the live dev business) unable to reach v18 or receiving more
    # than exactly the five receivables grants.
    v17_active_before = _active(conn, v17_root)
    v17_consent = _consent(conn, v17_org, v17_root, v17_binding)
    assert v17_consent[1:3] == ("tenant-controller-v17", "tenant-controller-v21")
    v17_applied = _apply(conn, approver, v17_consent)
    assert (v17_applied[4], v17_applied[5]) == ("tenant-controller-v17", "tenant-controller-v21")
    assert list(v17_applied[8]) == sorted((*_V18_DELTA, *_V19_DELTA, *_V20_DELTA, *_V21_DELTA))
    assert _active(conn, v17_root) == (
        v17_active_before | set(_V18_DELTA) | set(_V19_DELTA) | set(_V20_DELTA) | set(_V21_DELTA)
    )

    # Catches: a v18 root (receivables) unable to reach v20 or receiving more than
    # exactly the notification-preference and complete-queue grants.
    v18_active_before = _active(conn, v18_root)
    v18_consent = _consent(conn, v18_org, v18_root, v18_binding)
    assert v18_consent[1:3] == ("tenant-controller-v18", "tenant-controller-v21")
    v18_applied = _apply(conn, approver, v18_consent)
    assert (v18_applied[4], v18_applied[5]) == ("tenant-controller-v18", "tenant-controller-v21")
    assert list(v18_applied[8]) == sorted((*_V19_DELTA, *_V20_DELTA, *_V21_DELTA))
    assert _active(conn, v18_root) == (
        v18_active_before | set(_V19_DELTA) | set(_V20_DELTA) | set(_V21_DELTA)
    )

    # Catches: a v19 root (notification preferences) unable to reach v20 or receiving
    # more than exactly the four complete-queue grants (ADR 0030).
    v19_active_before = _active(conn, v19_root)
    v19_consent = _consent(conn, v19_org, v19_root, v19_binding)
    assert v19_consent[1:3] == ("tenant-controller-v19", "tenant-controller-v21")
    v19_applied = _apply(conn, approver, v19_consent)
    assert (v19_applied[4], v19_applied[5]) == ("tenant-controller-v19", "tenant-controller-v21")
    assert list(v19_applied[8]) == sorted((*_V20_DELTA, *_V21_DELTA))
    assert _active(conn, v19_root) == v19_active_before | set(_V20_DELTA) | set(_V21_DELTA)

    # Catches: a v20 root (the complete queue) unable to reach v21 or receiving more than
    # exactly the waiting-room screen read.
    v20_active_before = _active(conn, v20_root)
    v20_consent = _consent(conn, v20_org, v20_root, v20_binding)
    assert v20_consent[1:3] == ("tenant-controller-v20", "tenant-controller-v21")
    v20_applied = _apply(conn, approver, v20_consent)
    assert (v20_applied[4], v20_applied[5]) == ("tenant-controller-v20", "tenant-controller-v21")
    assert list(v20_applied[8]) == _V21_DELTA == ["queue.display_read"]
    assert _active(conn, v20_root) == v20_active_before | set(_V21_DELTA)

    # Catches: adoption rewriting immutable policy rows or touching other roots.
    assert (
        conn.execute(
            "SELECT policy_key,revision,grants FROM request_engine.initial_controller_policies "
            "ORDER BY revision"
        ).fetchall()
        == policies_before
    )
    assert not _active(conn, legacy_root) & set(_V8_TO_V21_DELTA)
    # Catches: migration or provisioning upgrading an organization that never consented.
    assert not _active(conn, idle_root) & set(_V8_TO_V21_DELTA)
    assert conn.execute(
        "SELECT count(*) FROM request_engine.controller_policy_adoption_facts "
        "WHERE organization_id=%s",
        (idle_org,),
    ).fetchone() == (0,)
