"""Notifications de réaction (chat via lecteur RTDB serveur, excuse SQL).

Contrat conservateur : au plus une alerte par couple (réacteur, contenu), tous
choix d'icône confondus, portée par une clé serveur persistée. La réaction chat
est relue via le lecteur RTDB serveur partagé (émulateur local ou production,
lecture seule, deadline totale, aucun retry) ; le client ne fournit ni
destinataire, ni auteur, ni texte.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero, AperoParticipant
from models.reaction_ledger import ReactionNotificationLedger
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from services.chat_rtdb import ChatRtdbUnavailable, read_chat_message

PUSH_KIND = "reaction_notify_v1"
TARGET_CHAT = "chat_message"
TARGET_EXCUSE = "excuse"
PUSH_NOT_AFTER_DELAY = timedelta(minutes=10)
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Alias de compatibilité : le routeur et les appelants existants gardent le nom
# historique, mais l'indisponibilité vient désormais du lecteur RTDB partagé.
ReactionNotificationUnavailable = ChatRtdbUnavailable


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


def _chat_scope_ref(squad_id: int, beer_call_id: int | None, message_id: str) -> str:
    if beer_call_id is None:
        return f"global:{squad_id}:{message_id}"
    return f"bc:{squad_id}:{beer_call_id}:{message_id}"


async def read_chat_reaction(squad_id: int, beer_call_id: int | None, message_id: str,
                             actor_id: int) -> tuple[int, str | None] | None:
    """Lit le message et la réaction personnelle (lecteur RTDB partagé)."""
    snapshot = await read_chat_message(squad_id, beer_call_id, message_id)
    if snapshot is None:
        return None
    current = snapshot.reactions.get(str(actor_id))
    if not isinstance(current, str):
        current = None
    return snapshot.author_id, current


def _ledger_exists(db: Session, actor_id: int, target_kind: str,
                   target_ref: str) -> bool:
    return db.query(ReactionNotificationLedger.id).filter(
        ReactionNotificationLedger.actor_id == actor_id,
        ReactionNotificationLedger.target_kind == target_kind,
        ReactionNotificationLedger.target_ref == target_ref,
    ).first() is not None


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


def _enqueue(db: Session, *, squad_id: int, beer_call_id: int | None, actor: User,
             author_id: int, target_kind: str, target_ref: str,
             reaction: str, label: str,
             message_id: str | None = None,
             participant_id: int | None = None) -> None:
    event_id = uuid.uuid4()
    now = _utc_now()
    data = {
        "type": "reaction",
        "squad_id": str(squad_id),
        "target_kind": target_kind,
        "target_ref": target_ref,
        "reaction_id": reaction,
        "actor_id": str(actor.id),
        "event_id": str(event_id),
    }
    if beer_call_id is not None:
        data["beer_call_id"] = f"bc_{beer_call_id}"
    if message_id is not None:
        data["message_id"] = message_id
    if participant_id is not None:
        data["participant_id"] = str(participant_id)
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
                "data": data,
            },
        },
    ))


async def notify_chat_reaction(db: Session, actor: User, squad_id: int,
                               beer_call_id: int | None, message_id: str,
                               reaction: str) -> bool:
    """Enregistre au plus une alerte pour ce couple (réacteur, contenu chat).

    Lève ReactionNotificationUnavailable si la lecture RTDB échoue ; le
    routeur traduit en 503 pour un retry frontend borné (jamais de toggle).
    """
    if not _safe_segment(message_id):
        raise ValueError("Identifiant de message invalide")
    if not is_notifiable_reaction(reaction):
        raise ValueError("Réaction non notifiable")
    if not _membership(db, squad_id, actor.id):
        raise PermissionError("Tu ne fais pas partie de cette Squad.")
    if beer_call_id is not None:
        apero = db.get(Apero, beer_call_id)
        if apero is None or apero.squad_id != squad_id:
            raise LookupError("Apéro introuvable dans cette squad.")

    target_ref = _chat_scope_ref(squad_id, beer_call_id, message_id)
    # Alerte déjà émise pour ce contenu : inutile de relire RTDB (retries).
    if _ledger_exists(db, actor.id, TARGET_CHAT, target_ref):
        return False

    state = await read_chat_reaction(squad_id, beer_call_id, message_id, actor.id)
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
    if not _ledger_once(db, actor.id, TARGET_CHAT, target_ref):
        db.rollback()
        return False
    _enqueue(db, squad_id=squad_id, beer_call_id=beer_call_id, actor=actor,
             author_id=author_id, target_kind=TARGET_CHAT, target_ref=target_ref,
             reaction=reaction, label="message", message_id=message_id)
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
             target_ref=target_ref, reaction=reaction, label="excuse",
             participant_id=participant.id)
    return True
