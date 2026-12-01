"""Subsidence hazard transition and SOS event database entity model.

Owns the hazard_events table schema, telemetry trigger snapshots, and acknowledgment state.
Must NOT evaluate classifier thresholds or dispatch external notifications directly.
"""
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.orm import relationship

from app.database import Base


class HazardEvent(Base):
    """Persisted subsidence hazard level transitions and hardware SOS events."""
    __tablename__ = "hazard_events"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    mine_id = Column(Integer, ForeignKey("mines.id", ondelete="CASCADE"), nullable=False)
    tunnel_id = Column(Integer, ForeignKey("tunnels.id", ondelete="SET NULL"), nullable=True)
    gateway_id = Column(Integer, ForeignKey("gateways.id", ondelete="CASCADE"), nullable=False)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    ts = Column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    prev_level = Column(SmallInteger, nullable=False)
    new_level = Column(SmallInteger, nullable=False)
    event_type = Column(String(16), nullable=False)
    tilt_x = Column(Float, nullable=False)
    tilt_y = Column(Float, nullable=False)
    vib_rms = Column(Float, nullable=False)
    shock = Column(Boolean, nullable=False)
    acknowledged_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('escalation', 'deescalation', 'recovery', 'sos')",
            name="ck_hazard_events_type",
        ),
        CheckConstraint(
            "prev_level BETWEEN 0 AND 3 AND new_level BETWEEN 0 AND 3",
            name="ck_hazard_events_levels",
        ),
        Index("ix_hazard_events_mine_ts", "mine_id", text("ts DESC")),
        Index("ix_hazard_events_node_ts", "node_id", text("ts DESC")),
    )

    company = relationship("Company")
    mine = relationship("Mine")
    tunnel = relationship("Tunnel")
    gateway = relationship("Gateway")
    node = relationship("Node")
    acknowledged_by_user = relationship("User", foreign_keys=[acknowledged_by])
