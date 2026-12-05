import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Integer, SmallInteger, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from db.database import Base


class AperoInvitation(Base):
    """One durable invitation slot per (apero, recipient, window)."""

    __tablename__ = "apero_invitations"
    __table_args__ = (
        UniqueConstraint(
            "apero_id", "recipient_id", "window_index",
            name="uq_apero_invitation_window",
        ),
        CheckConstraint("window_index IN (0, 1)", name="ck_apero_invitation_window"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    apero_id = Column(Integer, ForeignKey("aperos.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    sender_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    window_index = Column(SmallInteger, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    event_id = Column(
        UUID(as_uuid=True),
        ForeignKey("realtime_events.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
    )
