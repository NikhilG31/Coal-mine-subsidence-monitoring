"""Telemetry packet ingestion and persistence service.

Owns gateway resolution, node discovery, deduplication window checking, and reading storage.
Must NOT handle HTTP requests, access request headers directly, or import FastAPI.
"""
import datetime
import logging
from typing import Any, Dict, Tuple
from sqlalchemy.orm import Session

from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.reading import Reading
from app.services.hazard_classifier import (
    LEVEL_INT_TO_STR,
    SHOCK_CONSECUTIVE_MAX_GAP_S,
    SHOCK_CONSECUTIVE_REQUIRED,
    classify_hazard,
)
from app.services.hazard_event_service import (
    record_hazard_transition,
    record_sos_hazard_event,
)
from app.services.incident_service import auto_open_for_critical
from app.services.node_command_service import mark_acked
from app.services.notification_service import enqueue_for_hazard_event
from app.services.sos_service import handle_device_sos
from app.watchdog_runner import runner as watchdog_runner

logger = logging.getLogger(__name__)


class SOSHandlingError(Exception):
    """Raised when device SOS handling fails during telemetry ingest."""
    pass


def process_telemetry_packet(
    db: Session,
    packet_data: Dict[str, Any],
    reception_time: datetime.datetime,
) -> Tuple[bool, str, int]:
    """Ingests a validated packet into PostgreSQL.

    Returns:
        (is_duplicate, action_summary, gateway_id)

    Raises:
        LookupError: If gateway MAC is not registered or is marked inactive.
    """
    gateway_mac = packet_data["gateway_mac"]
    node_no = packet_data["node_id"]
    counter = packet_data["counter"]
    tilt_x = packet_data["tilt_x"]
    tilt_y = packet_data["tilt_y"]
    vib_rms = packet_data["vib_rms"]
    shock = packet_data["shock"]
    batt_v = packet_data["batt_v"]
    batt_pct = packet_data["batt_pct"]
    node_danger_level = packet_data["node_danger_level"]
    fast_mode = packet_data["fast_mode"]
    buzzer_on = packet_data["buzzer_on"]
    last_cmd_seq = packet_data["last_cmd_seq"]

    # 1. Resolve and verify gateway
    gateway = db.query(Gateway).filter(Gateway.mac == gateway_mac).first()
    if not gateway or not gateway.active:
        raise LookupError(f"Unknown or inactive gateway: {gateway_mac}")

    gateway.last_seen_at = reception_time

    # 2. Find or auto-create node (unplaced on initial discovery)
    node = (
        db.query(Node)
        .filter(Node.gateway_id == gateway.id, Node.node_no == node_no)
        .first()
    )
    if not node:
        node = Node(
            gateway_id=gateway.id,
            node_no=node_no,
            tunnel_id=None,
            lat=None,
            lon=None,
            status="normal",
            battery_pct=batt_pct,
            fast_mode=fast_mode,
            buzzer_on=buzzer_on,
            last_cmd_seq=last_cmd_seq,
            last_seen_at=reception_time,
        )
        db.add(node)
        db.flush()

    # Apply per-node server-side tilt baseline calibration offsets
    tilt_x = float(tilt_x) - float(node.tilt_x_offset or 0.0)
    tilt_y = float(tilt_y) - float(node.tilt_y_offset or 0.0)

    # 3. Deduplication rule for boot_id = 0:
    # A reading is classified as duplicate ONLY IF a row exists with same (node_id, boot_id=0, counter)
    # AND server reception delta |now - existing.ts| < 4.0 seconds.
    last_reading = (
        db.query(Reading)
        .filter(
            Reading.node_id == node.id,
            Reading.boot_id == 0,
            Reading.counter == counter,
        )
        .order_by(Reading.ts.desc())
        .first()
    )

    prev_reading = (
        db.query(Reading)
        .filter(Reading.node_id == node.id)
        .order_by(Reading.ts.desc(), Reading.id.desc())
        .first()
    )
    prev_level = prev_reading.level if prev_reading else 0

    is_duplicate = False
    if last_reading and last_reading.ts is not None:
        delta = abs((reception_time - last_reading.ts).total_seconds())
        if delta < 4.0:
            is_duplicate = True

    # 4. Independent server-side hazard classification (with SW160 Watch escalation)
    if is_duplicate and last_reading is not None:
        computed_level = last_reading.level
    else:
        prior_consecutive_shocks = 0
        if shock and SHOCK_CONSECUTIVE_REQUIRED > 1:
            recent_readings = (
                db.query(Reading.shock, Reading.ts)
                .filter(Reading.node_id == node.id)
                .order_by(Reading.ts.desc(), Reading.id.desc())
                .limit(SHOCK_CONSECUTIVE_REQUIRED - 1)
                .all()
            )
            ref_ts = reception_time
            for prev_shock, prev_ts in recent_readings:
                if not prev_shock or prev_ts is None:
                    break
                if abs((ref_ts - prev_ts).total_seconds()) > SHOCK_CONSECUTIVE_MAX_GAP_S:
                    break
                prior_consecutive_shocks += 1
                ref_ts = prev_ts

        computed_level = classify_hazard(
            tilt_x,
            tilt_y,
            vib_rms,
            shock=shock,
            prior_consecutive_shocks=prior_consecutive_shocks,
        )
    status_str = LEVEL_INT_TO_STR[computed_level]

    # 5. Update latest node metadata
    node.last_seen_at = reception_time
    node.battery_pct = batt_pct
    node.status = status_str
    node.fast_mode = fast_mode
    node.buzzer_on = buzzer_on
    node.last_cmd_seq = last_cmd_seq

    # Acknowledge downlink command if node echoed sequence number
    mark_acked(db, node, last_cmd_seq, now=reception_time)

    if is_duplicate:
        db.commit()
        action_summary = "duplicate_skipped"
    else:
        # 6. Insert new reading row
        reading = Reading(
            node_id=node.id,
            ts=reception_time,
            boot_id=0,
            counter=counter,
            tilt_x=tilt_x,
            tilt_y=tilt_y,
            vib_rms=vib_rms,
            shock=shock,
            batt_v=batt_v,
            batt_pct=batt_pct,
            node_level=node_danger_level,
            level=computed_level,
        )
        db.add(reading)
        db.flush()

        # Step 7: Auto-open critical incident on transition to level 3 (CRITICAL)
        auto_open_for_critical(
            db,
            node,
            reading,
            prev_level=prev_level,
            now=reception_time,
            include_telegram=False,
        )

        # Item 5 + Item 1: Persist hazard transition event & enqueue escalation alerts in same tx
        should_wake = False
        if computed_level != prev_level:
            hazard_evt = record_hazard_transition(
                db=db,
                node=node,
                gateway=gateway,
                prev_level=prev_level,
                new_level=computed_level,
                tilt_x=tilt_x,
                tilt_y=tilt_y,
                vib_rms=vib_rms,
                shock=shock,
                now=reception_time,
            )
            if hazard_evt and hazard_evt.event_type == "escalation":
                mine_name = (
                    gateway.mine.name
                    if gateway.mine
                    else (db.query(Mine.name).filter(Mine.id == gateway.mine_id).scalar() or f"Mine {gateway.mine_id}")
                )
                tunnel_name = node.tunnel.name if node.tunnel else None
                enq_ids = enqueue_for_hazard_event(
                    db=db,
                    hazard_event=hazard_evt,
                    mine_name=mine_name,
                    tunnel_name=tunnel_name,
                    gateway_name=gateway.name,
                    node_no=node.node_no,
                    now=reception_time,
                )
                should_wake = bool(enq_ids)

        db.commit()
        if should_wake:
            watchdog_runner.wake_notifications()
        action_summary = "reading_inserted"

    # 7. Step 8: Device SOS handling (runs even for duplicate packets)
    sos_active = bool(packet_data.get("sos_active", False))
    if sos_active:
        try:
            handle_device_sos(db, node, gateway, now=reception_time, include_telegram=False)
            sos_evt, sos_is_new = record_sos_hazard_event(
                db=db,
                node=node,
                gateway=gateway,
                prev_level=prev_level,
                new_level=max(computed_level, 3),
                tilt_x=tilt_x,
                tilt_y=tilt_y,
                vib_rms=vib_rms,
                shock=shock,
                now=reception_time,
            )
            sos_wake = False
            if sos_is_new and sos_evt:
                mine_name = (
                    gateway.mine.name
                    if gateway.mine
                    else (db.query(Mine.name).filter(Mine.id == gateway.mine_id).scalar() or f"Mine {gateway.mine_id}")
                )
                tunnel_name = node.tunnel.name if node.tunnel else None
                sos_enq_ids = enqueue_for_hazard_event(
                    db=db,
                    hazard_event=sos_evt,
                    mine_name=mine_name,
                    tunnel_name=tunnel_name,
                    gateway_name=gateway.name,
                    node_no=node.node_no,
                    now=reception_time,
                )
                sos_wake = bool(sos_enq_ids)
            db.commit()
            if sos_wake:
                watchdog_runner.wake_notifications()
        except Exception as exc:
            db.rollback()
            logger.exception("SOS handling failed for node %d: %s", node.id, exc)
            raise SOSHandlingError("SOS handling failed") from exc

    return is_duplicate, action_summary, gateway.id
