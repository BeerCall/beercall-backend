"""Invitations à un apéro : quota partagé, création atomique et notifications.

Le service ne dépend pas de FastAPI. Les routeurs traduisent les exceptions de
domaine (LookupError/PermissionError/ValueError et sous-classes) en statuts HTTP.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models.apero import Apero, AperoParticipant, AperoStatus, ParticipationStatus
from models.apero_invitation import AperoInvitation
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User

WINDOW_DURATION = timedelta(hours=2)
ACTIVE_DURATION = timedelta(hours=4)
SEARCH_MAX = 32
PAGE_SIZE = 20
PUSH_TITLE = "🍻 Invitation à un apéro"


class InvitationNotFound(LookupError):
    """Squad, apéro ou cible introuvable."""


class InvitationForbidden(PermissionError):
    """Expéditeur non membre ou non JOINED."""


class InvitationConflict(ValueError):
    """Apéro inactif/expiré ou cible déjà participante (409)."""


class SelfInvitation(ValueError):
    """Auto-invitation (400)."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class InvitationWindow:
    index: int
    ends_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class InvitationResult:
    invitation_id: uuid.UUID
    recipient_id: int
    window_index: int
    created_at: datetime
    apero_expires_at: datetime
    created: bool


def _sender_context(db: Session, squad_id: int, beer_call_id: int, user: User) -> tuple[Squad, Apero]:
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if squad is None:
        raise InvitationNotFound("Squad introuvable")
    if not any(member.id == user.id for member in squad.members):
        raise InvitationForbidden("Tu ne fais pas partie de cette Squad")
    apero = db.query(Apero).filter(
        Apero.id == beer_call_id, Apero.squad_id == squad_id
    ).first()
    if apero is None:
        raise InvitationNotFound("Apéro introuvable dans cette Squad")
    participation = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == apero.id,
        AperoParticipant.user_id == user.id,
    ).first()
    if participation is None or participation.status != ParticipationStatus.JOINED:
        raise InvitationForbidden("Seuls les participants présents peuvent inviter")
    return squad, apero


def invitation_window(apero: Apero, now: datetime) -> InvitationWindow:
    if apero.status in {AperoStatus.ENDED, AperoStatus.CANCELLED}:
        raise InvitationConflict("Apéro terminé ou annulé")
    if apero.status != AperoStatus.ACTIVE:
        raise InvitationConflict("Apéro non actif")
    started = aware(apero.started_at)
    if started is None:
        # Un apéro programmé n'ouvre ses fenêtres qu'au démarrage réel.
        if apero.scheduled_for is not None:
            raise InvitationConflict("Apéro programmé non démarré")
        started = aware(apero.created_at)
    if started is None:
        raise InvitationConflict("Démarrage de l'apéro inconnu")
    expires_at = started + ACTIVE_DURATION
    ended_at = aware(apero.ended_at)
    if ended_at is not None and ended_at < expires_at:
        expires_at = ended_at
    if now < started:
        raise InvitationConflict("Apéro pas encore démarré")
    if now >= expires_at:
        raise InvitationConflict("Apéro terminé")
    first_end = started + WINDOW_DURATION
    if now < first_end:
        return InvitationWindow(0, first_end, expires_at)
    return InvitationWindow(1, expires_at, expires_at)


def _item_reason(user: User, current_user: User, joined_ids: set[int],
                 invited_ids: set[int]) -> tuple[str, Optional[datetime], bool]:
    if user.id == current_user.id:
        return "self", None, False
    if user.id in joined_ids:
        return "already_joined", None, False
    if user.id in invited_ids:
        return "already_invited_this_window", None, False
    return "available", None, True


def search_candidates(db: Session, squad_id: int, beer_call_id: int,
                      current_user: User, raw_query: str = "",
                      offset: int = 0) -> dict:
    _, apero = _sender_context(db, squad_id, beer_call_id, current_user)
    now = utc_now()
    window = invitation_window(apero, now)
    query = (raw_query or "").strip()
    if len(query) > SEARCH_MAX:
        raise ValueError("La recherche ne peut pas dépasser 32 caractères")
    if offset < 0:
        raise ValueError("Offset invalide")
    base = db.query(User)
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        base = base.filter(User.username.ilike(f"{escaped}%", escape="\\"))
    users = (
        base
        .order_by(User.username.asc(), User.id.asc())
        .offset(offset)
        .limit(PAGE_SIZE + 1)
        .all()
    )
    next_offset = offset + PAGE_SIZE if len(users) > PAGE_SIZE else None
    users = users[:PAGE_SIZE]
    ids = [user.id for user in users]
    joined_ids: set[int] = set()
    invited_ids: set[int] = set()
    if ids:
        joined_ids = {
            row[0] for row in db.query(AperoParticipant.user_id).filter(
                AperoParticipant.apero_id == apero.id,
                AperoParticipant.user_id.in_(ids),
                AperoParticipant.status == ParticipationStatus.JOINED,
            ).all()
        }
        invited_ids = {
            row[0] for row in db.query(AperoInvitation.recipient_id).filter(
                AperoInvitation.apero_id == apero.id,
                AperoInvitation.recipient_id.in_(ids),
                AperoInvitation.window_index == window.index,
            ).all()
        }
    items = []
    for user in users:
        reason, _, can_invite = _item_reason(user, current_user, joined_ids, invited_ids)
        next_invitable_at = None
        if reason == "already_invited_this_window" and window.index == 0:
            next_invitable_at = window.ends_at.isoformat()
        items.append({
            "user_id": user.id,
            "username": user.username,
            "can_invite": can_invite,
            "reason": reason,
            "next_invitable_at": next_invitable_at,
        })
    return {
        "server_now": now,
        "window_index": window.index,
        "window_ends_at": window.ends_at,
        "apero_expires_at": window.expires_at,
        "items": items,
        "next_offset": next_offset,
    }


def _result(invitation: AperoInvitation, created: bool, expires_at: datetime) -> InvitationResult:
    return InvitationResult(
        invitation_id=invitation.id,
        recipient_id=invitation.recipient_id,
        window_index=int(invitation.window_index),
        created_at=aware(invitation.created_at) or utc_now(),
        apero_expires_at=expires_at,
        created=created,
    )


def create_invitation(db: Session, squad_id: int, beer_call_id: int,
                      current_user: User, recipient_id: int) -> InvitationResult:
    # Le verrou est pris avant la lecture de l'horloge serveur : le quota suit
    # l'ordre réel des requêtes, jamais un timestamp client.
    apero = (
        db.query(Apero)
        .filter(Apero.id == beer_call_id, Apero.squad_id == squad_id)
        .with_for_update()
        .first()
    )
    if apero is None:
        raise InvitationNotFound("Apéro introuvable dans cette Squad")
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if squad is None:
        raise InvitationNotFound("Squad introuvable")
    if not any(member.id == current_user.id for member in squad.members):
        raise InvitationForbidden("Tu ne fais pas partie de cette Squad")
    participation = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == apero.id,
        AperoParticipant.user_id == current_user.id,
    ).first()
    if participation is None or participation.status != ParticipationStatus.JOINED:
        raise InvitationForbidden("Seuls les participants présents peuvent inviter")

    now = utc_now()
    window = invitation_window(apero, now)
    recipient = db.get(User, recipient_id)
    if recipient is None:
        raise InvitationNotFound("Compte introuvable")
    if recipient.id == current_user.id:
        raise SelfInvitation("Tu ne peux pas t'inviter toi-même")
    target_joined = db.query(AperoParticipant.id).filter(
        AperoParticipant.apero_id == apero.id,
        AperoParticipant.user_id == recipient.id,
        AperoParticipant.status == ParticipationStatus.JOINED,
    ).first()
    if target_joined is not None:
        raise InvitationConflict("Cette personne participe déjà à l'apéro")

    existing = db.query(AperoInvitation).filter(
        AperoInvitation.apero_id == apero.id,
        AperoInvitation.recipient_id == recipient.id,
        AperoInvitation.window_index == window.index,
    ).first()
    if existing is not None:
        return _result(existing, False, window.expires_at)

    event_id = uuid.uuid4()
    invitation_id = uuid.uuid4()
    data = {
        "type": "apero_invitation",
        "event_id": str(event_id),
        "invitation_id": str(invitation_id),
    }
    payload = {
        "type": "APERO_INVITATION",
        "action": "CREATE",
        "push_kind": "apero_invitation_v1",
        "push_recipients": [recipient.id],
        "push_completed": [],
        "push_rejected": {},
        "push_not_after": window.expires_at.isoformat(),
        "push_message": {
            "title": PUSH_TITLE,
            "body": f"{current_user.username} t'invite à un apéro. Retrouve-le dans BeerCall.",
            "data": data,
        },
        "push_apero_id": apero.id,
        "push_invitation_id": str(invitation_id),
        "push_recipient_id": recipient.id,
        "invitation_id": str(invitation_id),
        "beer_call_id": apero.id,
    }
    event = RealtimeEvent(id=event_id, squad_id=squad_id, payload=payload)
    invitation = AperoInvitation(
        id=invitation_id,
        apero_id=apero.id,
        recipient_id=recipient.id,
        sender_id=current_user.id,
        window_index=window.index,
        event_id=event_id,
    )
    db.add(event)
    db.flush()
    db.add(invitation)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # Seule la contrainte connue est traduite en relecture idempotente.
        if "uq_apero_invitation_window" not in str(getattr(exc, "orig", "")):
            raise
        existing = db.query(AperoInvitation).filter(
            AperoInvitation.apero_id == apero.id,
            AperoInvitation.recipient_id == recipient.id,
            AperoInvitation.window_index == window.index,
        ).first()
        if existing is None:
            raise
        return _result(existing, False, window.expires_at)
    return _result(invitation, True, window.expires_at)
