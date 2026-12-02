"""HTTP error mapping for the tenancy party registry capabilities."""

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from request_engine.modules.tenancy.application.errors import (
    HolderContactRequired,
    PartyAuthorityInputInvalid,
    PartyAuthorityStaffOnly,
    PartyContactPointBelongsToOtherParty,
    PartyContactPointExists,
    PartyContactPointNotFound,
    PartyContactPointPossessionVerified,
    PartyContactPossessionConflict,
    PartyDocumentConflict,
    PartyNotFound,
    PartyRegistryError,
    PartyRelationshipExists,
    PartyRelationshipNotFound,
    PartyRepresentationExists,
    PartyRepresentationNotFound,
    PartyRevisionNotFound,
    PartyRevisionTargetInvalid,
    RepresentativeAmbiguous,
)
from request_engine.platform.http.errors import ErrorBody, ErrorEnvelope, ErrorResolution


class PartyRegistryInputInvalid(Exception):
    """Raised at the transport edge when command input fails validation."""


def add_party_registry_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(PartyRegistryError, party_registry_error_handler)
    app.add_exception_handler(PartyRegistryInputInvalid, party_registry_input_error_handler)


async def party_registry_input_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, PartyRegistryInputInvalid):
        raise exc
    return _response(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        ErrorBody(
            code="party_registry_input_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": str(exc)},
        ),
    )


async def party_registry_error_handler(_: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, PartyRegistryError):
        raise exc
    status_code, body = _party_registry_error(exc)
    return _response(status_code, body)


def _document_conflict_details(exc: PartyDocumentConflict) -> dict[str, object]:
    details: dict[str, object] = {"reason": exc.reason}
    if exc.conflict is not None:
        details["conflict"] = exc.conflict
    if exc.existing_party_id is not None:
        details["existing_party_id"] = str(exc.existing_party_id)
    if exc.existing_display_name is not None:
        details["existing_display_name"] = exc.existing_display_name
    return details


def _contact_point_not_found_details(exc: PartyContactPointNotFound) -> dict[str, object]:
    details: dict[str, object] = {"party_id": str(exc.party_id)}
    if exc.contact_point_id is not None:
        details["contact_point_id"] = str(exc.contact_point_id)
    else:
        details["channel"] = exc.channel or ""
        details["normalized_value"] = exc.normalized_value or ""
    return details


_CONTACT_CONFLICT_CODES: dict[type[PartyRegistryError], str] = {
    PartyContactPointPossessionVerified: "contact_point_possession_verified",
    PartyContactPointBelongsToOtherParty: "contact_point_belongs_to_other_party",
    PartyContactPossessionConflict: "contact_possession_conflict",
}


def _third_party_authority_error(exc: PartyRegistryError) -> tuple[int, ErrorBody] | None:
    """Typed F1 failures; 404s stay opaque and conflicts never reveal another Party."""

    if isinstance(exc, PartyAuthorityStaffOnly):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="party_authority_staff_only",
            message=str(exc),
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
            details={"principal_id": str(exc.principal_id)},
        )
    if isinstance(exc, HolderContactRequired):
        return status.HTTP_403_FORBIDDEN, ErrorBody(
            code="holder_contact_required",
            message=str(exc),
            resolution=ErrorResolution.REQUEST_AUTHORITY,
        )
    if isinstance(exc, RepresentativeAmbiguous):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="representative_ambiguous",
            message=str(exc),
            resolution=ErrorResolution.OPERATOR_INTERVENTION,
        )
    if isinstance(exc, PartyAuthorityInputInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="party_authority_input_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"reason": exc.reason},
        )
    if isinstance(
        exc,
        PartyContactPointPossessionVerified
        | PartyContactPointBelongsToOtherParty
        | PartyContactPossessionConflict,
    ):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code=_CONTACT_CONFLICT_CODES[type(exc)],
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id), "contact_point_id": str(exc.contact_point_id)},
        )
    if isinstance(exc, PartyRelationshipExists):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="party_relationship_exists",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "party_id": str(exc.party_id),
                "related_party_id": str(exc.related_party_id),
                "kind": exc.kind,
            },
        )
    if isinstance(exc, PartyRepresentationExists):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="party_representation_exists",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "represented_party_id": str(exc.represented_party_id),
                "representative_party_id": str(exc.representative_party_id),
            },
        )
    if isinstance(exc, PartyRelationshipNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_relationship_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id), "relationship_id": str(exc.relationship_id)},
        )
    if isinstance(exc, PartyRepresentationNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_representation_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "party_id": str(exc.party_id),
                "representation_id": str(exc.representation_id),
            },
        )
    return None


def _party_registry_error(exc: PartyRegistryError) -> tuple[int, ErrorBody]:
    third_party = _third_party_authority_error(exc)
    if third_party is not None:
        return third_party
    if isinstance(exc, PartyDocumentConflict):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="party_document_conflict",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details=_document_conflict_details(exc),
        )
    if isinstance(exc, PartyContactPointExists):
        return status.HTTP_409_CONFLICT, ErrorBody(
            code="party_contact_point_exists",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "party_id": str(exc.party_id),
                "channel": exc.channel,
                "normalized_value": exc.normalized_value,
            },
        )
    if isinstance(exc, PartyContactPointNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_contact_point_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details=_contact_point_not_found_details(exc),
        )
    if isinstance(exc, PartyNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id)},
        )
    if isinstance(exc, PartyRevisionNotFound):
        return status.HTTP_404_NOT_FOUND, ErrorBody(
            code="party_revision_not_found",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={"party_id": str(exc.party_id), "revision": exc.revision},
        )
    if isinstance(exc, PartyRevisionTargetInvalid):
        return status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorBody(
            code="party_revision_target_invalid",
            message=str(exc),
            resolution=ErrorResolution.FIX_REQUEST,
            details={
                "party_id": str(exc.party_id),
                "target_revision": exc.target_revision,
                "current_revision": exc.current_revision,
            },
        )
    return status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorBody(
        code="party_registry_error",
        message="the party registry command failed",
        resolution=ErrorResolution.OPERATOR_INTERVENTION,
    )


def _response(status_code: int, body: ErrorBody) -> JSONResponse:
    content = ErrorEnvelope(error=body).model_dump(mode="json")
    return JSONResponse(status_code=status_code, content=content)
