"""Notifications de réaction (chat RTDB via Admin, excuse SQL).

Contrat conservateur : au plus une alerte par couple (réacteur, contenu), tous
choix d'icône confondus, portée par une clé serveur persistée. La réaction chat
est relue dans RTDB (lecture seule) ; le client ne fournit ni destinataire, ni
auteur, ni texte. D reste best-effort : une requête perdue ne rejoue pas.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from firebase_admin import db as firebase_db
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero, AperoParticipant
from models.reaction_ledger import ReactionNotificationLedger
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from services import firebase_identity

PUSH_KIND = "reaction_notify_v1"
TARGET_CHAT = "chat_message"
TARGET_EXCUSE = "excuse"
PUSH_NOT_AFTER_DELAY = timedelta(minutes=10)
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_notifiable_reaction(reaction: str) -> bool:
    from services.excuse_reactions import LEGACY_REACTION_IDS, REACTION_IDS

    return reaction in REACTION_IDS and reaction not in LEGACY_REACTION_IDS


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _membership(db: Session, squad_id: int, user_id: int) -> bool:
    squad = db.get(Squad, squad_id)
    return squad is not None and any(member.id == user_id for member in squad.members)


def _safe_segment(value: str) -> bool:
    return bool(_SEGMENT.fullmatch(value or ""))


def _message_path(squad_id: int, beer_call_id: int, message_id: str) -> str:
    # Le client nomme l'apéro `bc_<id>` dans l'URL et dans RTDB.
    return f"squads/{squad_id}/beer-calls/bc_{beer_call_id}/messages/{message_id}"


def read_chat_reaction(squad_id: int, beer_call_id: int, message_id: str,
                       actor_id: int) -> tuple[int, str | None] | None:
    """Lit le message et la réaction personnelle via l'app Admin locale.

    Fail-closed : toute indisponibilité RTDB renvoie None et n'émet rien.
    """
    try:
        app = firebase_identity._identity_app()
    except Exception:
        return None
    try:
        snapshot = firebase_db.reference(_message_path(squad_id, beer_call_id, message_id), app=app).get()
    except Exception:
        return None
    if not isinstance(snapshot, dict):
        return None
    raw_author = snapshot.get("userId")
    try:
        author_id = int(str(raw_author))
    except (TypeError, ValueError):
        return None
    reactions = snapshot.get("reactions")
    current = reactions.get(str(actor_id)) if isinstance(reactions, dict) else None
    if not isinstance(current, str):
        current = None
    return author_id, current


def _ledger_once(db: Session, actor_id: int, target_kind: str, target_ref: str) -> bool:
    """Réserve la clé (réacteur, contenu) ; False si déjà alertée."""
    try:
        with db.begin_nested():
            db.add(ReactionNotificationLedger(
                actor_id=actor_id, target_kind=target_kind, target_ref=target_ref,
            ))
            db.flush()
        return True
    except IntegrityError:
        return False


def _enqueue(db: Session, *, squad_id: int, beer_call_id: int, actor: User,
             author_id: int, target_kind: str, target_ref: str,
             reaction: str, label: str) -> None:
    event_id = uuid.uuid4()
    now = _utc_now()
    db.add(RealtimeEvent(
        id=event_id,
        squad_id=squad_id,
        payload={
            "type": "REACTION",
            "action": "CREATE",
            "target_kind": target_kind,
            "target_ref": target_ref,
            "reaction_id": reaction,
            "actor_id": actor.id,
            "actor_username": actor.username,
            "push_kind": PUSH_KIND,
            "push_recipients": [author_id],
            "push_completed": [],
            "push_rejected": {},
            "push_not_after": (now + PUSH_NOT_AFTER_DELAY).isoformat(),
            "push_message": {
                "title": "Nouvelle réaction",
                "body": f"{actor.username} a réagi à ton {label}",
                "data": {
                    "type": "reaction",
                    "squad_id": str(squad_id),
                    "beer_call_id": f"bc_{beer_call_id}",
                    "target_kind": target_kind,
                    "target_ref": target_ref,
                    "event_id": str(event_id),
                },
            },
        },
    ))


def notify_chat_reaction(db: Session, actor: User, squad_id: int,
                         beer_call_id: int, message_id: str,
                         reaction: str) -> bool:
    """Enregistre au plus une alerte pour ce couple (réacteur, message)."""
    if not _safe_segment(message_id):
        raise ValueError("Identifiant de message invalide")
    if not is_notifiable_reaction(reaction):
        raise ValueError("Réaction non notifiable")
    if not _membership(db, squad_id, actor.id):
        raise PermissionError("Tu ne fais pas partie de cette Squad.")

    state = read_chat_reaction(squad_id, beer_call_id, message_id, actor.id)
    if state is None:
        return False
    author_id, current = state
    if author_id == actor.id:
        return False
    if current != reaction:
        return False
    if not _membership(db, squad_id, author_id):
        return False
    author = db.get(User, author_id)
    if author is None:
        return False
    if not _ledger_once(db, actor.id, TARGET_CHAT, message_id):
        db.rollback()
        return False
    _enqueue(db, squad_id=squad_id, beer_call_id=beer_call_id, actor=actor,
             author_id=author_id, target_kind=TARGET_CHAT, target_ref=message_id,
             reaction=reaction, label="message")
    db.commit()
    return True


def enqueue_excuse_reaction(db: Session, actor: User, participant: AperoParticipant,
                            apero: Apero, reaction: str) -> bool:
    """Ajoute l'alerte dans la transaction d'excuse en cours (aucun commit).

    À appeler uniquement pour une création/remplacement réussi, jamais pour un
    retrait, une auto-réaction ou un identifiant legacy.
    """
    if not is_notifiable_reaction(reaction):
        return False
    if participant.user_id == actor.id:
        return False
    if not _membership(db, apero.squad_id, actor.id):
        return False
    if not _membership(db, apero.squad_id, participant.user_id):
        return False
    target_ref = str(participant.id)
    if not _ledger_once(db, actor.id, TARGET_EXCUSE, target_ref):
        return False
    _enqueue(db, squad_id=apero.squad_id, beer_call_id=apero.id, actor=actor,
             author_id=participant.user_id, target_kind=TARGET_EXCUSE,
             target_ref=target_ref, reaction=reaction, label="excuse")
    return True
