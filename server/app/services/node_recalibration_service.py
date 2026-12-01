"""Server-side per-node tilt baseline recalibration service.

Owns zeroing a node's server-side tilt reference from its latest reading,
re-evaluating current node status, and persisting the audit record atomically.
Must NOT handle HTTP requests, import FastAPI, or emit unstandardized wire commands.
"""
import datetime
from typing import List, Optional, Tuple
from sqlalchemy.orm import Session, joinedload

from app.models.gateway import Gateway
from app.models.mine import Mine
from app.models.node import Node
from app.models.reading import Reading
from app.models.user import User
from app.services import clock
from app.services.audit import record_audit
from app.services.hazard_classifier import LEVEL_INT_TO_STR, classify_hazard


class RecalibrationError(Exception):
    """Raised when a node cannot be recalibrated or is out of scope."""

    def __init__(self, detail: str, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _get_scoped_node_for_update(
    db: Session,
    node_id: int,
    actor: User,
    allowed_mines: Optional[List[int]],
) -> Tuple[Node, Mine]:
    """Loads and row-locks a node after validating company and mine access."""
    node = (
        db.query(Node)
        .options(joinedload(Node.gateway).joinedload(Gateway.mine))
        .filter(Node.id == node_id)
        .with_for_update(of=Node)
        .first()
    )
    if not node or not node.gateway or not node.gateway.mine:
        raise RecalibrationError("Node not found", status_code=404)

    mine = node.gateway.mine
    if mine.company_id != actor.company_id:
        raise RecalibrationError("Node not found", status_code=404)

    if allowed_mines is not None and mine.id not in allowed_mines:
        raise RecalibrationError("Node not found", status_code=404)

    return node, mine


def _get_latest_reading(db: Session, node_id: int) -> Optional[Reading]:
    """Returns the most recent Reading row for a node, if any."""
    return (
        db.query(Reading)
        .filter(Reading.node_id == node_id)
        .order_by(Reading.ts.desc(), Reading.id.desc())
        .first()
    )


def recalibrate_node_baseline(
    db: Session,
    node_id: int,
    actor: User,
    allowed_mines: Optional[List[int]],
    now: Optional[datetime.datetime] = None,
) -> Node:
    """Zeroes the node's tilt baseline against its latest stored reading and audits it.

    Since Readings store already-calibrated values (raw - previous_offset), adding the
    latest stored tilt to the stored offset sets the effective zero point to the current
    physical orientation without mutating historical telemetry rows.
    """
    node, mine = _get_scoped_node_for_update(db, node_id, actor, allowed_mines)

    latest = _get_latest_reading(db, node.id)
    if not latest:
        raise RecalibrationError("No readings recorded yet for this node", status_code=400)

    if now is None:
        now = clock.utcnow()
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    new_x = float(node.tilt_x_offset or 0.0) + float(latest.tilt_x)
    new_y = float(node.tilt_y_offset or 0.0) + float(latest.tilt_y)

    node.tilt_x_offset = round(new_x, 6)
    node.tilt_y_offset = round(new_y, 6)
    node.recalibrated_at = now
    node.recalibrated_reading_id = latest.id

    new_level = classify_hazard(0.0, 0.0, float(latest.vib_rms))
    node.status = LEVEL_INT_TO_STR[new_level]

    record_audit(
        db=db,
        user=actor,
        action="node.recalibrate",
        entity="node",
        entity_id=node.id,
        detail={
            "node_id": node.id,
            "mine_id": mine.id,
            "tilt_x_offset": round(node.tilt_x_offset, 4),
            "tilt_y_offset": round(node.tilt_y_offset, 4),
            "reading_id": latest.id,
            "new_status": node.status,
        },
        company_id=mine.company_id,
    )
    db.flush()
    return node


def reset_node_baseline(
    db: Session,
    node_id: int,
    actor: User,
    allowed_mines: Optional[List[int]],
) -> Node:
    """Resets the node's server-side tilt baseline offsets back to (0.0, 0.0) and audits it."""
    node, mine = _get_scoped_node_for_update(db, node_id, actor, allowed_mines)

    prev_x = round(float(node.tilt_x_offset or 0.0), 4)
    prev_y = round(float(node.tilt_y_offset or 0.0), 4)

    node.tilt_x_offset = 0.0
    node.tilt_y_offset = 0.0
    node.recalibrated_at = None
    node.recalibrated_reading_id = None

    latest = _get_latest_reading(db, node.id)
    if latest:
        new_level = classify_hazard(
            float(latest.tilt_x),
            float(latest.tilt_y),
            float(latest.vib_rms),
        )
        node.status = LEVEL_INT_TO_STR[new_level]
    else:
        node.status = LEVEL_INT_TO_STR[0]

    record_audit(
        db=db,
        user=actor,
        action="node.recalibrate_reset",
        entity="node",
        entity_id=node.id,
        detail={
            "node_id": node.id,
            "mine_id": mine.id,
            "prev_tilt_x_offset": prev_x,
            "prev_tilt_y_offset": prev_y,
            "tilt_x_offset": 0.0,
            "tilt_y_offset": 0.0,
            "new_status": node.status,
        },
        company_id=mine.company_id,
    )
    db.flush()
    return node
