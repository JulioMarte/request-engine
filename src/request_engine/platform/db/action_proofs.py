"""Consume an action-bound passkey proof inside the owning command's transaction.

ADR 0023 (tenant scope, ``request_cmd``) and ADR 0024 (platform scope, executed by the
platform control login inside the platform command transaction).
"""

from typing import Protocol, runtime_checkable

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.platform.security.action_proof import (
    ActionBinding,
    ActionProofInvalid,
    ActionProofMismatch,
    ActionProofReceipt,
    PresentedActionProof,
    action_digest,
)


@runtime_checkable
class _HasSqlState(Protocol):
    sqlstate: str | None


async def consume_action_proof(
    session: AsyncSession,
    proof: PresentedActionProof,
    binding: ActionBinding,
    *,
    command: str,
) -> ActionProofReceipt:
    """Consume ``proof`` for ``binding`` in the caller's open actor transaction.

    PostgreSQL matches organization (none for platform scope), principal and native
    session from the trusted actor context already bound to this transaction, never
    from arguments; the caller
    supplies only the binding it recomputed from its own validated command. The proof
    row lock makes a concurrent double use single-winner, and a rolled-back command
    leaves the proof unconsumed.
    """

    try:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT proof_id, credential_hash FROM "
                        f"{_consumer(binding)}("
                        ":proof_id,:proof_digest,:kind,:action_digest,:command)"
                    ),
                    {
                        "proof_id": proof.proof_id,
                        "proof_digest": proof.digest,
                        "kind": binding.kind,
                        "action_digest": action_digest(binding),
                        "command": command,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
    except DBAPIError as exc:
        sqlstate = exc.orig.sqlstate if isinstance(exc.orig, _HasSqlState) else None
        if sqlstate == "RAP02":
            raise ActionProofMismatch("action proof approves a different action") from None
        if sqlstate == "RAP01":
            raise ActionProofInvalid("action proof is invalid") from None
        raise
    if row is None:
        raise ActionProofInvalid("action proof is invalid")
    return ActionProofReceipt(proof_id=row["proof_id"], credential_hash=str(row["credential_hash"]))


def _consumer(binding: ActionBinding) -> str:
    if binding.platform_scope:
        return "request_platform.consume_webauthn_action_proof"
    return "request_cmd.consume_webauthn_action_proof"
