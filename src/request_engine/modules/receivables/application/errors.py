from uuid import UUID


class ReceivableError(Exception):
    """Base class for receivable owner failures mapped to typed HTTP errors."""


class ReceivableNotFound(ReceivableError):
    def __init__(self, receivable_id: UUID) -> None:
        super().__init__("receivable not found in this organization")
        self.receivable_id = receivable_id


class ReceivableRevisionConflict(ReceivableError):
    def __init__(self, receivable_id: UUID, current_revision: int) -> None:
        super().__init__("receivable revision is stale")
        self.receivable_id = receivable_id
        self.current_revision = current_revision


class ReceivableStateConflict(ReceivableError):
    def __init__(self, receivable_id: UUID, status: str) -> None:
        super().__init__(f"receivable is {status}")
        self.receivable_id = receivable_id
        self.status = status


class ReminderPolicyRevisionConflict(ReceivableError):
    def __init__(self, current_revision: int) -> None:
        super().__init__("reminder policy revision is stale")
        self.current_revision = current_revision


class ReceivablePartyNotFound(ReceivableError):
    def __init__(self, party_id: UUID) -> None:
        super().__init__("party not found in this organization")
        self.party_id = party_id


class ReceivableIdempotencyConflict(ReceivableError):
    """The Idempotency-Key was reused for a different request."""
