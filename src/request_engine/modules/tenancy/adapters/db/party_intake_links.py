"""PostgreSQL T3 intake links (one-time form for cédula and insurance).

Issue (one idempotent tenant transaction): attest the sender (E5) → LOCK the sender's
possessing contact point and Party FOR SHARE → supersede the Party's open link → INSERT the
new link with the SHA-256 of a fresh 256-bit secret → audit. The raw token is returned once
and stored nowhere (the idempotency receipt keeps no token).

Read / submit (no principal: the token is the authority): the tenant comes from the token,
the link is found by hash under that tenant's RLS. Submit LOCKs the link FOR UPDATE,
re-checks it is open and unexpired, writes the values on the Party in savepoints (a
conflicting value is not written and only marks ``needs_review``), closes the link and
audits under the issuing principal with ``source_kind = subject``. No value is ever stored
on the link, logged or returned.
"""

import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.adapters.db.party_revision_ledger import record_party_revision
from request_engine.modules.tenancy.application.errors import HolderContactRequired
from request_engine.modules.tenancy.application.party_intake import (
    IntakeForm,
    IntakeLinkInvalid,
    IntakeLinkStatus,
    IntakeSubmission,
    IssuedIntakeLink,
    IssueIntakeLinkCommand,
)
from request_engine.modules.tenancy.contracts.party_registry import PartySourceKind
from request_engine.modules.tenancy.domain.party_intake import (
    MAX_FAILED_ATTEMPTS,
    IntakeToken,
    IntakeValueInvalid,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)

_ISSUE = "parties.issue_intake_link"
_SUBMIT = "parties.intake_link_submit"
_PLATFORM = "intake_link"

_ATTEST_SQL = text(
    "SELECT request_engine.attest_inbound_contact_possession("
    ":organization_id, :channel, :value, :principal_id)"
)
_POSSESSOR_SQL = text(
    """
    SELECT cp.id AS contact_point_id, cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active AND cp.belongs_to_party_id IS NULL AND p.active
    FOR SHARE OF cp, p
    """
)
_RESERVATION_SQL = text(
    "SELECT 1 FROM request_engine.reservations "
    "WHERE organization_id = :organization_id AND id = :reservation_id "
    "AND subject_party_id = :party_id"
)
_SUPERSEDE_SQL = text(
    "UPDATE request_engine.party_intake_links SET status = 'superseded' "
    "WHERE organization_id = :organization_id AND party_id = :party_id AND status = 'open'"
)
_INSERT_SQL = text(
    """
    INSERT INTO request_engine.party_intake_links
        (organization_id, party_id, token_hash, fields, reservation_id, expires_at,
         issued_by_principal_id, issued_contact_point_id)
    SELECT :organization_id, :party_id, :token_hash, CAST(:fields AS text[]), :reservation_id,
           now_.t + make_interval(mins => :minutes), :principal_id, :contact_point_id
    FROM (SELECT clock_timestamp() AS t) now_
    RETURNING id, expires_at
    """
)
_OPEN_LINK = """
    SELECT l.id, l.party_id, l.fields, l.expires_at, l.issued_by_principal_id,
           l.failed_attempts
    FROM request_engine.party_intake_links l
    WHERE l.organization_id = :organization_id AND l.token_hash = :token_hash
      AND l.status = 'open' AND l.expires_at > clock_timestamp()
"""
_BUSINESS_SQL = text(
    "SELECT display_name FROM request_engine.organizations WHERE id = :organization_id"
)
_REJECT_SQL = text(
    """
    UPDATE request_engine.party_intake_links
       SET failed_attempts = failed_attempts + 1,
           status = CASE WHEN failed_attempts + 1 >= :max THEN 'locked' ELSE 'open' END
     WHERE organization_id = :organization_id AND token_hash = :token_hash
       AND status = 'open' AND expires_at > clock_timestamp()
    """
)
_CLOSE_SQL = text(
    """
    UPDATE request_engine.party_intake_links
       SET status = 'submitted', submitted_at = clock_timestamp(), outcome = :outcome,
           submitted_fields = CAST(:submitted_fields AS text[]),
           review_reasons = CAST(:review_reasons AS text[])
     WHERE organization_id = :organization_id AND id = :link_id
    """
)
_CURRENT_CEDULA_SQL = text(
    "SELECT normalized_value FROM request_engine.party_identity_documents "
    "WHERE organization_id = :organization_id AND party_id = :party_id "
    "AND kind = 'cedula' AND authority = 'DO:JCE' AND active LIMIT 1"
)
_INSERT_CEDULA_SQL = text(
    """
    INSERT INTO request_engine.party_identity_documents
        (organization_id, party_id, kind, authority, normalized_value, created_by_principal_id,
         source_kind, platform)
    VALUES (:organization_id, :party_id, 'cedula', 'DO:JCE', :value, :principal_id,
            'subject', :platform)
    """
)
_INSERT_INSURANCE_SQL = text(
    """
    INSERT INTO request_engine.party_administrative_identifiers (
        organization_id, party_id, kind, issuer, normalized_issuer, value, normalized_value,
        created_by_principal_id, source_kind, platform)
    VALUES (:organization_id, :party_id, 'insurance_member', :issuer, :normalized_issuer,
            :value, :normalized_value, :principal_id, 'subject', :platform)
    ON CONFLICT DO NOTHING
    RETURNING id
    """
)
_SAME_INSURANCE_SQL = text(
    "SELECT 1 FROM request_engine.party_administrative_identifiers "
    "WHERE organization_id = :organization_id AND party_id = :party_id "
    "AND kind = 'insurance_member' AND normalized_issuer = :normalized_issuer "
    "AND normalized_value = :normalized_value AND active"
)
_LIST_SQL = text(
    """
    SELECT id, fields, status, expires_at, created_at, submitted_at, outcome,
           submitted_fields, review_reasons
    FROM request_engine.party_intake_links
    WHERE organization_id = :organization_id AND party_id = :party_id
    ORDER BY created_at DESC
    LIMIT 20
    """
)


@dataclass(frozen=True, slots=True)
class _SubjectAttribution:
    """The patient filled the form: subject-attributed, audited under the issuer."""

    organization_id: UUID
    principal_id: UUID
    source_kind: PartySourceKind = PartySourceKind.SUBJECT
    platform: str | None = _PLATFORM
    technical_principal_id: UUID | None = None


def _is_unique(exc: IntegrityError) -> bool:
    return getattr(exc.orig, "sqlstate", None) == "23505"


class PostgresPartyIntakeLinks:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def issue(self, command: IssueIntakeLinkCommand) -> IssuedIntakeLink:
        fingerprint = command_fingerprint(
            _ISSUE,
            {
                "sender": command.sender.audit_details(),
                "fields": list(command.fields),
                "expires_in_minutes": command.expires_in_minutes,
                "reservation_id": str(command.reservation_id) if command.reservation_id else None,
            },
        )
        contact = {
            "organization_id": command.organization_id,
            "channel": command.sender.channel,
            "value": command.sender.normalized_value,
        }
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_ISSUE,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return IssuedIntakeLink(
                    intake_link_id=UUID(str(replay["intake_link_id"])),
                    expires_at=datetime.fromisoformat(str(replay["expires_at"])),
                    fields=tuple(cast(list[str], replay["fields"])),
                    token=None,
                )
            await session.execute(_ATTEST_SQL, {**contact, "principal_id": command.principal_id})
            holder = (await session.execute(_POSSESSOR_SQL, contact)).mappings().first()
            if holder is None:
                raise HolderContactRequired()
            party_id = cast(UUID, holder["party_id"])
            if (
                command.reservation_id is not None
                and (
                    await session.execute(
                        _RESERVATION_SQL,
                        {
                            "organization_id": command.organization_id,
                            "reservation_id": command.reservation_id,
                            "party_id": party_id,
                        },
                    )
                ).first()
                is None
            ):
                raise ValueError("reservation_id is not an appointment of the sender")
            await session.execute(
                _SUPERSEDE_SQL, {"organization_id": command.organization_id, "party_id": party_id}
            )
            token = IntakeToken(command.organization_id, secrets.token_urlsafe(32))
            row = (
                (
                    await session.execute(
                        _INSERT_SQL,
                        {
                            "organization_id": command.organization_id,
                            "party_id": party_id,
                            "token_hash": token.secret_hash,
                            "fields": list(command.fields),
                            "reservation_id": command.reservation_id,
                            "minutes": command.expires_in_minutes,
                            "principal_id": command.principal_id,
                            "contact_point_id": holder["contact_point_id"],
                        },
                    )
                )
                .mappings()
                .one()
            )
            link_id = cast(UUID, row["id"])
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_ISSUE,
                aggregate_kind="PartyIntakeLink",
                aggregate_id=link_id,
                idempotency_id=idempotency_id,
                details={
                    "party_id": str(party_id),
                    "fields": list(command.fields),
                    "expires_at": row["expires_at"].isoformat(),
                    "contact_point_id": str(holder["contact_point_id"]),
                },
            )
            await complete_idempotency(
                session,
                idempotency_id,
                {
                    "intake_link_id": str(link_id),
                    "expires_at": row["expires_at"].isoformat(),
                    "fields": list(command.fields),
                },
            )
            return IssuedIntakeLink(
                intake_link_id=link_id,
                expires_at=row["expires_at"],
                fields=command.fields,
                token=token.render(),
            )

    async def _open(
        self, session: AsyncSession, token: IntakeToken, *, lock: bool
    ) -> RowMapping | None:
        sql = _OPEN_LINK + (" FOR UPDATE OF l" if lock else "")
        row = (
            (
                await session.execute(
                    text(sql),
                    {"organization_id": token.organization_id, "token_hash": token.secret_hash},
                )
            )
            .mappings()
            .first()
        )
        if row is None or int(row["failed_attempts"]) >= MAX_FAILED_ATTEMPTS:
            return None
        return row

    async def read(self, token: IntakeToken) -> IntakeForm:
        async with tenant_transaction(self._session_factory, token.organization_id) as session:
            link = await self._open(session, token, lock=False)
            if link is None:
                raise IntakeLinkInvalid()
            business = (
                await session.execute(_BUSINESS_SQL, {"organization_id": token.organization_id})
            ).scalar_one_or_none()
        return IntakeForm(
            business_display_name=cast(str, business or ""),
            fields=tuple(cast(list[str], link["fields"])),
            expires_at=link["expires_at"],
        )

    async def count_rejected(self, token: IntakeToken) -> None:
        async with tenant_transaction(self._session_factory, token.organization_id) as session:
            await session.execute(
                _REJECT_SQL,
                {
                    "organization_id": token.organization_id,
                    "token_hash": token.secret_hash,
                    "max": MAX_FAILED_ATTEMPTS,
                },
            )

    async def submit(self, submission: IntakeSubmission) -> None:
        token = submission.token
        async with tenant_transaction(self._session_factory, token.organization_id) as session:
            link = await self._open(session, token, lock=True)
            if link is None:
                raise IntakeLinkInvalid()
            fields = set(cast(list[str], link["fields"]))
            unrequested = (submission.cedula is not None and "cedula" not in fields) or (
                (submission.insurance is not None or submission.without_insurance)
                and "insurance" not in fields
            )
            if not unrequested:
                outcome = await self._write_values(session, token.organization_id, link, submission)
                await self._close(session, token.organization_id, link, *outcome)
                return
        # Outside the rolled-forward (empty) transaction: count it against the link.
        await self.count_rejected(token)
        raise IntakeValueInvalid("form", "a field that was not requested")

    async def _write_values(
        self,
        session: AsyncSession,
        organization_id: UUID,
        link: RowMapping,
        submission: IntakeSubmission,
    ) -> tuple[list[str], list[str]]:
        party_id = cast(UUID, link["party_id"])
        issuer = cast(UUID, link["issued_by_principal_id"])
        scope = {"organization_id": organization_id, "party_id": party_id}
        submitted: list[str] = []
        reasons: list[str] = []
        if submission.cedula is not None:
            submitted.append("cedula")
            current = (await session.execute(_CURRENT_CEDULA_SQL, scope)).scalar_one_or_none()
            if current is not None and current != submission.cedula:
                reasons.append("cedula_differs")
            elif current is None:
                try:
                    async with session.begin_nested():
                        await session.execute(
                            _INSERT_CEDULA_SQL,
                            {
                                **scope,
                                "value": submission.cedula,
                                "principal_id": issuer,
                                "platform": _PLATFORM,
                            },
                        )
                    await record_party_revision(
                        session,
                        command=_SubjectAttribution(organization_id, issuer),
                        organization_id=organization_id,
                        party_id=party_id,
                        change_kind="document_added",
                    )
                except IntegrityError as exc:
                    if not _is_unique(exc):
                        raise
                    reasons.append("cedula_in_use")
        if submission.insurance is not None:
            submitted.append("insurance")
            values = {
                **scope,
                "issuer": submission.insurance.issuer,
                "normalized_issuer": submission.insurance.normalized_issuer,
                "value": submission.insurance.member_id,
                "normalized_value": submission.insurance.normalized_member_id,
                "principal_id": issuer,
                "platform": _PLATFORM,
            }
            inserted = (await session.execute(_INSERT_INSURANCE_SQL, values)).first()
            if (
                inserted is None
                and (await session.execute(_SAME_INSURANCE_SQL, values)).first() is None
            ):
                reasons.append("insurance_in_use")
        if submission.without_insurance:
            submitted.append("no_insurance")
        return submitted, reasons

    async def _close(
        self,
        session: AsyncSession,
        organization_id: UUID,
        link: RowMapping,
        submitted: list[str],
        reasons: list[str],
    ) -> None:
        outcome = "needs_review" if reasons else "stored"
        await session.execute(
            _CLOSE_SQL,
            {
                "organization_id": organization_id,
                "link_id": link["id"],
                "outcome": outcome,
                "submitted_fields": submitted,
                "review_reasons": reasons or None,
            },
        )
        await append_audit(
            session,
            organization_id=organization_id,
            principal_id=cast(UUID, link["issued_by_principal_id"]),
            command_name=_SUBMIT,
            aggregate_kind="PartyIntakeLink",
            aggregate_id=cast(UUID, link["id"]),
            # No idempotency record: the link's single use is the replay guard.
            idempotency_id=None,
            details={
                "party_id": str(link["party_id"]),
                "source_kind": PartySourceKind.SUBJECT.value,
                "submitted_fields": submitted,
                "outcome": outcome,
                "review_reasons": reasons,
            },
        )

    async def list_for_party(
        self, organization_id: UUID, party_id: UUID
    ) -> tuple[IntakeLinkStatus, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            rows = (
                (
                    await session.execute(
                        _LIST_SQL, {"organization_id": organization_id, "party_id": party_id}
                    )
                )
                .mappings()
                .all()
            )
        return tuple(
            IntakeLinkStatus(
                intake_link_id=cast(UUID, row["id"]),
                fields=tuple(cast(list[str], row["fields"])),
                status=cast(str, row["status"]),
                expires_at=row["expires_at"],
                created_at=row["created_at"],
                submitted_at=row["submitted_at"],
                outcome=cast(str | None, row["outcome"]),
                submitted_fields=tuple(cast(list[str] | None, row["submitted_fields"]) or ()),
                review_reasons=tuple(cast(list[str] | None, row["review_reasons"]) or ()),
            )
            for row in rows
        )
