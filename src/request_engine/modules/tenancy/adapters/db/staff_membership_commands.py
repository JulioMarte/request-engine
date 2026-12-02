import unicodedata
from typing import NoReturn, Protocol, runtime_checkable
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from request_engine.modules.tenancy.adapters.db.identity_audit import append_identity_audit
from request_engine.modules.tenancy.application.commands.identity_audit import (
    IdentityAuditAction,
    IdentityAuditDetails,
    IdentityAuditReason,
    IdentitySubjectKind,
    status_transition_reason,
)
from request_engine.modules.tenancy.application.commands.staff_membership import (
    InviteNativeStaffCommand,
    InviteNativeStaffResult,
    ReplaceStaffAuthorityCommand,
    TransitionStaffMembershipCommand,
    UpdateStaffProfileCommand,
)
from request_engine.modules.tenancy.application.errors import (
    StaffMembershipConflict,
    StaffMembershipForbidden,
    StaffMembershipInputInvalid,
    StaffMembershipNotFound,
    StaffMembershipRevisionConflict,
)
from request_engine.modules.tenancy.application.staff_action_proofs import (
    manage_authority_binding,
)
from request_engine.modules.tenancy.application.staff_authority import (
    validate_staff_capabilities,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.action_proofs import consume_action_proof
from request_engine.platform.db.session import SessionFactory, actor_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.security.action_proof import ActionProofReceipt
from request_engine.platform.security.context import ActorContext, PrincipalKind

_INVITE_CAPABILITY = "staff.invite"
_AUTHORITY_CAPABILITY = "staff.manage_authority"
_MEMBERSHIP_CAPABILITY = "staff.manage_membership"


@runtime_checkable
class _HasSqlState(Protocol):
    sqlstate: str | None


def _validate_provenance_reference(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 500:
        raise ValueError("provenance_reference must contain between 1 and 500 characters")
    return normalized


def _validate_idempotency_key(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("idempotency_key is required")
    return normalized


def _require_human_actor(actor: ActorContext) -> None:
    if actor.principal_kind is not PrincipalKind.HUMAN:
        raise StaffMembershipForbidden("staff membership administration requires a HUMAN actor")


def _raise_staff_db_error(exc: DBAPIError) -> NoReturn:
    sqlstate = exc.orig.sqlstate if isinstance(exc.orig, _HasSqlState) else None
    if sqlstate in {"28000", "42501"}:
        raise StaffMembershipForbidden("staff lifecycle authority was denied") from exc
    if sqlstate == "P0002":
        raise StaffMembershipNotFound("staff membership is not visible in this tenant") from exc
    if sqlstate == "40001":
        raise StaffMembershipRevisionConflict("staff lifecycle revision is stale") from exc
    if sqlstate in {"23505", "23514", "55000"}:
        raise StaffMembershipConflict("staff lifecycle state conflicts with this request") from exc
    if sqlstate == "22023":
        raise StaffMembershipInputInvalid("staff lifecycle input was rejected") from exc
    raise exc


def _replay_uuid(replay: dict[str, object], key: str) -> UUID:
    value = replay.get(key)
    if not isinstance(value, str):
        raise RuntimeError(f"completed staff idempotency replay has invalid {key}")
    try:
        return UUID(value)
    except ValueError as exc:
        raise RuntimeError(f"completed staff idempotency replay has invalid {key}") from exc


def _replay_invitation(replay: dict[str, object]) -> InviteNativeStaffResult:
    return InviteNativeStaffResult(
        membership_id=_replay_uuid(replay, "membership_id"),
        principal_id=_replay_uuid(replay, "principal_id"),
        binding_id=_replay_uuid(replay, "binding_id"),
    )


def _replay_revision(replay: dict[str, object], key: str) -> int:
    value = replay.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise RuntimeError(f"completed staff idempotency replay has invalid {key}")
    return value


class PostgresStaffMembershipCommands:
    """Typed, idempotent application boundary over RE-owned Staff lifecycle functions."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def update_staff_profile(
        self, actor: ActorContext, command: UpdateStaffProfileCommand
    ) -> int:
        _require_human_actor(actor)
        if not actor.allows(_MEMBERSHIP_CAPABILITY):
            raise StaffMembershipForbidden("staff profile management requires membership authority")
        if command.expected_profile_revision < 0:
            raise ValueError("expected_profile_revision cannot be negative")
        name = command.display_name.strip() if command.display_name is not None else None
        if name is not None and (
            not 1 <= len(name) <= 200
            or any(unicodedata.category(character).startswith("C") for character in name)
        ):
            raise ValueError("display_name must contain 1..200 characters without controls")
        provenance = _validate_provenance_reference(command.provenance_reference)
        key = _validate_idempotency_key(command.idempotency_key)
        fingerprint = command_fingerprint(
            _MEMBERSHIP_CAPABILITY,
            {
                "operation": "staff_profile_update",
                "membership_id": command.membership_id,
                "display_name": name,
                "expected_profile_revision": command.expected_profile_revision,
                "provenance_reference": provenance,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            try:
                idem_id, replay = await acquire_idempotency(
                    session,
                    organization_id=actor.organization_id,
                    principal_id=actor.principal_id,
                    capability=_MEMBERSHIP_CAPABILITY,
                    idempotency_key=key,
                    fingerprint=fingerprint,
                )
                # Same idempotency-before-root order as existing staff commands.
                # Revalidate before replay too; stale ActorContext is never enough.
                await session.execute(
                    text("SELECT request_cmd.lock_staff_member_profile(:member)"),
                    {"member": command.membership_id},
                )
                if replay is not None:
                    return _replay_revision(replay, "profile_revision")
                revision = int(
                    (
                        await session.execute(
                            text("""
                    SELECT request_cmd.write_staff_member_profile(
                        :member,:expected,:name,:provenance)
                """),
                            {
                                "member": command.membership_id,
                                "expected": command.expected_profile_revision,
                                "name": name,
                                "provenance": provenance,
                            },
                        )
                    ).scalar_one()
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            await append_audit(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                command_name="staff.profile.update",
                aggregate_kind="StaffMemberProfile",
                aggregate_id=command.membership_id,
                idempotency_id=idem_id,
                details={
                    "action": "profile_update",
                    "reason_code": "staff_profile_updated",
                    "revision_before": command.expected_profile_revision,
                    "revision_after": revision,
                    "provenance_reference": provenance,
                },
            )
            await complete_idempotency(session, idem_id, {"profile_revision": revision})
            return revision

    async def invite_native_staff(
        self,
        actor: ActorContext,
        command: InviteNativeStaffCommand,
    ) -> InviteNativeStaffResult:
        _require_human_actor(actor)
        if not actor.allows(_INVITE_CAPABILITY):
            raise StaffMembershipForbidden("staff command capability is absent from actor context")
        provenance = _validate_provenance_reference(command.provenance_reference)
        idempotency_key = _validate_idempotency_key(command.idempotency_key)
        fingerprint = command_fingerprint(
            _INVITE_CAPABILITY,
            {
                "identity_authority_id": command.identity_authority_id,
                "native_identity_id": command.native_identity_id,
                "provenance_reference": provenance,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                capability=_INVITE_CAPABILITY,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            try:
                # Idempotency precedes ordered tenant/actor locks on every path.
                # Completed receipts do not grant authority to a stale context.
                await session.execute(
                    text("SELECT request_cmd.lock_staff_command_authority(:capability)"),
                    {"capability": _INVITE_CAPABILITY},
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            if replay is not None:
                return _replay_invitation(replay)

            invitation = InviteNativeStaffResult(
                membership_id=uuid4(),
                principal_id=uuid4(),
                binding_id=uuid4(),
            )
            try:
                result = await session.execute(
                    text(
                        """
                        SELECT request_engine.invite_native_staff(
                            :membership_id,
                            :principal_id,
                            :binding_id,
                            :identity_authority_id,
                            :native_identity_id,
                            CAST(NULL AS uuid),
                            :provenance_reference
                        )
                        """
                    ),
                    {
                        "membership_id": invitation.membership_id,
                        "principal_id": invitation.principal_id,
                        "binding_id": invitation.binding_id,
                        "identity_authority_id": command.identity_authority_id,
                        "native_identity_id": command.native_identity_id,
                        "provenance_reference": provenance,
                    },
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            returned_binding_id = result.scalar_one()
            if returned_binding_id != invitation.binding_id:
                raise RuntimeError("staff invitation returned an unexpected binding identifier")
            await complete_idempotency(
                session,
                idempotency_id,
                {
                    "membership_id": str(invitation.membership_id),
                    "principal_id": str(invitation.principal_id),
                    "binding_id": str(invitation.binding_id),
                },
            )
            await append_identity_audit(
                session,
                actor=actor,
                command_name=_INVITE_CAPABILITY,
                aggregate_id=invitation.membership_id,
                idempotency_id=idempotency_id,
                details=IdentityAuditDetails(
                    action=IdentityAuditAction.INVITE,
                    reason_code=IdentityAuditReason.STAFF_INVITED,
                    subject_kind=IdentitySubjectKind.STAFF_MEMBERSHIP,
                    revision_before=0,
                    revision_after=1,
                ),
            )
            return invitation

    async def replace_staff_authority(
        self,
        actor: ActorContext,
        command: ReplaceStaffAuthorityCommand,
    ) -> int:
        _require_human_actor(actor)
        if not actor.allows(_AUTHORITY_CAPABILITY):
            raise StaffMembershipForbidden("staff command capability is absent from actor context")
        if command.expected_authority_revision <= 0:
            raise ValueError("expected_authority_revision must be positive")
        desired = validate_staff_capabilities(command.desired_capabilities)
        provenance = _validate_provenance_reference(command.provenance_reference)
        idempotency_key = _validate_idempotency_key(command.idempotency_key)
        fingerprint = command_fingerprint(
            _AUTHORITY_CAPABILITY,
            {
                "membership_id": command.membership_id,
                "expected_authority_revision": command.expected_authority_revision,
                "desired_capabilities": desired,
                "provenance_reference": provenance,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                capability=_AUTHORITY_CAPABILITY,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            try:
                # Idempotency precedes ordered tenant/actor locks on every path.
                # Completed receipts do not grant authority to a stale context.
                await session.execute(
                    text("SELECT request_cmd.lock_staff_command_authority(:capability)"),
                    {"capability": _AUTHORITY_CAPABILITY},
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            if replay is not None:
                return _replay_revision(replay, "authority_revision")
            receipt: ActionProofReceipt | None = None
            if command.action_proof is not None:
                # ADR 0023: consume the passkey approval in this same transaction, bound
                # to the binding recomputed from this command's own validated input.
                receipt = await consume_action_proof(
                    session,
                    command.action_proof,
                    manage_authority_binding(
                        actor,
                        membership_id=command.membership_id,
                        expected_authority_revision=command.expected_authority_revision,
                        desired_capabilities=desired,
                    ),
                    command="staff_manage_authority",
                )
            try:
                result = await session.execute(
                    text(
                        """
                        SELECT request_engine.replace_staff_authority(
                            :membership_id,
                            :expected_authority_revision,
                            :desired_capabilities,
                            :provenance_reference
                        )
                        """
                    ),
                    {
                        "membership_id": command.membership_id,
                        "expected_authority_revision": command.expected_authority_revision,
                        "desired_capabilities": list(desired),
                        "provenance_reference": provenance,
                    },
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            authority_revision = int(result.scalar_one())
            await complete_idempotency(
                session,
                idempotency_id,
                {"authority_revision": authority_revision},
            )
            await append_identity_audit(
                session,
                actor=actor,
                command_name=_AUTHORITY_CAPABILITY,
                aggregate_id=command.membership_id,
                idempotency_id=idempotency_id,
                details=IdentityAuditDetails(
                    action=IdentityAuditAction.AUTHORITY_REPLACE,
                    reason_code=IdentityAuditReason.AUTHORITY_REPLACED,
                    subject_kind=IdentitySubjectKind.STAFF_MEMBERSHIP,
                    revision_before=command.expected_authority_revision,
                    revision_after=authority_revision,
                    action_proof_id=None if receipt is None else receipt.proof_id,
                    action_proof_credential_hash=(
                        None if receipt is None else receipt.credential_hash
                    ),
                ),
            )
            return authority_revision

    async def transition_staff_membership(
        self,
        actor: ActorContext,
        command: TransitionStaffMembershipCommand,
    ) -> int:
        _require_human_actor(actor)
        if not actor.allows(_MEMBERSHIP_CAPABILITY):
            raise StaffMembershipForbidden("staff command capability is absent from actor context")
        if command.expected_revision <= 0:
            raise ValueError("expected_revision must be positive")
        provenance = _validate_provenance_reference(command.provenance_reference)
        idempotency_key = _validate_idempotency_key(command.idempotency_key)
        fingerprint = command_fingerprint(
            _MEMBERSHIP_CAPABILITY,
            {
                "membership_id": command.membership_id,
                "expected_revision": command.expected_revision,
                "target_status": command.target_status.value,
                "provenance_reference": provenance,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=actor.organization_id,
                principal_id=actor.principal_id,
                capability=_MEMBERSHIP_CAPABILITY,
                idempotency_key=idempotency_key,
                fingerprint=fingerprint,
            )
            try:
                # Idempotency precedes ordered tenant/actor locks on every path.
                # Completed receipts do not grant authority to a stale context.
                await session.execute(
                    text("SELECT request_cmd.lock_staff_command_authority(:capability)"),
                    {"capability": _MEMBERSHIP_CAPABILITY},
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            if replay is not None:
                return _replay_revision(replay, "membership_revision")
            try:
                result = await session.execute(
                    text(
                        """
                        SELECT request_engine.transition_staff_membership(
                            :membership_id,
                            :expected_revision,
                            :target_status,
                            :provenance_reference
                        )
                        """
                    ),
                    {
                        "membership_id": command.membership_id,
                        "expected_revision": command.expected_revision,
                        "target_status": command.target_status.value,
                        "provenance_reference": provenance,
                    },
                )
            except DBAPIError as exc:
                _raise_staff_db_error(exc)
            membership_revision = int(result.scalar_one())
            await complete_idempotency(
                session,
                idempotency_id,
                {"membership_revision": membership_revision},
            )
            await append_identity_audit(
                session,
                actor=actor,
                command_name=_MEMBERSHIP_CAPABILITY,
                aggregate_id=command.membership_id,
                idempotency_id=idempotency_id,
                details=IdentityAuditDetails(
                    action=IdentityAuditAction.STATUS_TRANSITION,
                    reason_code=status_transition_reason(
                        IdentitySubjectKind.STAFF_MEMBERSHIP,
                        command.target_status.value,
                    ),
                    subject_kind=IdentitySubjectKind.STAFF_MEMBERSHIP,
                    revision_before=command.expected_revision,
                    revision_after=membership_revision,
                ),
            )
            return membership_revision
