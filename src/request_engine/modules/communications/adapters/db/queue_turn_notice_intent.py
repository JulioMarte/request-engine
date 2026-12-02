"""Create queue turn notices as CommunicationTasks (design ``fila`` §3.4).

One tenant transaction per notice. A per-turn advisory lock serializes concurrent
evaluations (the outbox handler and the minute sweep can meet), so the dedupe and the
cap are exact:

* never twice: ``unless_sent`` and at most ``max_per_purpose`` per purpose (dedupe key
  ``queue-entry:{entry}:{purpose}:{n}:v1``; a replay finds the key and creates nothing);
  a request with a ``dedupe_token`` (``queue_hold_return``: the recall hold id) is told
  once per token instead (``queue-entry:{entry}:{purpose}:{token}:v1``);
* at most ``max_auto_per_turn`` automatic notices per turn (``queue_day_cancelled`` and,
  ADR 0030, ``queue_turn_day_before``, ``queue_session_delayed`` and
  ``queue_turn_released`` and ``queue_turn_no_show`` are told regardless and do not
  count);
* channels: an organization row for the purpose wins (``enabled = false`` creates
  nothing); otherwise WhatsApp only (a turn notice by email would arrive late and could
  undo Channels' rule of holding notices while a person has the chat), except a
  cancelled day, which uses every verified contact point.

Channels writes the text and holds the send while a person of the team has the chat or
the patient wrote in the last two minutes.
"""

from datetime import datetime, timedelta
from typing import cast

from sqlalchemy import text

from request_engine.modules.communications.adapters.db.organization_channel_policy_reader import (
    read_purpose_row,
)
from request_engine.modules.communications.adapters.db.task_store import (
    CommunicationTaskIntent,
    insert_or_reuse_communication_task,
    validate_recipient_and_contact_point,
)
from request_engine.modules.communications.application.errors import (
    CommunicationDedupeConflict,
    RecipientNotFound,
)
from request_engine.modules.communications.contracts.turn_notices import TurnNoticeRequest
from request_engine.modules.communications.domain.delivery_policy import (
    patient_transactional_channel_policy,
)
from request_engine.modules.communications.domain.errors import ChannelPurposeDisabled
from request_engine.modules.communications.domain.send_spreading import spread_later
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.scheduling.store import schedule_action

# Turn notices are urgent and personal: + [0, 30 s] keeps simultaneous ones apart.
TURN_NOTICE_SPREAD = timedelta(seconds=30)
DAY_CANCELLED = "queue_day_cancelled"
# ADR 0030: told regardless of the per-turn cap and never eating it (a turn's day-before
# question, an explicit delay or its release must not silence today's «es el próximo»).
OUTSIDE_CAP = frozenset(
    {
        DAY_CANCELLED,
        "queue_turn_day_before",
        "queue_session_delayed",
        "queue_turn_released",
        # Owner decision 2026-11-30: the same-day rebook offer after «no vino» (once).
        "queue_turn_no_show",
    }
)
# Every verified contact point: losing a turn must reach the patient (as a cancelled day).
ALL_CONTACTS = frozenset({DAY_CANCELLED, "queue_turn_released"})

_SENT = text(
    """
    SELECT purpose, count(*)
      FROM request_engine.communication_tasks
     WHERE organization_id = :organization_id
       AND source_kind = 'QueueEntry' AND source_id = :entry_id
       AND starts_with(purpose, 'queue_')
     GROUP BY purpose
    """
)


class PostgresQueueTurnNoticeIntent:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def create_turn_notice(self, request: TurnNoticeRequest) -> bool:
        async with tenant_transaction(self._session_factory, request.organization_id) as session:
            db_now = cast(
                datetime, (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            )
            if request.expires_at <= db_now:
                return False
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"queue-turn-notice:{request.queue_entry_id}"},
            )
            rows = await session.execute(
                _SENT,
                {"organization_id": request.organization_id, "entry_id": request.queue_entry_id},
            )
            sent = {str(purpose): int(count) for purpose, count in rows.all()}
            if request.unless_sent is not None and sent.get(request.unless_sent):
                return False
            already = sent.get(request.purpose, 0)
            if request.dedupe_token is None and already >= request.max_per_purpose:
                return False
            automatic = sum(count for purpose, count in sent.items() if purpose not in OUTSIDE_CAP)
            if request.counts_against_cap and automatic >= request.max_auto_per_turn:
                return False
            row = await read_purpose_row(
                session, organization_id=request.organization_id, purpose=request.purpose
            )
            if row is not None and row["enabled"] is not True:
                return False
            if row is not None or request.purpose in ALL_CONTACTS:
                channel_policy = patient_transactional_channel_policy()
            else:
                channel_policy: dict[str, object] = {"channels": ["whatsapp"]}
            try:
                await validate_recipient_and_contact_point(
                    session,
                    organization_id=request.organization_id,
                    recipient_party_id=request.recipient_party_id,
                    contact_point_id=None,
                )
                task, created = await insert_or_reuse_communication_task(
                    session,
                    CommunicationTaskIntent(
                        organization_id=request.organization_id,
                        recipient_party_id=request.recipient_party_id,
                        contact_point_id=None,
                        purpose=request.purpose,
                        source_kind="QueueEntry",
                        source_id=request.queue_entry_id,
                        channel_policy=channel_policy,
                        template_key=request.purpose,
                        template_version=1,
                        render_context=request.render_context,
                        dedupe_key=(
                            f"queue-entry:{request.queue_entry_id}:{request.purpose}:"
                            f"{request.dedupe_token or already + 1}:v1"
                        ),
                        not_before=None,
                        expires_at=request.expires_at,
                    ),
                )
            except (RecipientNotFound, CommunicationDedupeConflict, ChannelPurposeDisabled):
                return False
            if not created:
                return False
            await schedule_action(
                session,
                organization_id=request.organization_id,
                owner_module="communications",
                action_type="dispatch_task",
                action_version=1,
                subject_kind="CommunicationTask",
                subject_id=task.id,
                dedupe_key=f"communications:dispatch:{task.id}:v1",
                execute_at=spread_later(
                    db_now, task.id, TURN_NOTICE_SPREAD, deadlines=(request.expires_at,)
                ),
                payload={"communication_task_id": str(task.id)},
                max_attempts=8,
            )
            return True
