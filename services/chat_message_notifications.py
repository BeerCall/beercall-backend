"""Notifications des nouveaux messages de chat (RTDB, relecture serveur).

Contrat conservateur : le client ne fournit que le scope et l'identifiant du
message. Le serveur relit le message par le transport RTDB partagé
(`services.chat_rtdb.read_chat_message`), vérifie que l'auteur RTDB est bien
l'utilisateur du JWT, puis émet au plus un événement outbox par message. Les
destinataires sont tous les membres SQL actuels de la squad, sauf l'auteur ; ils
sont revérifiés au dispatch.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero
from models.chat_message_notification import ChatMessageNotificationLedger
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from services.chat_rtdb import (
    ChatMessageSnapshot,
    ChatRtdbUnavailable,
    read_chat_message,
)

PUSH_KIND = "chat_message_notify_v1"
PUSH_NOT_AFTER_DELAY = timedelta(minutes=10)
EXCERPT_LIMIT = 80
MAX_TARGET_REF = 160
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ChatMessageNotificationUnavailable(RuntimeError):
    """Relecture RTDB indisponible : le POST peut être retenté tel quel."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_segment(value: str) -> bool:
    return bool(_SEGMENT.fullmatch(value or ""))


def _membership(db: Session, squad_id: int, user_id: int) -> bool:
    squad = db.get(Squad, squad_id)
    return squad is not None and any(member.id == user_id for member in squad.members)


def _chat_scope_ref(squad_id: int, beer_call_id: int | None, message_id: str) -> str:
    if beer_call_id is None:
        return f"global:{squad_id}:{message_id}"
    return f"bc:{squad_id}:{beer_call_id}:{message_id}"


def _excerpt(text: str) -> str:
    compact = " ".join(text.split())
    if len(compact) <= EXCERPT_LIMIT:
        return compact
    return f"{compact[: EXCERPT_LIMIT - 3]}..."


def _recipients(db: Session, squad_id: int, author_id: int) -> list[int]:
    """Tous les membres SQL actuels de la squad, sauf l'auteur du message."""
    rows = (
        db.query(User.id)
        .join(User.squads)
        .filter(Squad.id == squad_id, User.id != author_id)
        .all()
    )
    return sorted({int(row[0]) for row in rows})


async def _read_message_snapshot(
    squad_id: int, beer_call_id: int | None, message_id: str,
) -> ChatMessageSnapshot | None:
    """Point d'adaptation unique vers le transport RTDB partagé.

    `services.chat_rtdb` est la seule abstraction de lecture (modes local et
    production) ; ce service ne connaît ni l'URL, ni les credentials, ni le
    client HTTP. Une indisponibilité du transport devient un 503 retryable.
    """
    try:
        return await read_chat_message(squad_id, beer_call_id, message_id)
    except ChatRtdbUnavailable as exc:
        raise ChatMessageNotificationUnavailable(
            "Lecture RTDB du message indisponible"
        ) from exc


def _ledger_exists(db: Session, target_ref: str) -> bool:
    return db.query(ChatMessageNotificationLedger.id).filter(
        ChatMessageNotificationLedger.target_ref == target_ref,
    ).first() is not None


def _ledger_once(db: Session, target_ref: str) -> bool:
    """Réserve la clé du message ; False si une notification a déjà été émise."""
    try:
        with db.begin_nested():
            db.add(ChatMessageNotificationLedger(target_ref=target_ref))
            db.flush()
        return True
    except IntegrityError:
        return False


def _enqueue(
    db: Session,
    *,
    squad_id: int,
    beer_call_id: int | None,
    author: User,
    target_ref: str,
    message_id: str,
    recipients: list[int],
    text: str,
) -> None:
    event_id = uuid.uuid4()
    now = _utc_now()
    data = {
        "type": "chat_message",
        "squad_id": str(squad_id),
        "message_id": message_id,
        "author_id": str(author.id),
        "event_id": str(event_id),
    }
    if beer_call_id is not None:
        data["beer_call_id"] = f"bc_{beer_call_id}"
    payload = {
        "type": "CHAT_MESSAGE",
        "action": "CREATE",
        "target_ref": target_ref,
        "message_id": message_id,
        "actor_id": author.id,
        "actor_username": author.username,
        "push_kind": PUSH_KIND,
        "push_recipients": recipients,
        "push_completed": [],
        "push_rejected": {},
        "push_not_after": (now + PUSH_NOT_AFTER_DELAY).isoformat(),
        "push_message": {
            "title": "💬 Nouveau message",
            "body": f"{author.username} : {_excerpt(text)}",
            "data": data,
        },
    }
    if beer_call_id is not None:
        payload["beer_call_id"] = beer_call_id
    db.add(RealtimeEvent(id=event_id, squad_id=squad_id, payload=payload))


async def notify_chat_message(
    db: Session,
    author: User,
    squad_id: int,
    beer_call_id: int | None,
    message_id: str,
) -> bool:
    """Émet au plus un événement de notification pour ce message.

    Lève ChatMessageNotificationUnavailable si la relecture RTDB échoue ; le
    routeur traduit en 503 pour un retry borné du seul POST (le message RTDB
    n'est jamais rejoué).
    """
    if not _safe_segment(message_id):
        raise ValueError("Identifiant de message invalide")
    if not _membership(db, squad_id, author.id):
        raise PermissionError("Tu ne fais pas partie de cette Squad.")
    if beer_call_id is not None:
        apero = db.get(Apero, beer_call_id)
        if apero is None or apero.squad_id != squad_id:
            raise LookupError("Apéro introuvable dans cette squad.")

    target_ref = _chat_scope_ref(squad_id, beer_call_id, message_id)
    if len(target_ref) > MAX_TARGET_REF:
        raise ValueError("Identifiant de message invalide")
    # Déjà notifié : inutile de relire RTDB (retries réseau du POST).
    if _ledger_exists(db, target_ref):
        return False

    snapshot = await _read_message_snapshot(squad_id, beer_call_id, message_id)
    if snapshot is None:
        return False
    # Le message doit appartenir à l'utilisateur authentifié : un client ne
    # peut pas notifier le message d'un autre.
    if snapshot.author_id != author.id:
        return False
    if not _membership(db, squad_id, snapshot.author_id):
        return False
    text = snapshot.text
    if not isinstance(text, str) or not text.strip():
        return False
    # Le validateur d'enveloppe borne le pseudo : un pseudo anormal ne doit pas
    # créer un événement qui resterait éternellement non acquitté.
    if not isinstance(author.username, str) or not (1 <= len(author.username) <= 64):
        return False

    recipients = _recipients(db, squad_id, author.id)
    if not _ledger_once(db, target_ref):
        db.rollback()
        return False
    _enqueue(
        db,
        squad_id=squad_id,
        beer_call_id=beer_call_id,
        author=author,
        target_ref=target_ref,
        message_id=message_id,
        recipients=recipients,
        text=text,
    )
    db.commit()
    return True
