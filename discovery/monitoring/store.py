from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from discovery.database import (
    ChannelSnapshot,
    Database,
    MonitorAlert,
    MonitorAlertState,
    MonitorCycle,
    MonitorState,
    PatternHypothesis,
    PatternRun,
    TelegramProcessedUpdate,
)
from discovery.timeutils import to_utc, utc_now

MONITOR_STATE_ID = 1
_STATE_UPDATE_FIELDS = frozenset(
    column.name
    for column in MonitorState.__table__.columns
    if column.name != "id"
)


def _row_dict(row: object) -> dict[str, object]:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}  # type: ignore[attr-defined]


class MonitorStore:
    """Persistence for monitoring state, cycles, alert history and deduplication."""

    def __init__(
        self, database: Database, *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        self.db = database
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    # ------------------------------------------------------------------ state

    @staticmethod
    def _ensure_state(session, now: datetime) -> MonitorState:
        # INSERT OR IGNORE makes singleton creation safe when the monitor thread
        # and Telegram poller/other connections open the database concurrently.
        session.execute(
            sqlite_insert(MonitorState)
            .values(
                id=MONITOR_STATE_ID,
                monitoring_active=False,
                cycles_total=0,
                cycles_failed=0,
                consecutive_failures=0,
                alerts_sent_total=0,
                alerts_failed_total=0,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        state = session.get(MonitorState, MONITOR_STATE_ID)
        if state is None:  # pragma: no cover - defensive fallback
            state = MonitorState(
                id=MONITOR_STATE_ID,
                monitoring_active=False,
                cycles_total=0,
                cycles_failed=0,
                consecutive_failures=0,
                alerts_sent_total=0,
                alerts_failed_total=0,
                updated_at=now,
            )
            session.add(state)
            session.flush()
        return state

    def state_exists(self) -> bool:
        with self.db.session() as session:
            return session.get(MonitorState, MONITOR_STATE_ID) is not None

    def get_state(self) -> dict[str, object]:
        now = self._now()
        try:
            with self.db.session() as session:
                state = self._ensure_state(session, now)
                session.flush()
                return _row_dict(state)
        except IntegrityError:
            # Another connection created the singleton row concurrently.
            with self.db.session() as session:
                state = self._ensure_state(session, now)
                return _row_dict(state)

    def update_state(self, **fields: object) -> dict[str, object]:
        invalid = set(fields) - _STATE_UPDATE_FIELDS
        if invalid:
            raise ValueError(
                "Unsupported monitor state fields: " + ", ".join(sorted(invalid))
            )
        now = self._now()
        with self.db.session() as session:
            state = self._ensure_state(session, now)
            for name, value in fields.items():
                setattr(state, name, to_utc(value) if isinstance(value, datetime) else value)
            state.updated_at = now
            session.flush()
            return _row_dict(state)

    def set_active(
        self,
        active: bool,
        *,
        command: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = to_utc(at) if at is not None else self._now()
        fields: dict[str, object] = {
            "monitoring_active": bool(active),
            "updated_at": timestamp,
        }
        if not active:
            fields["next_cycle_at"] = None
        if command is not None:
            fields["last_command"] = command[:64]
            fields["last_command_at"] = timestamp
        return self.update_state(**fields)

    def set_next_cycle_at(self, value: datetime | None) -> None:
        self.update_state(next_cycle_at=value)

    def record_telegram_error(self, message: str, *, at: datetime | None = None) -> None:
        timestamp = to_utc(at) if at is not None else self._now()
        self.update_state(
            last_telegram_error=message[:2000],
            last_telegram_error_at=timestamp,
        )

    # ------------------------------------------------------ processed updates

    def claim_update(
        self,
        update_id: int,
        *,
        chat_id: int | None,
        command: str | None,
        processed_at: datetime | None = None,
    ) -> bool:
        timestamp = to_utc(processed_at) if processed_at is not None else self._now()
        with self.db.session() as session:
            result = session.execute(
                sqlite_insert(TelegramProcessedUpdate)
                .values(
                    update_id=int(update_id),
                    chat_id=chat_id,
                    command=command[:32] if command else None,
                    processed_at=timestamp,
                )
                .on_conflict_do_nothing(index_elements=["update_id"])
            )
            return bool(result.rowcount)

    def get_max_update_id(self) -> int | None:
        with self.db.session() as session:
            value = session.scalar(select(func.max(TelegramProcessedUpdate.update_id)))
        return int(value) if value is not None else None

    # ----------------------------------------------------------------- cycles

    def recover_stale_cycles(self, *, now: datetime | None = None) -> int:
        timestamp = to_utc(now) if now is not None else self._now()
        with self.db.session() as session:
            result = session.execute(
                update(MonitorCycle)
                .where(MonitorCycle.status == "running")
                .values(
                    status="interrupted",
                    finished_at=timestamp,
                    error="process restarted before the cycle finished",
                )
            )
            state = self._ensure_state(session, timestamp)
            if state.last_cycle_status == "running":
                state.last_cycle_status = "interrupted"
                state.last_cycle_finished_at = timestamp
                state.next_cycle_at = None
                state.updated_at = timestamp
            return int(result.rowcount or 0)

    def start_cycle(self, *, started_at: datetime | None = None, trigger: str = "scheduled") -> int:
        timestamp = to_utc(started_at) if started_at is not None else self._now()
        with self.db.session() as session:
            cycle = MonitorCycle(
                started_at=timestamp,
                status="running",
                trigger=trigger[:24],
                created_at=timestamp,
            )
            session.add(cycle)
            session.flush()
            state = self._ensure_state(session, timestamp)
            state.last_cycle_started_at = timestamp
            state.last_cycle_status = "running"
            state.next_cycle_at = None
            state.updated_at = timestamp
            return int(cycle.id)

    def finish_cycle(
        self,
        cycle_id: int,
        *,
        finished_at: datetime | None = None,
        status: str,
        as_of: datetime | None = None,
        videos_found: int = 0,
        videos_new: int = 0,
        videos_updated: int = 0,
        channels_processed: int = 0,
        alerts_created: int = 0,
        alerts_sent: int = 0,
        alerts_failed: int = 0,
        quota_exhausted: bool = False,
        youtube_errors: list[str] | None = None,
        telegram_errors: list[str] | None = None,
        summary: dict[str, object] | None = None,
        error: str | None = None,
        collection_succeeded: bool = False,
        next_cycle_at: datetime | None = None,
    ) -> dict[str, object]:
        timestamp = to_utc(finished_at) if finished_at is not None else self._now()
        with self.db.session() as session:
            cycle = session.get(MonitorCycle, int(cycle_id))
            if cycle is None:
                raise LookupError(f"Monitor cycle {cycle_id} does not exist")
            cycle.finished_at = timestamp
            cycle.status = status
            cycle.as_of = to_utc(as_of) if as_of is not None else None
            cycle.videos_found = int(videos_found)
            cycle.videos_new = int(videos_new)
            cycle.videos_updated = int(videos_updated)
            cycle.channels_processed = int(channels_processed)
            cycle.alerts_created = int(alerts_created)
            cycle.alerts_sent = int(alerts_sent)
            cycle.alerts_failed = int(alerts_failed)
            cycle.quota_exhausted = bool(quota_exhausted)
            cycle.youtube_errors = list(youtube_errors or [])
            cycle.telegram_errors = list(telegram_errors or [])
            cycle.summary = summary
            cycle.error = error

            state = self._ensure_state(session, timestamp)
            state.last_cycle_started_at = cycle.started_at
            state.last_cycle_finished_at = timestamp
            state.last_cycle_status = status
            state.last_error = error
            state.cycles_total = int(state.cycles_total or 0) + 1
            if status == "failed":
                state.cycles_failed = int(state.cycles_failed or 0) + 1
                state.consecutive_failures = int(state.consecutive_failures or 0) + 1
            else:
                state.consecutive_failures = 0
            state.alerts_sent_total = int(state.alerts_sent_total or 0) + int(alerts_sent)
            state.alerts_failed_total = int(state.alerts_failed_total or 0) + int(
                alerts_failed
            )
            if alerts_sent > 0:
                state.last_alert_at = timestamp
            if collection_succeeded:
                state.last_successful_collection_at = timestamp
            state.next_cycle_at = to_utc(next_cycle_at) if next_cycle_at else None
            state.updated_at = timestamp
            session.flush()
            return _row_dict(cycle)

    # ----------------------------------------------------------------- alerts

    @staticmethod
    def _alert_dict(row: MonitorAlert) -> dict[str, object]:
        return _row_dict(row)

    def get_alert_state(self, alert_key: str) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(MonitorAlertState, alert_key)
            return _row_dict(row) if row is not None else None

    def get_open_alert_deliveries(self, alert_key: str) -> list[dict[str, object]]:
        with self.db.session() as session:
            rows = session.scalars(
                select(MonitorAlert)
                .where(
                    MonitorAlert.alert_key == alert_key,
                    MonitorAlert.status == "pending",
                )
                .order_by(MonitorAlert.id.asc())
            ).all()
            return [self._alert_dict(row) for row in rows]

    def create_alert_event(
        self,
        *,
        alert_key: str,
        alert_type: str,
        entity_id: str,
        title: str | None,
        message_text: str,
        metrics: dict[str, object] | None,
        chat_ids: Iterable[int],
        now: datetime | None = None,
        cycle_id: int | None = None,
    ) -> dict[str, object]:
        timestamp = to_utc(now) if now is not None else self._now()
        chats = list(dict.fromkeys(int(item) for item in chat_ids))
        if not chats:
            raise ValueError("At least one Telegram chat ID is required")
        with self.db.session() as session:
            open_rows = session.scalars(
                select(MonitorAlert).where(
                    MonitorAlert.alert_key == alert_key,
                    MonitorAlert.status == "pending",
                )
            ).all()
            if open_rows:
                return {
                    "created": False,
                    "event_key": open_rows[0].event_key,
                    "deliveries": [self._alert_dict(row) for row in open_rows],
                }
            event_key = uuid.uuid4().hex
            deliveries: list[dict[str, object]] = []
            for chat_id in chats:
                row = MonitorAlert(
                    event_key=event_key,
                    alert_key=alert_key,
                    alert_type=alert_type,
                    entity_id=entity_id,
                    chat_id=chat_id,
                    title=title,
                    message_text=message_text,
                    metrics=metrics,
                    status="pending",
                    attempts=0,
                    cycle_id=cycle_id,
                    created_at=timestamp,
                )
                session.add(row)
                session.flush()
                deliveries.append(self._alert_dict(row))
            return {
                "created": True,
                "event_key": event_key,
                "deliveries": deliveries,
            }

    def list_due_alert_deliveries(
        self, *, now: datetime | None = None, limit: int = 50
    ) -> list[dict[str, object]]:
        timestamp = to_utc(now) if now is not None else self._now()
        with self.db.session() as session:
            rows = session.scalars(
                select(MonitorAlert)
                .where(
                    MonitorAlert.status == "pending",
                    (MonitorAlert.next_attempt_at.is_(None))
                    | (MonitorAlert.next_attempt_at <= timestamp),
                )
                .order_by(MonitorAlert.created_at.asc(), MonitorAlert.id.asc())
                .limit(int(limit))
            ).all()
            return [self._alert_dict(row) for row in rows]

    def mark_alert_sent(
        self,
        delivery_id: int,
        *,
        sent_at: datetime | None = None,
        message_id: object = None,
    ) -> dict[str, object]:
        timestamp = to_utc(sent_at) if sent_at is not None else self._now()
        with self.db.session() as session:
            row = session.get(MonitorAlert, int(delivery_id))
            if row is None:
                raise LookupError(f"Monitor alert delivery {delivery_id} does not exist")
            if row.status == "sent":
                return self._alert_dict(row)
            other_sent = session.scalar(
                select(func.count())
                .select_from(MonitorAlert)
                .where(
                    MonitorAlert.event_key == row.event_key,
                    MonitorAlert.status == "sent",
                    MonitorAlert.id != row.id,
                )
            )
            row.status = "sent"
            row.sent_at = timestamp
            row.last_attempt_at = timestamp
            row.next_attempt_at = None
            row.last_error = None
            if message_id is not None:
                row.telegram_message_id = str(message_id)[:64]
            if not other_sent:
                state = session.get(MonitorAlertState, row.alert_key)
                if state is None:
                    state = MonitorAlertState(
                        alert_key=row.alert_key,
                        alert_type=row.alert_type,
                        entity_id=row.entity_id,
                        last_sent_at=timestamp,
                        last_metrics=row.metrics,
                        total_sent=1,
                        updated_at=timestamp,
                    )
                    session.add(state)
                else:
                    previous = to_utc(state.last_sent_at)
                    if timestamp >= previous:
                        state.last_sent_at = timestamp
                        state.last_metrics = row.metrics
                    state.total_sent = int(state.total_sent or 0) + 1
                    state.updated_at = timestamp
                monitor_state = self._ensure_state(session, timestamp)
                monitor_state.last_alert_at = timestamp
                monitor_state.updated_at = timestamp
            session.flush()
            return self._alert_dict(row)

    def mark_alert_attempt_failed(
        self,
        delivery_id: int,
        *,
        error: str,
        failed_at: datetime | None = None,
        next_attempt_at: datetime | None,
    ) -> dict[str, object]:
        timestamp = to_utc(failed_at) if failed_at is not None else self._now()
        with self.db.session() as session:
            row = session.get(MonitorAlert, int(delivery_id))
            if row is None:
                raise LookupError(f"Monitor alert delivery {delivery_id} does not exist")
            row.attempts = int(row.attempts or 0) + 1
            row.last_attempt_at = timestamp
            row.next_attempt_at = (
                to_utc(next_attempt_at) if next_attempt_at is not None else None
            )
            row.last_error = error[:2000]
            session.flush()
            return self._alert_dict(row)

    def cancel_alert_delivery(
        self, delivery_id: int, *, reason: str, cancelled_at: datetime | None = None
    ) -> None:
        timestamp = to_utc(cancelled_at) if cancelled_at is not None else self._now()
        with self.db.session() as session:
            row = session.get(MonitorAlert, int(delivery_id))
            if row is None or row.status != "pending":
                return
            row.status = "cancelled"
            row.next_attempt_at = None
            row.last_attempt_at = timestamp
            row.last_error = reason[:2000]

    def list_recent_sent_alerts(self, *, limit: int = 5) -> list[dict[str, object]]:
        with self.db.session() as session:
            rows = session.scalars(
                select(MonitorAlert)
                .where(MonitorAlert.status == "sent")
                .order_by(MonitorAlert.sent_at.desc(), MonitorAlert.id.desc())
            ).all()
            result: list[dict[str, object]] = []
            seen_events: set[str] = set()
            for row in rows:
                if row.event_key in seen_events:
                    continue
                seen_events.add(row.event_key)
                result.append(self._alert_dict(row))
                if len(result) >= int(limit):
                    break
            return result

    def count_pending_alerts(self) -> dict[str, int]:
        with self.db.session() as session:
            deliveries = session.scalar(
                select(func.count())
                .select_from(MonitorAlert)
                .where(MonitorAlert.status == "pending")
            ) or 0
            events = session.scalar(
                select(func.count(func.distinct(MonitorAlert.event_key)))
                .where(MonitorAlert.status == "pending")
            ) or 0
        return {"deliveries": int(deliveries), "events": int(events)}

    def get_stats(self) -> dict[str, object]:
        with self.db.session() as session:
            state = self._ensure_state(session, self._now())
            state_dict = _row_dict(state)
            total_cycles = int(
                session.scalar(select(func.count()).select_from(MonitorCycle)) or 0
            )
            failed_cycles = int(
                session.scalar(
                    select(func.count())
                    .select_from(MonitorCycle)
                    .where(MonitorCycle.status == "failed")
                )
                or 0
            )
            totals = session.execute(
                select(
                    func.coalesce(func.sum(MonitorCycle.videos_found), 0),
                    func.coalesce(func.sum(MonitorCycle.videos_new), 0),
                    func.coalesce(func.sum(MonitorCycle.videos_updated), 0),
                    func.coalesce(func.sum(MonitorCycle.alerts_created), 0),
                    func.coalesce(func.sum(MonitorCycle.alerts_sent), 0),
                    func.coalesce(func.sum(MonitorCycle.alerts_failed), 0),
                )
            ).one()
            sent_events = int(
                session.scalar(
                    select(func.count(func.distinct(MonitorAlert.event_key))).where(
                        MonitorAlert.status == "sent"
                    )
                )
                or 0
            )
            pending_deliveries = int(
                session.scalar(
                    select(func.count())
                    .select_from(MonitorAlert)
                    .where(MonitorAlert.status == "pending")
                )
                or 0
            )
        state_dict.update(
            {
                "cycles_total": total_cycles,
                "cycles_failed": failed_cycles,
                "videos_found_total": int(totals[0] or 0),
                "videos_new_total": int(totals[1] or 0),
                "videos_updated_total": int(totals[2] or 0),
                "alerts_created_total": int(totals[3] or 0),
                "alerts_sent_total": int(totals[4] or 0),
                "alerts_failed_total": int(totals[5] or 0),
                "alerts_sent_events_total": sent_events,
                "alerts_pending_deliveries": pending_deliveries,
            }
        )
        return state_dict

    # ------------------------------------------------------ common denominator

    def get_common_denominator(self, *, limit: int = 2) -> dict[str, object] | None:
        """Return confirmed cross-video pattern associations from Stage 8.3.

        Only hypotheses from the latest completed pattern run with status
        ``supported`` and at least two supporting videos/channels are shown.
        """

        safe_limit = max(1, min(5, int(limit)))
        with self.db.session() as session:
            run = session.scalars(
                select(PatternRun)
                .where(PatternRun.status == "completed")
                .order_by(PatternRun.id.desc())
                .limit(1)
            ).first()
            if run is None:
                return None
            rows = session.scalars(
                select(PatternHypothesis)
                .where(PatternHypothesis.pattern_run_id == int(run.id))
                .order_by(
                    PatternHypothesis.version.desc(),
                    PatternHypothesis.id.desc(),
                )
            ).all()

        seen: set[str] = set()
        eligible: list[dict[str, object]] = []
        for row in rows:
            key = str(row.hypothesis_key or "")
            if not key or key in seen:
                continue
            seen.add(key)
            if row.status != "supported":
                continue
            association = row.association if isinstance(row.association, Mapping) else {}
            direction = str(association.get("direction") or "")
            if direction not in {"positive", "negative"}:
                continue
            supporting_videos = int(row.supporting_videos or 0)
            supporting_channels = int(row.supporting_channels or 0)
            if supporting_videos < 2 or supporting_channels < 2:
                continue
            observed = row.observed_facts if isinstance(row.observed_facts, Mapping) else {}
            definition = row.definition if isinstance(row.definition, Mapping) else {}
            feature_name = observed.get("feature_name") or definition.get("feature_name")
            category_value = (
                definition.get("phash_value")
                or definition.get("category_value")
            )
            if not isinstance(feature_name, str) or not feature_name:
                continue
            eligible.append(
                {
                    "feature_name": feature_name,
                    "category_value": category_value,
                    "direction": direction,
                    "supporting_videos": supporting_videos,
                    "supporting_channels": supporting_channels,
                    "niche_count": int(getattr(row, "niche_count", 0) or 0),
                    "language_count": int(getattr(row, "language_count", 0) or 0),
                    "is_cross_niche": bool(getattr(row, "is_cross_niche", False)),
                    "status": str(row.status),
                    "evidence_tier": str(
                        getattr(row, "evidence_tier", None) or "confirmed_association"
                    ),
                    "validation_status": str(row.validation_status or ""),
                    "control_videos": int(row.control_videos or 0),
                    "control_channels": int(row.control_channels or 0),
                    "evidence_confidence": row.evidence_confidence,
                    "association_strength": row.association_strength,
                    "adjusted_p_value": association.get("adjusted_p_value"),
                    "holdout_confirmed": association.get("holdout_confirmed"),
                    "description": row.description,
                    "hypothesis_key": key,
                }
            )

        status_rank = {"supported": 0, "emerging": 1}
        eligible.sort(
            key=lambda item: (
                0 if item.get("is_cross_niche") else 1,
                status_rank.get(str(item.get("status")), 9),
                -float(item.get("evidence_confidence") or 0.0),
                -float(item.get("association_strength") or 0.0),
                -int(item.get("supporting_channels") or 0),
                str(item.get("hypothesis_key") or ""),
            )
        )
        patterns = eligible[:safe_limit]
        if not patterns:
            return None
        digest_payload = {
            "run_id": int(run.id),
            "patterns": [
                (
                    item["feature_name"],
                    item["category_value"],
                    item["direction"],
                    item["supporting_videos"],
                    item["supporting_channels"],
                    item["niche_count"],
                )
                for item in patterns
            ],
        }
        digest = hashlib.sha256(
            repr(digest_payload).encode("utf-8")
        ).hexdigest()
        return {
            "run_id": int(run.id),
            "digest": digest,
            "patterns": [
                {
                    "feature_name": item["feature_name"],
                    "category_value": item["category_value"],
                    "direction": item["direction"],
                    "supporting_videos": item["supporting_videos"],
                    "supporting_channels": item["supporting_channels"],
                    "niche_count": item["niche_count"],
                    "language_count": item["language_count"],
                    "is_cross_niche": item["is_cross_niche"],
                    "status": item["status"],
                    "evidence_tier": item["evidence_tier"],
                    "validation_status": item["validation_status"],
                    "control_videos": item["control_videos"],
                    "control_channels": item["control_channels"],
                    "adjusted_p_value": item["adjusted_p_value"],
                    "description": item["description"],
                }
                for item in patterns
            ],
        }

    # ----------------------------------------------------------- channel data

    def get_latest_channel_subscribers(
        self, channel_ids: Iterable[str], *, as_of: datetime
    ) -> dict[str, int | None]:
        ids = sorted({str(item) for item in channel_ids if item})
        if not ids:
            return {}
        cutoff = to_utc(as_of)
        result: dict[str, int | None] = {}
        with self.db.session() as session:
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                rows = session.execute(
                    select(
                        ChannelSnapshot.channel_id,
                        ChannelSnapshot.subscriber_count,
                        ChannelSnapshot.captured_at,
                        ChannelSnapshot.id,
                    )
                    .where(
                        ChannelSnapshot.channel_id.in_(batch),
                        ChannelSnapshot.captured_at <= cutoff,
                    )
                    .order_by(
                        ChannelSnapshot.channel_id.asc(),
                        ChannelSnapshot.captured_at.asc(),
                        ChannelSnapshot.id.asc(),
                    )
                ).all()
                for channel_id, subscribers, _captured_at, _snapshot_id in rows:
                    # Last row is the latest snapshot <= as_of; NULL stays unknown.
                    result[str(channel_id)] = (
                        int(subscribers) if subscribers is not None else None
                    )
        return result
