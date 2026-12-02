"""Recurring charge plans on PostgreSQL (N6): commands, reads and period generation.

A plan generates one ordinary receivable per period (``external_ref =
plan:{plan_id}:{YYYYMMDD}``, ``plan_id`` + ``plan_occurrence`` unique), each with its
payment-reminder occurrence (``replan``), for every period whose due date falls within
``GENERATION_LOOKAHEAD_DAYS`` of the business's local today (so the "days before"
reminder, at most 30, always has room). The next generation is a ScheduledAction
``receivables/plan.generate`` v1 at the local midnight ``lookahead`` days before the next
period. Lock order: the plan row FOR UPDATE, then the receivables it writes; the unique
(plan, occurrence) index is the backstop. Periods that fall while a plan is paused are not
billed on resume; a plan never bills a period before its creation day.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.communications.contracts.communication_preferences import (
    CommunicationPreferences,
)
from request_engine.modules.communications.contracts.notification_programs import (
    NotificationScheduler,
)
from request_engine.modules.receivables.adapters.db.customer_resolution import (
    normalized_reference,
    resolve_customer,
)
from request_engine.modules.receivables.adapters.db.receivable_state import (
    read_policy_state,
    replan,
)
from request_engine.modules.receivables.application.commands import CustomerReference
from request_engine.modules.receivables.application.errors import (
    PlanNotFound,
    PlanRevisionConflict,
    PlanScheduleImmutable,
    PlanStateConflict,
    ReceivablePartyNotFound,
)
from request_engine.modules.receivables.application.plans import (
    CreatePlanCommand,
    PlanStatus,
    PlanTransition,
    ReceivablePlan,
    TransitionPlanCommand,
    UpsertPlanCommand,
    UpsertPlanResult,
)
from request_engine.modules.receivables.domain.recurrence import (
    RecurrenceInvalid,
    occurrences,
    occurrences_between,
    parse_recurrence,
)
from request_engine.modules.receivables.domain.reminders import (
    Resolution,
    validate_amount,
    validate_concept,
    validate_currency,
    validate_external_ref,
    validate_payment_url,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import (
    SessionFactory,
    actor_transaction,
    tenant_transaction,
)
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.scheduling.postgres import ScheduledActionLease
from request_engine.platform.scheduling.store import lock_action_claim, schedule_action
from request_engine.platform.security.context import ActorContext
from request_engine.platform.worker.runtime import LeaseLostWorkError, PermanentWorkError

GENERATION_LOOKAHEAD_DAYS = 45
PLAN_GENERATE_ACTION = "plan.generate"
PLAN_GENERATE_ACTION_VERSION = 1
MAX_PLAN_EXTERNAL_REF = 101

_PLAN_COLUMNS = """
    rp.id, rp.external_ref, rp.party_id, p.display_name AS party_display_name,
    rp.resolution, rp.amount, rp.currency, rp.concept, rp.payment_url, rp.rrule,
    rp.start_date, rp.status, rp.generated_through, rp.revision, rp.created_at,
    rp.updated_at, rp.source_principal_id, rp.customer_reference, rp.content_fingerprint
"""
_PLAN_FROM = """
    FROM request_engine.receivable_plans rp
    LEFT JOIN request_engine.parties p
      ON p.organization_id = rp.organization_id AND p.id = rp.party_id
"""


def _fingerprint(values: Mapping[str, object]) -> str:
    canonical = json.dumps(values, default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def plan_from_row(row: RowMapping | dict[str, Any]) -> ReceivablePlan:
    start = cast(date, row["start_date"])
    through = cast(date | None, row["generated_through"])
    status = PlanStatus(str(row["status"]))
    next_day = None
    if status in (PlanStatus.ACTIVE, PlanStatus.PAUSED):
        next_day = _next_occurrence(str(row["rrule"]), start, through)
    return ReceivablePlan(
        plan_id=cast(UUID, row["id"]),
        external_ref=cast(str | None, row["external_ref"]),
        party_id=cast(UUID | None, row["party_id"]),
        party_display_name=cast(str | None, row["party_display_name"]),
        resolution=Resolution(str(row["resolution"])),
        amount=cast(Decimal, row["amount"]),
        currency=str(row["currency"]),
        concept=str(row["concept"]),
        payment_url=cast(str | None, row["payment_url"]),
        rrule=str(row["rrule"]),
        start_date=start,
        status=status,
        generated_through=through,
        next_occurrence=next_day,
        revision=int(row["revision"]),
        created_at=cast(datetime, row["created_at"]),
        updated_at=cast(datetime, row["updated_at"]),
    )


def _next_occurrence(rrule: str, start: date, through: date | None) -> date | None:
    rule = parse_recurrence(rrule)
    for _, day in occurrences(rule, start):
        if through is None or day > through:
            return day
    return None


class PostgresReceivablePlans:
    def __init__(
        self,
        session_factory: SessionFactory,
        scheduler: NotificationScheduler,
        preferences: CommunicationPreferences,
        *,
        lookahead_days: int = GENERATION_LOOKAHEAD_DAYS,
    ) -> None:
        self._session_factory = session_factory
        self._scheduler = scheduler
        self._preferences = preferences
        self._lookahead = timedelta(days=lookahead_days)

    # --- staff -----------------------------------------------------------------------

    async def create(self, actor: ActorContext, command: CreatePlanCommand) -> ReceivablePlan:
        org = actor.organization_id
        values = _validated(
            command.amount, command.currency, command.concept, command.rrule, command.start_date
        )
        scope = "receivables.plan_create"
        fingerprint = command_fingerprint(
            scope,
            {
                "party_id": str(command.party_id),
                **{key: str(value) for key, value in values.items()},
                "payment_url": command.payment_url,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=scope,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return await self._view(session, org, UUID(str(replay["plan_id"])))
            exists = (
                await session.execute(
                    text(
                        "SELECT EXISTS(SELECT 1 FROM request_engine.parties "
                        "WHERE organization_id = :org AND id = :party AND active)"
                    ),
                    {"org": org, "party": command.party_id},
                )
            ).scalar_one()
            if not exists:
                raise ReceivablePartyNotFound(command.party_id)
            today = await _local_today(session, org)
            if command.start_date < today:
                raise RecurrenceInvalid("start_date must not be before today")
            policy = await read_policy_state(session, org)
            payment_url = validate_payment_url(
                command.payment_url, policy.policy.allowed_payment_domains
            )
            reference = {"party_id": str(command.party_id)}
            plan_id = await _insert_plan(
                session,
                org=org,
                external_ref=None,
                principal=actor.principal_id,
                party_id=command.party_id,
                resolution=Resolution.PARTY_ID,
                reference=reference,
                values=values,
                payment_url=payment_url,
                status=PlanStatus.ACTIVE,
            )
            await self._generate(session, org, plan_id)
            await append_audit(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                command_name="receivables.plan_create",
                aggregate_kind="ReceivablePlan",
                aggregate_id=plan_id,
                idempotency_id=idempotency_id,
                details={"rrule": values["rrule"], "start_date": str(values["start_date"])},
            )
            await complete_idempotency(session, idempotency_id, {"plan_id": str(plan_id)})
            return await self._view(session, org, plan_id)

    async def transition(
        self, actor: ActorContext, command: TransitionPlanCommand
    ) -> ReceivablePlan:
        org = actor.organization_id
        scope = f"receivables.plan_{command.transition.value}"
        fingerprint = command_fingerprint(
            scope,
            {
                "plan_id": str(command.plan_id),
                "expected_revision": command.expected_revision,
                "cancel_pending": command.cancel_pending,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=scope,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                return await self._view(session, org, command.plan_id)
            row = await _lock_plan(session, org, command.plan_id)
            if row is None:
                raise PlanNotFound(command.plan_id)
            if int(row["revision"]) != command.expected_revision:
                raise PlanRevisionConflict(command.plan_id, int(row["revision"]))
            await self._apply_transition(
                session, org, row, command.transition, command.cancel_pending, actor.principal_id
            )
            await append_audit(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                command_name=scope,
                aggregate_kind="ReceivablePlan",
                aggregate_id=command.plan_id,
                idempotency_id=idempotency_id,
                details={"cancel_pending": command.cancel_pending},
            )
            await complete_idempotency(session, idempotency_id, {"plan_id": str(command.plan_id)})
            return await self._view(session, org, command.plan_id)

    # --- integration -----------------------------------------------------------------

    async def upsert(self, actor: ActorContext, command: UpsertPlanCommand) -> UpsertPlanResult:
        org = actor.organization_id
        external_ref = validate_external_ref(command.external_ref)
        if len(external_ref) > MAX_PLAN_EXTERNAL_REF:
            raise RecurrenceInvalid("a plan external_ref has at most 101 characters")
        values = _validated(
            command.amount, command.currency, command.concept, command.rrule, command.start_date
        )
        reference = normalized_reference(command.customer)
        scope = "receivables.plan_ingest"
        fingerprint = command_fingerprint(
            scope,
            {
                "external_ref": external_ref,
                "customer": reference,
                **{key: str(value) for key, value in values.items()},
                "payment_url": command.payment_url,
                "status": command.status.value,
            },
        )
        async with actor_transaction(self._session_factory, actor) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=org,
                principal_id=actor.principal_id,
                capability=scope,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
            )
            if replay is not None:
                plan = await self._view(session, org, UUID(str(replay["plan_id"])))
                return UpsertPlanResult(plan, created=False, changed=False)
            policy = await read_policy_state(session, org)
            payment_url = validate_payment_url(
                command.payment_url, policy.policy.allowed_payment_domains
            )
            party_id, resolution = await resolve_customer(session, org, reference)
            current = await _lock_plan(session, org, external_ref=external_ref)
            created = changed = False
            if current is None:
                if command.status not in (PlanStatus.ACTIVE, PlanStatus.PAUSED):
                    raise PlanStateConflict(None, command.status.value)
                today = await _local_today(session, org)
                if cast(date, values["start_date"]) < today:
                    raise RecurrenceInvalid("start_date must not be before today")
                plan_id = await _insert_plan(
                    session,
                    org=org,
                    external_ref=external_ref,
                    principal=actor.principal_id,
                    party_id=party_id,
                    resolution=resolution,
                    reference=reference,
                    values=values,
                    payment_url=payment_url,
                    status=command.status,
                )
                created = changed = True
                await self._generate(session, org, plan_id)
            else:
                plan_id = cast(UUID, current["id"])
                if (
                    str(current["rrule"]) != values["rrule"]
                    or current["start_date"] != values["start_date"]
                ):
                    raise PlanScheduleImmutable(plan_id)
                content = _content(reference, values, payment_url, party_id, resolution)
                if current["content_fingerprint"] != _fingerprint(content):
                    changed = True
                    await session.execute(
                        text(
                            """
                            UPDATE request_engine.receivable_plans
                               SET party_id = :party, resolution = :resolution,
                                   customer_reference = CAST(:reference AS jsonb),
                                   amount = :amount, currency = :currency,
                                   concept = :concept, payment_url = :payment_url,
                                   content_fingerprint = :fingerprint,
                                   revision = revision + 1, updated_at = clock_timestamp()
                             WHERE organization_id = :org AND id = :id
                            """
                        ),
                        {
                            "party": party_id,
                            "resolution": resolution.value,
                            "reference": json.dumps(reference, sort_keys=True),
                            "amount": values["amount"],
                            "currency": values["currency"],
                            "concept": values["concept"],
                            "payment_url": payment_url,
                            "fingerprint": _fingerprint(content),
                            "org": org,
                            "id": plan_id,
                        },
                    )
                status = PlanStatus(str(current["status"]))
                target = _transition_to(status, command.status)
                if target is not None:
                    changed = True
                    row = await _lock_plan(session, org, plan_id)
                    assert row is not None
                    await self._apply_transition(
                        session, org, row, target, False, actor.principal_id
                    )
            if changed:
                await append_audit(
                    session,
                    organization_id=org,
                    principal_id=actor.principal_id,
                    command_name="receivables.plan_upsert",
                    aggregate_kind="ReceivablePlan",
                    aggregate_id=plan_id,
                    idempotency_id=idempotency_id,
                    details={"external_ref": external_ref, "created": created},
                )
            await complete_idempotency(session, idempotency_id, {"plan_id": str(plan_id)})
            plan = await self._view(session, org, plan_id)
            return UpsertPlanResult(plan, created=created, changed=changed)

    # --- reads -----------------------------------------------------------------------

    async def list_plans(
        self,
        actor: ActorContext,
        *,
        party_id: UUID | None,
        status: PlanStatus | None,
        limit: int,
    ) -> tuple[ReceivablePlan, ...]:
        async with actor_transaction(self._session_factory, actor) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            f"SELECT {_PLAN_COLUMNS} {_PLAN_FROM} "
                            "WHERE rp.organization_id = :org "
                            "AND (CAST(:party AS uuid) IS NULL OR rp.party_id = :party) "
                            "AND (CAST(:status AS text) IS NULL OR rp.status = :status) "
                            "ORDER BY rp.created_at, rp.id LIMIT :limit"
                        ),
                        {
                            "org": actor.organization_id,
                            "party": party_id,
                            "status": status.value if status is not None else None,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        return tuple(plan_from_row(row) for row in rows)

    async def read_plan(self, actor: ActorContext, plan_id: UUID) -> ReceivablePlan:
        async with actor_transaction(self._session_factory, actor) as session:
            return await self._view(session, actor.organization_id, plan_id)

    # --- worker ----------------------------------------------------------------------

    async def handle(self, lease: ScheduledActionLease) -> None:
        """ScheduledAction ``receivables/plan.generate`` v1, payload ``{plan_id}``."""

        if (
            lease.owner_module != "receivables"
            or lease.action_type != PLAN_GENERATE_ACTION
            or lease.action_version != PLAN_GENERATE_ACTION_VERSION
        ):
            raise PermanentWorkError("unsupported_plan_generation_action")
        try:
            plan_id = UUID(str(lease.payload.get("plan_id")))
        except ValueError as exc:
            raise PermanentWorkError("plan_generation_payload_invalid") from exc
        org = lease.organization_id
        async with tenant_transaction(self._session_factory, org) as session:
            if not await lock_action_claim(
                session, action_id=lease.id, claim_token=lease.claim_token
            ):
                raise LeaseLostWorkError("plan_generation_fence_lost")
            await self._generate(session, org, plan_id)

    # --- internals -------------------------------------------------------------------

    async def _apply_transition(
        self,
        session: AsyncSession,
        org: UUID,
        row: RowMapping,
        transition: PlanTransition,
        cancel_pending: bool,
        principal: UUID,
    ) -> None:
        plan_id = cast(UUID, row["id"])
        status = PlanStatus(str(row["status"]))
        allowed = {
            PlanTransition.PAUSE: (PlanStatus.ACTIVE,),
            PlanTransition.RESUME: (PlanStatus.PAUSED,),
            PlanTransition.CANCEL: (PlanStatus.ACTIVE, PlanStatus.PAUSED, PlanStatus.COMPLETED),
        }[transition]
        if status not in allowed:
            raise PlanStateConflict(plan_id, status.value)
        target = {
            PlanTransition.PAUSE: PlanStatus.PAUSED,
            PlanTransition.RESUME: PlanStatus.ACTIVE,
            PlanTransition.CANCEL: PlanStatus.CANCELLED,
        }[transition]
        await session.execute(
            text(
                "UPDATE request_engine.receivable_plans SET status = :status, "
                "revision = revision + 1, updated_at = clock_timestamp() "
                "WHERE organization_id = :org AND id = :id"
            ),
            {"status": target.value, "org": org, "id": plan_id},
        )
        await _cancel_generation(session, org, plan_id)
        if transition is PlanTransition.RESUME:
            # Periods that fell while paused are not billed.
            today = await _local_today(session, org)
            await session.execute(
                text(
                    "UPDATE request_engine.receivable_plans SET generated_through = "
                    "GREATEST(COALESCE(generated_through, :yesterday), :yesterday) "
                    "WHERE organization_id = :org AND id = :id AND start_date <= :yesterday"
                ),
                {"yesterday": today - timedelta(days=1), "org": org, "id": plan_id},
            )
            await self._generate(session, org, plan_id)
        if transition is PlanTransition.CANCEL and cancel_pending:
            await self._cancel_pending_receivables(session, org, plan_id, principal)

    async def _cancel_pending_receivables(
        self, session: AsyncSession, org: UUID, plan_id: UUID, principal: UUID
    ) -> None:
        ids = [
            cast(UUID, row[0])
            for row in (
                await session.execute(
                    text(
                        "SELECT id FROM request_engine.receivables WHERE organization_id = :org "
                        "AND plan_id = :plan AND status = 'pending' ORDER BY id FOR UPDATE"
                    ),
                    {"org": org, "plan": plan_id},
                )
            ).all()
        ]
        policy = await read_policy_state(session, org)
        for receivable_id in ids:
            await session.execute(
                text(
                    """
                    UPDATE request_engine.receivables
                       SET status = 'cancelled', status_source = 'staff',
                           settled_at = clock_timestamp(), settled_by_principal_id = :actor,
                           revision = revision + 1, updated_at = clock_timestamp()
                     WHERE organization_id = :org AND id = :id
                    """
                ),
                {"actor": principal, "org": org, "id": receivable_id},
            )
            current = await _lock_receivable(session, org, receivable_id)
            await replan(
                session,
                organization_id=org,
                receivable=current,
                policy=policy,
                scheduler=self._scheduler,
                preferences=self._preferences,
            )

    async def _generate(self, session: AsyncSession, org: UUID, plan_id: UUID) -> None:
        """Write the receivables of every period due within the look-ahead; schedule the
        next generation; complete the plan when its rule is exhausted."""

        row = await _lock_plan(session, org, plan_id)
        if row is None or row["status"] != PlanStatus.ACTIVE.value:
            return
        rule = parse_recurrence(str(row["rrule"]))
        start = cast(date, row["start_date"])
        through = cast(date | None, row["generated_through"])
        policy = await read_policy_state(session, org)
        today = await _local_today(session, org)
        first = max(start, through + timedelta(days=1)) if through is not None else start
        last = today + self._lookahead
        for _, day in occurrences_between(rule, start, first=first, last=last):
            await self._write_period(session, org, row, day, policy)
            through = day
        if through is not None:
            await session.execute(
                text(
                    "UPDATE request_engine.receivable_plans SET generated_through = :through, "
                    "updated_at = clock_timestamp() WHERE organization_id = :org AND id = :id"
                ),
                {"through": through, "org": org, "id": plan_id},
            )
        upcoming = _next_occurrence(str(row["rrule"]), start, through)
        if upcoming is None:
            await session.execute(
                text(
                    "UPDATE request_engine.receivable_plans SET status = 'completed', "
                    "revision = revision + 1, updated_at = clock_timestamp() "
                    "WHERE organization_id = :org AND id = :id AND status = 'active'"
                ),
                {"org": org, "id": plan_id},
            )
            return
        zone = ZoneInfo(policy.effective_timezone)
        at = datetime.combine(upcoming - self._lookahead, time(0), tzinfo=zone).astimezone(UTC)
        db_now = cast(
            datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        )
        await schedule_action(
            session,
            organization_id=org,
            owner_module="receivables",
            action_type=PLAN_GENERATE_ACTION,
            action_version=PLAN_GENERATE_ACTION_VERSION,
            subject_kind="ReceivablePlan",
            subject_id=plan_id,
            dedupe_key=(
                f"receivables:plan-generate:{plan_id}:{upcoming.isoformat()}:"
                f"{int(row['revision'])}:v1"
            ),
            execute_at=max(at, db_now),
            payload={"plan_id": str(plan_id)},
        )

    async def _write_period(
        self, session: AsyncSession, org: UUID, plan: RowMapping, day: date, policy: Any
    ) -> None:
        plan_id = cast(UUID, plan["id"])
        external_ref = f"plan:{plan_id}:{day.strftime('%Y%m%d')}"
        content = {
            "plan_id": str(plan_id),
            "plan_occurrence": day.isoformat(),
            "amount": str(plan["amount"]),
            "currency": plan["currency"],
            "concept": plan["concept"],
            "due_date": day.isoformat(),
        }
        inserted = (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.receivables (
                        organization_id, external_ref, source_principal_id, party_id,
                        resolution, customer_reference, amount, currency, concept, due_date,
                        status, status_source, payment_url, content_fingerprint,
                        plan_id, plan_occurrence
                    ) VALUES (
                        :org, :external_ref, :source, :party, :resolution,
                        CAST(:reference AS jsonb), :amount, :currency, :concept, :due,
                        'pending', :status_source, :payment_url, :fingerprint, :plan, :due
                    )
                    ON CONFLICT DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "org": org,
                    "external_ref": external_ref,
                    "source": plan["source_principal_id"],
                    "party": plan["party_id"],
                    "resolution": plan["resolution"],
                    "reference": json.dumps(plan["customer_reference"], sort_keys=True),
                    "amount": plan["amount"],
                    "currency": plan["currency"],
                    "concept": plan["concept"],
                    "due": day,
                    "status_source": "integration" if plan["external_ref"] else "staff",
                    "payment_url": plan["payment_url"],
                    "fingerprint": _fingerprint(content),
                    "plan": plan_id,
                },
            )
        ).scalar_one_or_none()
        if inserted is None:
            return  # this period already exists: generation is idempotent
        current = await _lock_receivable(session, org, cast(UUID, inserted))
        await replan(
            session,
            organization_id=org,
            receivable=current,
            policy=policy,
            scheduler=self._scheduler,
            preferences=self._preferences,
        )

    async def _view(self, session: AsyncSession, org: UUID, plan_id: UUID) -> ReceivablePlan:
        row = (
            (
                await session.execute(
                    text(
                        f"SELECT {_PLAN_COLUMNS} {_PLAN_FROM} "
                        "WHERE rp.organization_id = :org AND rp.id = :id"
                    ),
                    {"org": org, "id": plan_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise PlanNotFound(plan_id)
        return plan_from_row(row)


def _validated(
    amount: Decimal, currency: str, concept: str, rrule: str, start_date: date
) -> dict[str, object]:
    rule = parse_recurrence(rrule)
    if not any(True for _ in occurrences(rule, start_date)):
        raise RecurrenceInvalid("the rule produces no period from start_date")
    return {
        "amount": validate_amount(amount),
        "currency": validate_currency(currency),
        "concept": validate_concept(concept),
        "rrule": rule.canonical(),
        "start_date": start_date,
    }


def _content(
    reference: dict[str, str],
    values: dict[str, object],
    payment_url: str | None,
    party_id: UUID | None,
    resolution: Resolution,
) -> dict[str, object]:
    return {
        "customer": reference,
        "amount": str(values["amount"]),
        "currency": values["currency"],
        "concept": values["concept"],
        "payment_url": payment_url,
        "party_id": str(party_id) if party_id else None,
        "resolution": resolution.value,
    }


async def _insert_plan(
    session: AsyncSession,
    *,
    org: UUID,
    external_ref: str | None,
    principal: UUID,
    party_id: UUID | None,
    resolution: Resolution,
    reference: dict[str, str],
    values: dict[str, object],
    payment_url: str | None,
    status: PlanStatus,
) -> UUID:
    content = _content(reference, values, payment_url, party_id, resolution)
    return cast(
        UUID,
        (
            await session.execute(
                text(
                    """
                    INSERT INTO request_engine.receivable_plans (
                        organization_id, external_ref, source_principal_id, party_id,
                        resolution, customer_reference, amount, currency, concept,
                        payment_url, rrule, start_date, status, content_fingerprint
                    ) VALUES (
                        :org, :external_ref, :principal, :party, :resolution,
                        CAST(:reference AS jsonb), :amount, :currency, :concept,
                        :payment_url, :rrule, :start_date, :status, :fingerprint
                    ) RETURNING id
                    """
                ),
                {
                    "org": org,
                    "external_ref": external_ref,
                    "principal": principal,
                    "party": party_id,
                    "resolution": resolution.value,
                    "reference": json.dumps(reference, sort_keys=True),
                    "amount": values["amount"],
                    "currency": values["currency"],
                    "concept": values["concept"],
                    "payment_url": payment_url,
                    "rrule": values["rrule"],
                    "start_date": values["start_date"],
                    "status": status.value,
                    "fingerprint": _fingerprint(content),
                },
            )
        ).scalar_one(),
    )


async def _lock_plan(
    session: AsyncSession,
    org: UUID,
    plan_id: UUID | None = None,
    *,
    external_ref: str | None = None,
) -> RowMapping | None:
    column, value = ("id", plan_id) if plan_id is not None else ("external_ref", external_ref)
    return (
        (
            await session.execute(
                text(
                    f"SELECT {_PLAN_COLUMNS} {_PLAN_FROM} "
                    f"WHERE rp.organization_id = :org AND rp.{column} = :value FOR UPDATE OF rp"
                ),
                {"org": org, "value": value},
            )
        )
        .mappings()
        .first()
    )


async def _lock_receivable(session: AsyncSession, org: UUID, receivable_id: UUID) -> dict[str, Any]:
    row = (
        (
            await session.execute(
                text(
                    "SELECT id, revision, status, party_id, due_date, resolution, "
                    "content_fingerprint FROM request_engine.receivables "
                    "WHERE organization_id = :org AND id = :id FOR UPDATE"
                ),
                {"org": org, "id": receivable_id},
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _cancel_generation(session: AsyncSession, org: UUID, plan_id: UUID) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.scheduled_actions
               SET status = 'cancelled', updated_at = clock_timestamp()
             WHERE organization_id = :org AND owner_module = 'receivables'
               AND subject_kind = 'ReceivablePlan' AND subject_id = :plan
               AND status = 'pending'
            """
        ),
        {"org": org, "plan": plan_id},
    )


async def _local_today(session: AsyncSession, org: UUID) -> date:
    policy = await read_policy_state(session, org)
    return cast(
        date,
        (
            await session.execute(
                text("SELECT (clock_timestamp() AT TIME ZONE :tz)::date"),
                {"tz": policy.effective_timezone},
            )
        ).scalar_one(),
    )


def _transition_to(current: PlanStatus, wanted: PlanStatus) -> PlanTransition | None:
    if current is wanted or current in (PlanStatus.CANCELLED, PlanStatus.COMPLETED):
        if current is not wanted and wanted is not PlanStatus.ACTIVE:
            raise PlanStateConflict(None, current.value)
        return None
    if wanted is PlanStatus.PAUSED:
        return PlanTransition.PAUSE
    if wanted is PlanStatus.ACTIVE:
        return PlanTransition.RESUME
    if wanted is PlanStatus.CANCELLED:
        return PlanTransition.CANCEL
    raise PlanStateConflict(None, wanted.value)


__all__ = [
    "GENERATION_LOOKAHEAD_DAYS",
    "PLAN_GENERATE_ACTION",
    "PLAN_GENERATE_ACTION_VERSION",
    "CustomerReference",
    "PostgresReceivablePlans",
]
