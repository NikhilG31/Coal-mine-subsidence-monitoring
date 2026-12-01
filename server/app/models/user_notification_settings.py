"""Per-user Telegram notification credentials entity model.

Owns the user_notification_settings table storing Fernet-encrypted bot tokens and chat IDs per user.
Must NOT store plaintext bot tokens, make network calls, or expose encrypted tokens in API responses.
"""
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import relationship

from app.database import Base


class UserNotificationSettings(Base):
    """Per-user Telegram notification configuration (encrypted bot token + chat ID)."""
    __tablename__ = "user_notification_settings"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    telegram_bot_token_enc = Column(Text, nullable=True)
    telegram_bot_token_masked = Column(String(32), nullable=True)
    telegram_chat_id = Column(String(64), nullable=True)
    telegram_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=func.now(),
        server_default=text("now()"),
    )

    user = relationship("User", backref="notification_settings", uselist=False)

    __table_args__ = (
        CheckConstraint(
            "(NOT telegram_enabled) OR (telegram_bot_token_enc IS NOT NULL AND telegram_chat_id IS NOT NULL)",
            name="ck_user_notif_telegram_complete",
        ),
    )
