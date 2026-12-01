"""Notification transactional outbox and persistence service.

Owns enqueuing notification events in caller sessions, claiming due rows with SKIP LOCKED, and status transitions.
Must NOT commit caller transactions, make direct HTTP calls, or leak worker identities.
"""
import datetime
import logging
from typing import Dict, List, Optional

from sqlalchemy import delete, exists, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import (
    DASHBOARD_BASE_URL,
    NOTIFICATIONS_ENABLED,
    NOTIFY_LOG_RETENTION_DAYS,
    get_configured_channels,
)
from app.models.mine import Mine
from app.models.notification_log import NotificationLog
from app.models.notification_settings import NotificationSettings
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_notification_settings import UserNotificationSettings
from app.models.user_tunnel import UserTunnel
from app.security.roles import ROLE_MANAGER, SUPERIOR_ROLES
from app.services import clock
from app.services.notification_messages import build_message

logger = logging.getLogger(__name__)

__all__ = [
    "claim_due",
    "enqueue",
    "enqueue_for_hazard_event",
    "get_telegram_recipients",
    "mark_failed",
    "mark_retry",
    "mark_sent",
    "purge_old",
]


def get_telegram_recipients(
    db: Session,
    mine_id: int,
    tunnel_id: Optional[int] = None,
    *,
    level: Optional[int] = None,
    event_type: Optional[str] = None,
    event_id: Optional[int] = None,
) -> List[UserNotificationSettings]:
    """Resolves eligible per-user Telegram recipients for a mine event and logs each decision.

    Eligibility rules:
    - Inactive users are excluded.
    - Superiors: company managers and mine-assigned safety_officers/engineers are always eligible.
    - Workers (foreman/miner): must be assigned to the mine (`user_mines`).
      * Safety override: for Critical (`level >= 3`) or any SOS (`sos` / `sos_report`), ALL active
        mine-assigned workers with Telegram configured are notified regardless of tunnel assignment
        or node placement (`tunnel_id is None`).
      * For Watch (`1`) and Warning (`2`): if the worker has `user_tunnels` assignments in this
        mine, they are notified only when `tunnel_id` is in their assigned tunnels; if the worker
        has no tunnel assignments in this mine, they remain eligible across the mine.
    - Users without enabled, complete `UserNotificationSettings` are excluded (never crashes).
    - Emits one structured log line per candidate user without secrets or chat IDs.
    """
    mine = db.query(Mine).filter(Mine.id == mine_id).first()
    if not mine:
        logger.info(
            "Telegram recipient decision skipped: event_type=%s event_id=%s level=%s mine_id=%d reason=mine_not_found",
            event_type or "unspecified",
            event_id,
            level,
            mine_id,
        )
        return []

    candidates = (
        db.query(User)
        .filter(User.company_id == mine.company_id)
        .order_by(User.id.asc())
        .all()
    )

    mine_member_ids = {
        uid
        for (uid,) in db.query(UserMine.user_id)
        .filter(UserMine.mine_id == mine_id)
        .all()
    }

    tunnel_rows = (
        db.query(UserTunnel.user_id, UserTunnel.tunnel_id)
        .join(Tunnel, Tunnel.id == UserTunnel.tunnel_id)
        .filter(Tunnel.mine_id == mine_id)
        .all()
    )
    worker_tunnel_map: Dict[int, set[int]] = {}
    for uid, tid in tunnel_rows:
        worker_tunnel_map.setdefault(uid, set()).add(tid)

    cfg_rows = (
        db.query(UserNotificationSettings)
        .filter(UserNotificationSettings.user_id.in_([u.id for u in candidates]))
        .all()
    ) if candidates else []
    cfg_map = {c.user_id: c for c in cfg_rows}

    is_safety_override = (event_type in ("sos", "sos_report")) or (
        isinstance(level, int) and level >= 3
    )

    recipients: List[UserNotificationSettings] = []
    for u in candidates:
        decision = "excluded"
        reason = ""
        eligible_reason = ""

        if not u.active:
            reason = "inactive user"
        elif u.role == ROLE_MANAGER:
            eligible_reason = "company manager"
        elif u.role in SUPERIOR_ROLES:
            if u.id in mine_member_ids:
                eligible_reason = "superior assigned to mine"
            else:
                reason = "not assigned to mine"
        else:
            if u.id not in mine_member_ids:
                reason = "not assigned to mine"
            elif is_safety_override:
                eligible_reason = "safety override (critical/sos) for mine worker"
            else:
                assigned_tunnels = worker_tunnel_map.get(u.id)
                if assigned_tunnels:
                    if tunnel_id is not None and tunnel_id in assigned_tunnels:
                        eligible_reason = f"worker assigned to tunnel {tunnel_id}"
                    else:
                        reason = (
                            f"worker assigned to tunnel(s) {sorted(assigned_tunnels)}, "
                            f"not tunnel {tunnel_id}"
                        )
                else:
                    eligible_reason = "worker assigned to mine (no tunnel restriction)"

        if eligible_reason:
            cfg = cfg_map.get(u.id)
            if not cfg or not cfg.telegram_bot_token_enc or not cfg.telegram_chat_id:
                reason = "no telegram config"
            elif not cfg.telegram_enabled:
                reason = "telegram disabled"
            else:
                decision = "included"
                reason = eligible_reason
                recipients.append(cfg)

        logger.info(
            "Telegram recipient decision event_type=%s event_id=%s level=%s mine_id=%d tunnel_id=%s user_id=%d role=%s decision=%s reason=%s",
            event_type or "unspecified",
            event_id,
            level,
            mine_id,
            tunnel_id,
            u.id,
            u.role,
            decision,
            reason,
        )

    return recipients


def enqueue(
    db: Session,
    mine_id: int,
    event: str,
    ref_type: Optional[str],
    ref_id: Optional[int],
    message_args: dict,
    now: Optional[datetime.datetime] = None,
    include_telegram: bool = True,
) -> List[int]:
    """Inserts pending notification outbox rows into the caller's transaction without committing.

    Best-effort savepoint isolation: catches and logs any internal error, never raising into caller.
    """
    if not NOTIFICATIONS_ENABLED:
        return []

    if now is None:
        now = clock.utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    created_ids: List[int] = []

    try:
        with db.begin_nested():
            settings = (
                db.query(NotificationSettings)
                .filter(NotificationSettings.mine_id == mine_id)
                .first()
            )

            # Check event-specific toggles when mine settings exist; defaults apply otherwise
            if settings:
                if event == "incident_open" and not settings.on_incident_open:
                    return []
                if event == "incident_close" and not settings.on_incident_close:
                    return []
                if event == "sos_report" and not settings.on_sos:
                    return []
                if event == "offline_alert" and not settings.on_offline:
                    return []
            elif event == "incident_close":
                return []

            # Construct dedupe key
            if event == "test":
                dedupe_key = f"test:mine:{mine_id}:{now.strftime('%Y%m%d%H%M')}"
            else:
                dedupe_key = f"{event}:{ref_type or 'none'}:{ref_id or 0}"

            # Dashboard link formatting
            link = None
            if DASHBOARD_BASE_URL:
                link = f"{DASHBOARD_BASE_URL.rstrip('/')}/"

            mine = db.query(Mine).filter(Mine.id == mine_id).first()
            mine_name = message_args.get("mine_name") or (mine.name if mine else f"Mine {mine_id}")

            message = build_message(
                event=event,
                mine_name=mine_name,
                tunnel_name=message_args.get("tunnel_name"),
                node_label=message_args.get("node_label"),
                level=message_args.get("level"),
                counts=message_args.get("counts"),
                now=now,
                link=link,
            )

            incident_id = message_args.get("incident_id")
            if incident_id is None and ref_type == "incident" and ref_id:
                incident_id = ref_id

            # 1. Per-user Telegram recipients (global TELEGRAM_BOT_TOKEN removed)
            tg_recipients = (
                get_telegram_recipients(
                    db,
                    mine_id=mine_id,
                    tunnel_id=message_args.get("tunnel_id"),
                    level=message_args.get("level") if isinstance(message_args.get("level"), int) else None,
                    event_type=event,
                    event_id=ref_id,
                )
                if include_telegram
                else []
            )
            for cfg in tg_recipients:
                user_dedupe = f"{dedupe_key}:u{cfg.user_id}"[:120]
                stmt = (
                    pg_insert(NotificationLog)
                    .values(
                        mine_id=mine_id,
                        user_id=cfg.user_id,
                        event=event,
                        ref_type=ref_type,
                        ref_id=ref_id,
                        incident_id=incident_id,
                        channel="telegram",
                        status="pending",
                        attempts=0,
                        next_attempt_at=now,
                        created_at=now,
                        sent_at=None,
                        result=None,
                        message=message,
                        dedupe_key=user_dedupe,
                    )
                    .on_conflict_do_nothing(index_elements=["dedupe_key", "channel"])
                    .returning(NotificationLog.id)
                )
                res = db.execute(stmt)
                scalar_id = res.scalar()
                if scalar_id is not None:
                    created_ids.append(scalar_id)

            # 2. Mine-level WhatsApp and Webhook channels
            if settings:
                configured = get_configured_channels()
                channel_specs = [
                    ("whatsapp", settings.whatsapp_enabled),
                    ("webhook", settings.webhook_enabled),
                ]
                for channel_name, enabled in channel_specs:
                    if not enabled:
                        continue

                    is_conf = configured.get(channel_name, False)
                    if not is_conf:
                        row_status = "skipped"
                        row_result = "channel not configured"
                    else:
                        row_status = "pending"
                        row_result = None

                    stmt = (
                        pg_insert(NotificationLog)
                        .values(
                            mine_id=mine_id,
                            user_id=None,
                            event=event,
                            ref_type=ref_type,
                            ref_id=ref_id,
                            incident_id=incident_id,
                            channel=channel_name,
                            status=row_status,
                            attempts=0,
                            next_attempt_at=now,
                            created_at=now,
                            sent_at=None,
                            result=row_result,
                            message=message,
                            dedupe_key=dedupe_key,
                        )
                        .on_conflict_do_nothing(index_elements=["dedupe_key", "channel"])
                        .returning(NotificationLog.id)
                    )
                    res = db.execute(stmt)
                    scalar_id = res.scalar()
                    if scalar_id is not None:
                        created_ids.append(scalar_id)

    except Exception as exc:
        logger.error(
            "Notification enqueue failed for mine %d event %s: %s",
            mine_id,
            event,
            exc,
            exc_info=True,
        )
        return []

    return created_ids


def enqueue_for_hazard_event(
    db: Session,
    hazard_event,
    mine_name: str,
    tunnel_name: Optional[str],
    gateway_name: Optional[str],
    node_no: int,
    now: Optional[datetime.datetime] = None,
) -> List[int]:
    """Enqueues per-user Telegram alerts for a persisted HazardEvent inside a savepoint.

    Notification rule (anti-spam + de-escalation):
    - Only upward hazard escalations (`event_type == 'escalation'`, i.e. server `new_level > prev_level`)
      and non-burst SOS triggers (`event_type == 'sos'`) enqueue alerts.
    - Steady-state readings at the same hazard level never emit a HazardEvent or notification.
    - De-escalations/recoveries emit no Telegram alert, but reset the baseline level so any future
      re-escalation notifies again immediately.
    - Every recipient receives at most 1 row per event (`dedupe_key = f'hazard:{id}:u{uid}'`).
    """
    if not NOTIFICATIONS_ENABLED:
        return []
    if hazard_event is None or hazard_event.event_type not in ("escalation", "sos"):
        return []

    if now is None:
        now = clock.utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    created_ids: List[int] = []
    try:
        with db.begin_nested():
            recipients = get_telegram_recipients(
                db,
                mine_id=hazard_event.mine_id,
                tunnel_id=hazard_event.tunnel_id,
                level=hazard_event.new_level,
                event_type=hazard_event.event_type,
                event_id=hazard_event.id,
            )
            if not recipients:
                return []

            link = f"{DASHBOARD_BASE_URL.rstrip('/')}/" if DASHBOARD_BASE_URL else None
            node_label = f"Node #{node_no}" + (f" ({gateway_name})" if (tunnel_name is None and gateway_name) else "")
            message = build_message(
                event="hazard_event",
                mine_name=mine_name,
                tunnel_name=tunnel_name,
                node_label=node_label,
                level=hazard_event.new_level,
                prev_level=hazard_event.prev_level,
                event_subtype=hazard_event.event_type,
                now=now,
                link=link,
            )

            for cfg in recipients:
                dedupe_key = f"hazard:{hazard_event.id}:u{cfg.user_id}"[:120]
                stmt = (
                    pg_insert(NotificationLog)
                    .values(
                        mine_id=hazard_event.mine_id,
                        user_id=cfg.user_id,
                        event="hazard_event",
                        ref_type="hazard_event",
                        ref_id=hazard_event.id,
                        incident_id=None,
                        channel="telegram",
                        status="pending",
                        attempts=0,
                        next_attempt_at=now,
                        created_at=now,
                        sent_at=None,
                        result=None,
                        message=message,
                        dedupe_key=dedupe_key,
                    )
                    .on_conflict_do_nothing(index_elements=["dedupe_key", "channel"])
                    .returning(NotificationLog.id)
                )
                scalar_id = db.execute(stmt).scalar()
                if scalar_id is not None:
                    created_ids.append(scalar_id)

        logger.info(
            "Enqueued %d Telegram alert(s) for hazard_event id=%d type=%s level=%d->%d mine_id=%d",
            len(created_ids),
            hazard_event.id,
            hazard_event.event_type,
            hazard_event.prev_level,
            hazard_event.new_level,
            hazard_event.mine_id,
        )
    except Exception as exc:
        logger.error(
            "Notification enqueue failed for hazard_event id=%s mine_id=%s: %s",
            getattr(hazard_event, "id", None),
            getattr(hazard_event, "mine_id", None),
            exc,
            exc_info=True,
        )
        return []

    return created_ids


def claim_due(
    db: Session,
    now: datetime.datetime,
    limit: int = 50,
) -> List[NotificationLog]:
    """Selects and locks pending notification records due for delivery using SKIP LOCKED."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    return (
        db.query(NotificationLog)
        .filter(
            NotificationLog.status == "pending",
            NotificationLog.next_attempt_at <= now,
        )
        .order_by(NotificationLog.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
        .all()
    )


def mark_sent(
    db: Session,
    log_id: int,
    now: datetime.datetime,
    detail: str,
) -> None:
    """Updates log row to sent state with sanitized outcome and timestamp."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    db.execute(
        update(NotificationLog)
        .where(NotificationLog.id == log_id)
        .values(
            status="sent",
            sent_at=now,
            attempts=NotificationLog.attempts + 1,
            result=(detail or "OK")[:200],
        )
    )


def mark_retry(
    db: Session,
    log_id: int,
    next_attempt_at: datetime.datetime,
    detail: str,
) -> None:
    """Updates log row with next backoff retry timestamp and outcome detail."""
    if next_attempt_at.tzinfo is None:
        next_attempt_at = next_attempt_at.replace(tzinfo=datetime.timezone.utc)

    db.execute(
        update(NotificationLog)
        .where(NotificationLog.id == log_id)
        .values(
            attempts=NotificationLog.attempts + 1,
            next_attempt_at=next_attempt_at,
            result=(detail or "Retry")[:200],
        )
    )


def mark_failed(
    db: Session,
    log_id: int,
    detail: str,
) -> None:
    """Updates log row to terminal failed state after exhausted attempts or non-retryable error."""
    db.execute(
        update(NotificationLog)
        .where(NotificationLog.id == log_id)
        .values(
            status="failed",
            attempts=NotificationLog.attempts + 1,
            result=(detail or "Failed")[:200],
        )
    )


def purge_old(db: Session, now: datetime.datetime) -> int:
    """Prunes terminal notification records (sent, failed, skipped) older than retention days."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    cutoff = now - datetime.timedelta(days=NOTIFY_LOG_RETENTION_DAYS)
    result = db.execute(
        delete(NotificationLog).where(
            NotificationLog.status.in_(["sent", "failed", "skipped"]),
            NotificationLog.created_at < cutoff,
        )
    )
    return result.rowcount or 0
