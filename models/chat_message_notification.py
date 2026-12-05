from sqlalchemy import Column, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.sql import func

from db.database import Base


class ChatMessageNotificationLedger(Base):
    """Au plus une notification par message de chat.

    La clé est construite côté serveur (`global:{squad}:{message}` ou
    `bc:{squad}:{apero}:{message}`) : un rejeu du POST après un premier
    événement ne crée jamais un second envoi, même après redémarrage.
    """

    __tablename__ = "chat_message_notification_ledger"
    __table_args__ = (
        UniqueConstraint(
            "target_ref",
            name="uq_chat_message_notification_ledger",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    target_ref = Column(String(160), nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
