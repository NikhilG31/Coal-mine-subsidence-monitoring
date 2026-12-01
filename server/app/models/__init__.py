"""Database models package.

Owns exposing all database models and the declarative Base class for the application.
Must NOT define route endpoints or execute standalone migrations.
"""
from app.database import Base
from app.models.company import Company, normalize_company_name
from app.models.mine import Mine
from app.models.tunnel import Tunnel
from app.models.user import User, UserMine
from app.models.gateway import Gateway
from app.models.node import Node
from app.models.reading import Reading
from app.models.audit_log import AuditLog
from app.models.alert import Alert
from app.models.worker_profile import WorkerProfile
from app.models.assignment import Assignment
from app.models.qr_token import QRToken
from app.models.check_event import CheckEvent
from app.models.check_flag import CheckFlag
from app.models.incident import Incident
from app.models.incident_roster import IncidentRoster
from app.models.node_command import NodeCommand
from app.models.worker_report import WorkerReport
from app.models.mine_contact import MineContact
from app.models.mine_production import MineProduction
from app.models.notification_settings import NotificationSettings
from app.models.notification_log import NotificationLog
from app.models.user_notification_settings import UserNotificationSettings
from app.models.user_tunnel import UserTunnel
from app.models.hazard_event import HazardEvent

__all__ = [
    "Base",
    "Company",
    "normalize_company_name",
    "Mine",
    "Tunnel",
    "User",
    "UserMine",
    "UserTunnel",
    "UserNotificationSettings",
    "HazardEvent",
    "Gateway",
    "Node",
    "Reading",
    "AuditLog",
    "Alert",
    "WorkerProfile",
    "Assignment",
    "QRToken",
    "CheckEvent",
    "CheckFlag",
    "Incident",
    "IncidentRoster",
    "NodeCommand",
    "WorkerReport",
    "MineContact",
    "MineProduction",
    "NotificationSettings",
    "NotificationLog",
]
