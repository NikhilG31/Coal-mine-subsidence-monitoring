"""Hazard event log persistence and query service.

Owns recording server-classified hazard level transitions and device SOS events
inside the telemetry ingest transaction so event logs and notifications share one source.
Must NOT handle HTTP requests, import FastAPI, or dispatch external HTTP calls.
"""
import datetime
from typing import Optional, Tuple
from sqlalchemy.orm import Session

from app.models.gateway import Gateway
from app.models.hazard_event import HazardEvent
from app.models.mine import Mine
from app.models.node import Node
from app.services import clock


def _resolve_company_id(db: Session, gateway: Gateway) -> int:
    if gateway.mine and gateway.mine.company_id:
        return gateway.mine.company_id
    mine = db.query(Mine).filter(Mine.id == gateway.mine_id).first()
    if not mine:
        raise ValueError(f"Gateway {gateway.id} mine {gateway.mine_id} not found")
    return mine.company_id


def record_hazard_transition(
    db: Session,
    node: Node,
    gateway: Gateway,
    prev_level: int,
    new_level: int,
    tilt_x: float,
    tilt_y: float,
    vib_rms: float,
    shock: bool,
    now: Optional[datetime.datetime] = None,
) -> Optional[HazardEvent]:
    """Persists a HazardEvent when server-classified hazard level changes.

    Returns the flushed HazardEvent or None if level did not change.
    """
    if new_level == prev_level:
        return None

    if now is None:
        now = clock.utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    if new_level > prev_level:
        event_type = "escalation"
    elif new_level == 0:
        event_type = "recovery"
    else:
        event_type = "deescalation"

    company_id = _resolve_company_id(db, gateway)
    event = HazardEvent(
        company_id=company_id,
        mine_id=gateway.mine_id,
        tunnel_id=node.tunnel_id,
        gateway_id=gateway.id,
        node_id=node.id,
        ts=now,
        prev_level=prev_level,
        new_level=new_level,
        event_type=event_type,
        tilt_x=float(tilt_x),
        tilt_y=float(tilt_y),
        vib_rms=float(vib_rms),
        shock=bool(shock),
    )
    db.add(event)
    db.flush()
    return event


def record_sos_hazard_event(
    db: Session,
    node: Node,
    gateway: Gateway,
    prev_level: int,
    new_level: int,
    tilt_x: float,
    tilt_y: float,
    vib_rms: float,
    shock: bool,
    now: Optional[datetime.datetime] = None,
    burst_window_s: float = 3.0,
) -> Tuple[HazardEvent, bool]:
    """Persists a HazardEvent for a hardware SOS signal, collapsing <3s bursts.

    Returns:
        (event, is_newly_created)
    """
    if now is None:
        now = clock.utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    latest_sos = (
        db.query(HazardEvent)
        .filter(
            HazardEvent.node_id == node.id,
            HazardEvent.event_type == "sos",
        )
        .order_by(HazardEvent.ts.desc(), HazardEvent.id.desc())
        .first()
    )
    if latest_sos and latest_sos.ts is not None:
        if abs((now - latest_sos.ts).total_seconds()) < burst_window_s:
            return latest_sos, False

    company_id = _resolve_company_id(db, gateway)
    event = HazardEvent(
        company_id=company_id,
        mine_id=gateway.mine_id,
        tunnel_id=node.tunnel_id,
        gateway_id=gateway.id,
        node_id=node.id,
        ts=now,
        prev_level=prev_level,
        new_level=new_level,
        event_type="sos",
        tilt_x=float(tilt_x),
        tilt_y=float(tilt_y),
        vib_rms=float(vib_rms),
        shock=bool(shock),
    )
    db.add(event)
    db.flush()
    return event, True
