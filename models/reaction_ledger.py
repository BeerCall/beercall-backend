import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from db.database import Base


class ReactionNotificationLedger(Base):
    """Au plus une alerte de réaction par (réacteur, contenu).

    La clé est portée par le serveur : `target_kind` + `target_ref` décrivent le
    contenu (message de chat ou participation/excuse), jamais un identifiant
    fourni librement par le client.
    """

    __tablename__ = "reaction_notification_ledger"
    __table_args__ = (
        UniqueConstraint(
            "actor_id", "target_kind", "target_ref",
            name="uq_reaction_notification_ledger",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    actor_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    target_kind = Column(String(16), nullable=False)
    target_ref = Column(String(128), nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )


class ReactionOperation(Base):
    """Journal idempotent des commandes de réaction (excuse).

    `operation_id` est généré par le client et rejouable : une seconde requête
    avec le même identifiant et la même empreinte renvoie le résultat mémorisé
    sans réappliquer le toggle.
    """

    __tablename__ = "reaction_operations"
    __table_args__ = (
        UniqueConstraint("actor_id", "operation_id", name="uq_reaction_operation"),
    )

    id = Column(Integer, primary_key=True, index=True)
    actor_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    operation_id = Column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    fingerprint = Column(String(64), nullable=False)
    result = Column(JSON, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
