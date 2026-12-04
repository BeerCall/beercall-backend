from collections import defaultdict
import hashlib
from typing import Dict, TypedDict

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero, AperoParticipant, ParticipationStatus
from models.apero_excuse_reaction import AperoExcuseReaction
from models.reaction_ledger import ReactionOperation
from models.squad import Squad
from models.user import User
from services.reaction_notifications import enqueue_excuse_reaction

# Catalogue fermé, identique au frontend. Toute autre valeur est refusée.
REACTION_IDS: tuple[str, ...] = (
    "tchin",
    "pinte_dor",
    "gorge_seche",
    "pschitt",
    "faux_col",
    "moustache",
)
# Anciens identifiants locaux : lecture/nettoyage uniquement, jamais ajoutés.
LEGACY_REACTION_IDS: tuple[str, ...] = (
    "cul_sec",
    "cheers",
    "laugh",
    "heart",
    "surprise",
    "oops",
    "bravo",
)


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


def _lock_participant(db: Session, apero_id: int, target_user_id: int) -> AperoParticipant:
    """Verrouille la ligne de participation, même sans réaction existante.

    Cette ligne est l'identité stable du contenu : elle sérialise tous les
    toggles concurrents sur la même excuse avant toute lecture de réaction.
    Les contrôles d'état sont refaits après l'acquisition du verrou.
    """
    participant = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == apero_id,
        AperoParticipant.user_id == target_user_id,
    ).with_for_update().first()
    if not participant:
        raise LookupError("Excuse introuvable.")
    if participant.status != ParticipationStatus.DECLINED or not (participant.excuse or "").strip():
        raise LookupError("Cette excuse n'existe plus.")
    return participant


def _locked_reaction(
    db: Session, participant_id: int, reactor_user_id: int,
) -> AperoExcuseReaction | None:
    return db.query(AperoExcuseReaction).filter(
        AperoExcuseReaction.participant_id == participant_id,
        AperoExcuseReaction.reactor_user_id == reactor_user_id,
    ).with_for_update().first()


def _apply_reaction_change(
    db: Session,
    existing: AperoExcuseReaction | None,
    participant_id: int,
    reactor_user_id: int,
    reaction: str,
) -> None:
    if reaction in LEGACY_REACTION_IDS:
        # Un ancien ID ne peut jamais être ajouté : uniquement retiré s'il est
        # encore la valeur personnelle courante. Le remplacement se fait avec
        # un des 7 nouveaux IDs.
        if existing is None or existing.reaction != reaction:
            raise ValueError("Ancienne réaction absente : retrait impossible.")
        db.delete(existing)
        return
    _apply_toggle(db, existing, participant_id, reactor_user_id, reaction)


def toggle_excuse_reaction(
    db: Session,
    reactor: User,
    squad_id: int,
    apero_id: int,
    target_user_id: int,
    reaction: str,
    operation_id: object | None = None,
) -> ReactionState:
    if reaction not in REACTION_IDS and reaction not in LEGACY_REACTION_IDS:
        raise ValueError("Réaction inconnue.")

    squad = db.get(Squad, squad_id)
    if not squad or reactor not in squad.members:
        raise PermissionError("Tu ne fais pas partie de cette Squad.")

    apero = db.get(Apero, apero_id)
    if not apero or apero.squad_id != squad_id:
        raise LookupError("Apéro introuvable dans cette squad.")

    fingerprint = hashlib.sha256(
        f"{squad_id}:{apero_id}:{target_user_id}:{reaction}".encode()
    ).hexdigest()

    def _stored_operation() -> ReactionOperation | None:
        if operation_id is None:
            return None
        return db.query(ReactionOperation).filter(
            ReactionOperation.actor_id == reactor.id,
            ReactionOperation.operation_id == operation_id,
        ).first()

    try:
        # Verrou d'abord : deux commandes concurrentes sur la même cible sont
        # sérialisées, la seconde relit le journal après le commit de la première.
        participant = _lock_participant(db, apero_id, target_user_id)
        existing = _locked_reaction(db, participant.id, reactor.id)
        stored = _stored_operation()
        if stored is not None:
            if stored.fingerprint != fingerprint:
                raise ValueError("Identifiant d'opération déjà utilisé.")
            return stored.result

        previous = existing.reaction if existing is not None else None
        _apply_reaction_change(db, existing, participant.id, reactor.id, reaction)
        # SessionLocal a autoflush=False : flush explicite avant lecture d'etat.
        db.flush()
        state = _state_for_participant(db, participant.id, reactor.id)
        if reaction in REACTION_IDS and reaction != previous:
            # Création ou remplacement réussi : même transaction que l'écriture.
            enqueue_excuse_reaction(db, reactor, participant, apero, reaction)
        if operation_id is not None:
            db.add(ReactionOperation(
                actor_id=reactor.id,
                operation_id=operation_id,
                fingerprint=fingerprint,
                result=state,
            ))
        db.commit()
        return state
    except IntegrityError:
        # Conflit d'unicité : soit le journal de commande (même acteur/op),
        # soit une écriture concurrente de réaction. Aucune réapplication
        # aveugle : on relit la commande mémorisée.
        db.rollback()
        stored = _stored_operation()
        if stored is not None:
            if stored.fingerprint != fingerprint:
                raise ValueError("Identifiant d'opération déjà utilisé.")
            return stored.result
        raise
    except Exception:
        db.rollback()
        raise
