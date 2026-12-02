import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.reaction_notification import ReactionNotifyRequest
from services.reaction_notifications import notify_chat_reaction

router = APIRouter()
BC_PATTERN = re.compile(r"^bc_([1-9][0-9]*)$")


def _parse_beer_call_id(value: str) -> int:
    match = BC_PATTERN.fullmatch(value)
    if match is None:
        raise HTTPException(status_code=422, detail="Identifiant d'apéro invalide")
    return int(match.group(1))


@router.post(
    "/{squad_id}/beer-calls/{beer_call_id}/messages/{message_id}/reaction-notify",
    status_code=202,
)
def notify_message_reaction(
        squad_id: int,
        beer_call_id: str,
        message_id: str,
        payload: ReactionNotifyRequest,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_beer_call_id(beer_call_id)
    try:
        queued = notify_chat_reaction(
            db, current_user, squad_id, apero_id, message_id, payload.reaction_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"status": "queued" if queued else "ignored"}
