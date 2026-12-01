"""User mine and tunnel assignment domain service.

Owns assigning and deassigning company users to mines and tunnels with company isolation,
last-mine safeguards, cascading tunnel cleanup, and atomic audit logging.
Must NOT handle HTTP requests, import FastAPI, or alter telemetry visibility rules.
"""
from typing import Dict, List
from sqlalchemy.orm import Session

from app.models.mine import Mine
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.user_tunnel import UserTunnel
from app.security.roles import ROLE_MANAGER
from app.services.audit import record_audit


class UserAssignmentError(Exception):
    """Domain error for user mine/tunnel assignment rules."""

    def __init__(self, detail: str, status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _get_scoped_user(db: Session, actor: User, target_user_id: int) -> User:
    target = (
        db.query(User)
        .filter(User.id == target_user_id, User.company_id == actor.company_id)
        .first()
    )
    if not target:
        raise UserAssignmentError("User not found", status_code=404)
    return target


def _get_scoped_mine(db: Session, actor: User, mine_id: int) -> Mine:
    mine = (
        db.query(Mine)
        .filter(Mine.id == mine_id, Mine.company_id == actor.company_id)
        .first()
    )
    if not mine:
        raise UserAssignmentError("Mine not found", status_code=404)
    return mine


def _get_scoped_tunnel(db: Session, actor: User, tunnel_id: int) -> Tunnel:
    tunnel = (
        db.query(Tunnel)
        .join(Mine, Tunnel.mine_id == Mine.id)
        .filter(Tunnel.id == tunnel_id, Mine.company_id == actor.company_id)
        .first()
    )
    if not tunnel:
        raise UserAssignmentError("Tunnel not found", status_code=404)
    return tunnel


def _user_assignment_summary(db: Session, target_user_id: int) -> Dict[str, List[int]]:
    mine_ids = sorted(
        row[0]
        for row in db.query(UserMine.mine_id).filter(UserMine.user_id == target_user_id).all()
    )
    tunnel_ids = sorted(
        row[0]
        for row in db.query(UserTunnel.tunnel_id).filter(UserTunnel.user_id == target_user_id).all()
    )
    return {"user_id": target_user_id, "mine_ids": mine_ids, "tunnel_ids": tunnel_ids}


def replace_user_mines(
    db: Session,
    actor: User,
    target_user: User,
    new_mine_ids: List[int],
) -> List[int]:
    """Replaces user_mines with validation, last-mine guard, and cascading tunnel cleanup."""
    clean_mine_ids = sorted(set(new_mine_ids))
    if clean_mine_ids:
        valid_count = (
            db.query(Mine.id)
            .filter(Mine.id.in_(clean_mine_ids), Mine.company_id == actor.company_id)
            .count()
        )
        if valid_count != len(clean_mine_ids):
            raise UserAssignmentError("One or more mines not found in company scope", status_code=404)

    existing_mine_ids = {
        row[0]
        for row in db.query(UserMine.mine_id).filter(UserMine.user_id == target_user.id).all()
    }
    if existing_mine_ids and not clean_mine_ids and target_user.role != ROLE_MANAGER:
        raise UserAssignmentError(
            "Cannot remove the user's last assigned mine. Assign another mine first or deactivate the user.",
            status_code=400,
        )

    removed_mine_ids = existing_mine_ids - set(clean_mine_ids)
    if removed_mine_ids:
        tunnel_ids_in_removed = [
            row[0]
            for row in db.query(Tunnel.id).filter(Tunnel.mine_id.in_(removed_mine_ids)).all()
        ]
        if tunnel_ids_in_removed:
            db.query(UserTunnel).filter(
                UserTunnel.user_id == target_user.id,
                UserTunnel.tunnel_id.in_(tunnel_ids_in_removed),
            ).delete(synchronize_session=False)

    db.query(UserMine).filter(UserMine.user_id == target_user.id).delete(synchronize_session=False)
    for mid in clean_mine_ids:
        db.add(UserMine(user_id=target_user.id, mine_id=mid))
    db.flush()
    return clean_mine_ids


def assign_mine(
    db: Session,
    actor: User,
    target_user_id: int,
    mine_id: int,
) -> Dict[str, List[int]]:
    """Assigns a user to a company mine atomically with audit log."""
    target = _get_scoped_user(db, actor, target_user_id)
    mine = _get_scoped_mine(db, actor, mine_id)

    existing = (
        db.query(UserMine)
        .filter(UserMine.user_id == target.id, UserMine.mine_id == mine.id)
        .first()
    )
    if not existing:
        db.add(UserMine(user_id=target.id, mine_id=mine.id))
        db.flush()

    record_audit(
        db,
        actor,
        action="user.assign_mine",
        entity="user",
        entity_id=target.id,
        detail={"mine_id": mine.id},
    )
    return _user_assignment_summary(db, target.id)


def unassign_mine(
    db: Session,
    actor: User,
    target_user_id: int,
    mine_id: int,
) -> Dict[str, List[int]]:
    """Removes a mine assignment and any tunnel assignments in that mine."""
    target = _get_scoped_user(db, actor, target_user_id)
    mine = _get_scoped_mine(db, actor, mine_id)

    current_mines = [
        row[0]
        for row in db.query(UserMine.mine_id).filter(UserMine.user_id == target.id).all()
    ]
    if mine.id not in current_mines:
        raise UserAssignmentError("Mine assignment not found", status_code=404)

    if len(current_mines) <= 1 and target.role != ROLE_MANAGER:
        raise UserAssignmentError(
            "Cannot remove the user's last assigned mine. Assign another mine first or deactivate the user.",
            status_code=400,
        )

    tunnel_ids = [
        row[0]
        for row in db.query(Tunnel.id).filter(Tunnel.mine_id == mine.id).all()
    ]
    if tunnel_ids:
        db.query(UserTunnel).filter(
            UserTunnel.user_id == target.id,
            UserTunnel.tunnel_id.in_(tunnel_ids),
        ).delete(synchronize_session=False)

    db.query(UserMine).filter(
        UserMine.user_id == target.id,
        UserMine.mine_id == mine.id,
    ).delete(synchronize_session=False)
    db.flush()

    record_audit(
        db,
        actor,
        action="user.unassign_mine",
        entity="user",
        entity_id=target.id,
        detail={"mine_id": mine.id, "removed_tunnel_count": len(tunnel_ids)},
    )
    return _user_assignment_summary(db, target.id)


def assign_tunnel(
    db: Session,
    actor: User,
    target_user_id: int,
    tunnel_id: int,
) -> Dict[str, List[int]]:
    """Assigns a user to a tunnel provided they are assigned to the tunnel's mine."""
    target = _get_scoped_user(db, actor, target_user_id)
    tunnel = _get_scoped_tunnel(db, actor, tunnel_id)

    has_mine = (
        db.query(UserMine)
        .filter(UserMine.user_id == target.id, UserMine.mine_id == tunnel.mine_id)
        .first()
    )
    if not has_mine:
        raise UserAssignmentError(
            "User must be assigned to the tunnel's mine before assigning the tunnel",
            status_code=400,
        )

    existing = (
        db.query(UserTunnel)
        .filter(UserTunnel.user_id == target.id, UserTunnel.tunnel_id == tunnel.id)
        .first()
    )
    if not existing:
        db.add(UserTunnel(user_id=target.id, tunnel_id=tunnel.id, assigned_by=actor.id))
        db.flush()

    record_audit(
        db,
        actor,
        action="user.assign_tunnel",
        entity="user",
        entity_id=target.id,
        detail={"tunnel_id": tunnel.id, "mine_id": tunnel.mine_id},
    )
    return _user_assignment_summary(db, target.id)


def unassign_tunnel(
    db: Session,
    actor: User,
    target_user_id: int,
    tunnel_id: int,
) -> Dict[str, List[int]]:
    """Removes a user's tunnel assignment atomically with audit log."""
    target = _get_scoped_user(db, actor, target_user_id)
    tunnel = _get_scoped_tunnel(db, actor, tunnel_id)

    deleted = (
        db.query(UserTunnel)
        .filter(UserTunnel.user_id == target.id, UserTunnel.tunnel_id == tunnel.id)
        .delete(synchronize_session=False)
    )
    if not deleted:
        raise UserAssignmentError("Tunnel assignment not found", status_code=404)
    db.flush()

    record_audit(
        db,
        actor,
        action="user.unassign_tunnel",
        entity="user",
        entity_id=target.id,
        detail={"tunnel_id": tunnel.id, "mine_id": tunnel.mine_id},
    )
    return _user_assignment_summary(db, target.id)
