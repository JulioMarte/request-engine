from uuid import UUID

from request_engine.modules.communications.domain.errors import CommunicationsError
from request_engine.modules.communications.domain.errors import (
    DeliveryConfigurationError as DeliveryConfigurationError,
)


class RecipientNotFound(CommunicationsError):
    def __init__(self, party_id: UUID) -> None:
        super().__init__(f"recipient Party {party_id} was not found or is inactive")
        self.party_id = party_id


class ContactPointNotUsable(CommunicationsError):
    def __init__(self, contact_point_id: UUID) -> None:
        super().__init__(
            f"contact point {contact_point_id} does not belong to the active recipient"
        )
        self.contact_point_id = contact_point_id


class InvalidCommunicationWindow(CommunicationsError):
    pass


class CommunicationDedupeConflict(CommunicationsError):
    def __init__(self, dedupe_key: str) -> None:
        super().__init__(f"communication dedupe key {dedupe_key!r} identifies different intent")
        self.dedupe_key = dedupe_key


class CommunicationTaskNotFound(CommunicationsError):
    def __init__(self, communication_task_id: UUID) -> None:
        super().__init__(f"CommunicationTask {communication_task_id} was not found")
        self.communication_task_id = communication_task_id


class CommunicationDeliveryNotFound(CommunicationsError):
    def __init__(self, delivery_id: UUID) -> None:
        super().__init__(f"CommunicationDelivery {delivery_id} was not found")
        self.delivery_id = delivery_id


class ReminderPlanNotFound(CommunicationsError):
    def __init__(self, reminder_plan_id: UUID) -> None:
        super().__init__(f"ReminderPlan {reminder_plan_id} was not found")
        self.reminder_plan_id = reminder_plan_id


class ReminderPlanNotActive(CommunicationsError):
    def __init__(self, reminder_plan_id: UUID, status: str) -> None:
        super().__init__(f"ReminderPlan {reminder_plan_id} is not active: {status}")
        self.reminder_plan_id = reminder_plan_id
        self.status = status


class ReminderPlanRevisionConflict(CommunicationsError):
    def __init__(self, reminder_plan_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"ReminderPlan {reminder_plan_id} revision conflict: "
            f"expected {expected}, current {actual}"
        )
        self.reminder_plan_id = reminder_plan_id
        self.expected = expected
        self.actual = actual


class ReminderSubjectAuthorityRequired(CommunicationsError):
    def __init__(self, subject_party_id: UUID, scope_key: str) -> None:
        super().__init__(
            f"Principal is not authorized to act for Party {subject_party_id} in scope {scope_key}"
        )
        self.subject_party_id = subject_party_id
        self.scope_key = scope_key


class OrganizationChannelPolicyRevisionConflict(CommunicationsError):
    def __init__(self, purpose: str, expected: int, actual: int) -> None:
        super().__init__(
            f"organization channel policy for {purpose} revision conflict: "
            f"expected {expected}, current {actual}"
        )
        self.purpose = purpose
        self.expected = expected
        self.actual = actual


class QuietHoursRevisionConflict(CommunicationsError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(
            f"organization quiet hours revision conflict: expected {expected}, current {actual}"
        )
        self.expected = expected
        self.actual = actual


class SettingsRevisionConflict(CommunicationsError):
    """A revisioned Communications document (delivery settings, a party's preferences)
    changed since it was read."""

    def __init__(self, aggregate_kind: str, expected: int, actual: int) -> None:
        super().__init__(
            f"{aggregate_kind} revision conflict: expected {expected}, current {actual}"
        )
        self.aggregate_kind = aggregate_kind
        self.expected = expected
        self.actual = actual


class PreferenceSubjectNotFound(CommunicationsError):
    """The Party is not an active Party of this organization, or the attested sender
    is no Party of it (holder operations)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
