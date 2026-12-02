from collections import defaultdict
from typing import Dict, TypedDict

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero, AperoParticipant, ParticipationStatus
from models.apero_excuse_reaction import AperoExcuseReaction
from models.squad import Squad
from models.user import User

# Catalogue fermé, identique au frontend. Toute autre valeur est refusée.
REACTION_IDS: tuple[str, ...] = ("cheers", "laugh", "heart", "surprise", "oops", "bravo")


class ReactionState(TypedDict):
    counts: Dict[str, int]
    mine: str | None


def _state_for_participant(db: Session, participant_id: int, reactor_user_id: int) -> ReactionState:
    rows = db.query(AperoExcuseReaction).filter(
        AperoExcuseReaction.participant_id == participant_id,
    ).all()
    counts: Dict[str, int] = defaultdict(int)
    mine: str | None = None
    for row in rows:
        counts[row.reaction] += 1
        if row.reactor_user_id == reactor_user_id:
            mine = row.reaction
    return {"counts": dict(counts), "mine": mine}


def get_excuse_reaction_states(
    db: Session, apero_id: int, reactor_user_id: int,
) -> Dict[int, ReactionState]:
    """États par participant (clé = `apero_participants.id`) en une requête."""
    rows = db.query(AperoExcuseReaction).join(
        AperoParticipant,
        AperoExcuseReaction.participant_id == AperoParticipant.id,
    ).filter(AperoParticipant.apero_id == apero_id).all()

    states: Dict[int, ReactionState] = {}
    for row in rows:
        state = states.setdefault(row.participant_id, {"counts": {}, "mine": None})
        counts = state["counts"]
        counts[row.reaction] = counts.get(row.reaction, 0) + 1
        if row.reactor_user_id == reactor_user_id:
            state["mine"] = row.reaction
    return states


def _apply_toggle(
    db: Session,
    existing: AperoExcuseReaction | None,
    participant_id: int,
    reactor_user_id: int,
    reaction: str,
) -> None:
    if existing is None:
        db.add(AperoExcuseReaction(
            participant_id=participant_id,
            reactor_user_id=reactor_user_id,
            reaction=reaction,
        ))
    elif existing.reaction == reaction:
        db.delete(existing)
    else:
        existing.reaction = reaction


def toggle_excuse_reaction(
    db: Session,
    reactor: User,
    squad_id: int,
    apero_id: int,
    target_user_id: int,
    reaction: str,
) -> ReactionState:
    if reaction not in REACTION_IDS:
        raise ValueError("Réaction inconnue.")

    squad = db.get(Squad, squad_id)
    if not squad or reactor not in squad.members:
        raise PermissionError("Tu ne fais pas partie de cette Squad.")

    apero = db.get(Apero, apero_id)
    if not apero or apero.squad_id != squad_id:
        raise LookupError("Apéro introuvable dans cette squad.")

    participant = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == apero_id,
        AperoParticipant.user_id == target_user_id,
    ).first()
    if not participant:
        raise LookupError("Excuse introuvable.")
    if participant.status != ParticipationStatus.DECLINED or not (participant.excuse or "").strip():
        raise LookupError("Cette excuse n'existe plus.")

    query = db.query(AperoExcuseReaction).filter(
        AperoExcuseReaction.participant_id == participant.id,
        AperoExcuseReaction.reactor_user_id == reactor.id,
    )
    existing = query.first()

    try:
        _apply_toggle(db, existing, participant.id, reactor.id, reaction)
        db.commit()
    except IntegrityError:
        # Deux requêtes concurrentes du même utilisateur : la contrainte
        # d'unicité garde une seule ligne, puis on applique le toggle observé.
        db.rollback()
        existing = query.first()
        _apply_toggle(db, existing, participant.id, reactor.id, reaction)
        db.commit()

    return _state_for_participant(db, participant.id, reactor.id)
