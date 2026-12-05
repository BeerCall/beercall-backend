from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import backref, relationship
from sqlalchemy.sql import func

from db.database import Base


class AperoExcuseReaction(Base):
    """Une réaction par personne et par excuse de la Piscine.

    L'identité du contenu est le participant (`participant_id`) : modifier le
    texte de l'excuse conserve donc la même ligne et les mêmes réactions, tandis
    que la suppression du participant supprime ses réactions en cascade.
    """

    __tablename__ = "apero_excuse_reactions"
    __table_args__ = (
        UniqueConstraint("participant_id", "reactor_user_id", name="uq_apero_excuse_reaction"),
    )

    id = Column(Integer, primary_key=True, index=True)
    # La ligne de participation porte l'excuse ; sa suppression retire les réactions.
    participant_id = Column(
        Integer,
        ForeignKey("apero_participants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reactor_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reaction = Column(String(16), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), nullable=True)

    participant = relationship(
        "AperoParticipant",
        backref=backref(
            "excuse_reactions",
            cascade="all, delete-orphan",
            passive_deletes=True,
        ),
    )
    reactor = relationship("User", passive_deletes=True)
