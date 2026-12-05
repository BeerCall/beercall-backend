import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.reaction_notification import ReactionNotifyRequest
from services.reaction_notifications import (
    ReactionNotificationUnavailable,
    notify_chat_reaction,
)

router = APIRouter()
BC_PATTERN = re.compile(r"^bc_([1-9][0-9]*)$")


def _parse_beer_call_id(value: str) -> int:
    match = BC_PATTERN.fullmatch(value)
    if match is None:
        raise HTTPException(status_code=422, detail="Identifiant d'apéro invalide")
    return int(match.group(1))


async def _notify(db: Session, current_user: User, squad_id: int,
            beer_call_id: int | None, message_id: str, reaction_id: str) -> dict:
    try:
        queued = await notify_chat_reaction(
            db, current_user, squad_id, beer_call_id, message_id, reaction_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ReactionNotificationUnavailable:
        # Retryable côté client (POST seul), jamais de re-toggle.
        raise HTTPException(status_code=503, detail="Notification indisponible")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"status": "queued" if queued else "ignored"}


@router.post(
    "/{squad_id}/beer-calls/{beer_call_id}/messages/{message_id}/reaction-notify",
    status_code=202,
)
async def notify_message_reaction(
        squad_id: int,
        beer_call_id: str,
        message_id: str,
        payload: ReactionNotifyRequest,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    return await _notify(db, current_user, squad_id, _parse_beer_call_id(beer_call_id),
                   message_id, payload.reaction_id)


@router.post(
    "/{squad_id}/messages/{message_id}/reaction-notify",
    status_code=202,
)
async def notify_squad_message_reaction(
        squad_id: int,
        message_id: str,
        payload: ReactionNotifyRequest,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    return await _notify(db, current_user, squad_id, None, message_id, payload.reaction_id)
