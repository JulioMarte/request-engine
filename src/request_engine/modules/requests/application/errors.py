from uuid import UUID

from request_engine.modules.requests.domain.errors import RequestError
from request_engine.modules.requests.domain.errors import (
    RequestPayloadInvalid as RequestPayloadInvalid,
)
from request_engine.modules.requests.domain.errors import (
    UnsupportedRequestSchema as UnsupportedRequestSchema,
)


class RequestDefinitionNotFound(RequestError):
    def __init__(self, request_key: str, version: int | None) -> None:
        version_label = f" version {version}" if version is not None else ""
        super().__init__(f"RequestDefinition {request_key!r}{version_label} was not found")
        self.request_key = request_key
        self.version = version


class RequestDefinitionVersionNotFound(RequestError):
    def __init__(self, version_id: UUID) -> None:
        super().__init__(f"RequestDefinitionVersion {version_id} was not found")
        self.version_id = version_id


class RequestDefinitionInactive(RequestError):
    def __init__(self, version_id: UUID) -> None:
        super().__init__(f"RequestDefinitionVersion {version_id} belongs to an inactive definition")
        self.version_id = version_id


class RequestDefinitionConfigurationConflict(RequestError):
    def __init__(self, reason: str, current_revision: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.current_revision = current_revision


class RequestResultNotDefined(RequestError):
    def __init__(self, version_id: UUID) -> None:
        super().__init__(f"RequestDefinitionVersion {version_id} has no result schema")
        self.version_id = version_id


class RequestNotFound(RequestError):
    def __init__(self, request_id: UUID) -> None:
        super().__init__(f"Request {request_id} was not found")
        self.request_id = request_id


class RequestNotOpen(RequestError):
    def __init__(self, request_id: UUID, status: str) -> None:
        super().__init__(f"Request {request_id} is not open: {status}")
        self.request_id = request_id
        self.status = status


class RequestRevisionConflict(RequestError):
    def __init__(self, request_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"Request {request_id} revision mismatch: expected {expected}, current {actual}"
        )
        self.request_id = request_id
        self.expected = expected
        self.actual = actual


class RequestResultAlreadyRecorded(RequestError):
    def __init__(self, request_id: UUID) -> None:
        super().__init__(f"Request {request_id} already has a recorded result")
        self.request_id = request_id


class RequestResultRequired(RequestError):
    def __init__(self, request_id: UUID) -> None:
        super().__init__(f"Request {request_id} requires a validated result before completion")
        self.request_id = request_id


class RequestPartyNotUsable(RequestError):
    def __init__(self, party_id: UUID) -> None:
        super().__init__(f"Party {party_id} was not found or is inactive")
        self.party_id = party_id


class RequestPartyAuthorityRequired(RequestError):
    def __init__(self, requester_party_id: UUID | None, scope_key: str) -> None:
        if requester_party_id is None:
            requester = "unattributed Request"
        else:
            requester = str(requester_party_id)
        super().__init__(f"Party authority {scope_key!r} is required for {requester}")
        self.requester_party_id = requester_party_id
        self.scope_key = scope_key


class ExternalCorrelationConflict(RequestError):
    def __init__(self, correlation_kind: str, provider_key: str, external_key: str) -> None:
        super().__init__(
            "external correlation already belongs to another Request: "
            f"{correlation_kind}/{provider_key}/{external_key}"
        )
        self.correlation_kind = correlation_kind
        self.provider_key = provider_key
        self.external_key = external_key


class ThirdPartyConsentError(RequestError):
    """Base class for third-party consent envelope failures."""


class ConsentRequestInvalid(ThirdPartyConsentError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ConsentRequestNotFound(ThirdPartyConsentError):
    def __init__(self, target_kind: str, target_id: UUID) -> None:
        super().__init__(f"{target_kind} {target_id} was not found")
        self.target_kind = target_kind
        self.target_id = target_id


class ConsentTargetNotChangeable(ThirdPartyConsentError):
    """The Reservation cannot be changed as asked (status, revision or option)."""

    def __init__(self, reason: str, current_revision: int | None = None) -> None:
        super().__init__(f"the appointment cannot be changed: {reason}")
        self.reason = reason
        self.current_revision = current_revision


class ConsentNotRequired(ThirdPartyConsentError):
    """The attested requester already holds authority and can act directly."""

    def __init__(self) -> None:
        super().__init__("the requester already has authority; call the appointment command")


class ConsentHolderUnreachable(ThirdPartyConsentError):
    def __init__(self, holder_party_id: UUID) -> None:
        super().__init__(
            "the holder has no possession-verified WhatsApp contact point to ask for consent"
        )
        self.holder_party_id = holder_party_id


class ConsentRequestAlreadyLive(ThirdPartyConsentError):
    def __init__(self, reservation_id: UUID) -> None:
        super().__init__(f"Reservation {reservation_id} already has a live consent request")
        self.reservation_id = reservation_id


class ConsentRequestNotPending(ThirdPartyConsentError):
    def __init__(self, consent_request_id: UUID, status: str) -> None:
        super().__init__(f"consent request {consent_request_id} is {status}")
        self.consent_request_id = consent_request_id
        self.status = status


class ConsentRevisionConflict(ThirdPartyConsentError):
    def __init__(self, consent_request_id: UUID, expected: int, actual: int) -> None:
        super().__init__(
            f"consent request {consent_request_id} revision {actual} does not match {expected}"
        )
        self.consent_request_id = consent_request_id
        self.expected = expected
        self.actual = actual


class ConsentHolderProofRequired(ThirdPartyConsentError):
    """Only the holder, proven by the holder's own verified contact point, may answer."""

    def __init__(self) -> None:
        super().__init__(
            "the answer must be attested from the holder's own possession-verified contact point"
        )


class ConsentStaffOnly(ThirdPartyConsentError):
    """Staff follow-up of unanswered requests is for HUMAN staff, never an agent."""

    def __init__(self, principal_id: UUID) -> None:
        super().__init__("only human staff follow up unanswered third-party requests")
        self.principal_id = principal_id


class ConsentRequestNotExpired(ThirdPartyConsentError):
    """Only an unanswered (expired) request not yet reviewed takes a staff review."""

    def __init__(self, consent_request_id: UUID, reason: str) -> None:
        super().__init__(f"consent request {consent_request_id} cannot be reviewed: {reason}")
        self.consent_request_id = consent_request_id
        self.reason = reason
