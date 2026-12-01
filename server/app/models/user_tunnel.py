"""User-to-tunnel assignment database entity model.

Owns the user_tunnels association table for notification targeting and Manager assignment tracking.
Must NOT alter shift scheduling (assignments) or miner telemetry visibility scoping.
"""
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, UniqueConstraint, func, text
from sqlalchemy.orm import relationship

from app.database import Base


class UserTunnel(Base):
    """Association table mapping users to specific underground tunnels."""
    __tablename__ = "user_tunnels"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tunnel_id = Column(Integer, ForeignKey("tunnels.id", ondelete="CASCADE"), nullable=False, index=True)
    assigned_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assigned_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=func.now(),
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint("user_id", "tunnel_id", name="uq_user_tunnels_user_tunnel"),
    )

    user = relationship("User", foreign_keys=[user_id], back_populates="tunnel_associations")
    tunnel = relationship("Tunnel", back_populates="user_associations")
    assigner = relationship("User", foreign_keys=[assigned_by])
