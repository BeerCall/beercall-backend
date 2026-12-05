import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.apero_invitation import (
    InvitationCandidates,
    InvitationCreate,
    InvitationResult,
)
from services.apero_invitations import (
    InvitationConflict,
    InvitationNotFound,
    SelfInvitation,
    create_invitation,
    search_candidates,
)

router = APIRouter()
BC_PATTERN = re.compile(r"^bc_([1-9][0-9]*)$")


def _parse_beer_call_id(value: str) -> int:
    match = BC_PATTERN.fullmatch(value)
    if match is None:
        raise HTTPException(status_code=422, detail="Identifiant d'apéro invalide")
    return int(match.group(1))


@router.get(
    "/{squad_id}/beer-calls/{beer_call_id}/invitations/candidates",
    response_model=InvitationCandidates,
)
def get_invitation_candidates(
        squad_id: int,
        beer_call_id: str,
        q: str = Query(""),
        offset: int = Query(0, ge=0),
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_beer_call_id(beer_call_id)
    try:
        return search_candidates(db, squad_id, apero_id, current_user, q, offset)
    except InvitationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post(
    "/{squad_id}/beer-calls/{beer_call_id}/invitations",
    response_model=InvitationResult,
    status_code=201,
)
def post_invitation(
        squad_id: int,
        beer_call_id: str,
        payload: InvitationCreate,
        response: Response,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_beer_call_id(beer_call_id)
    try:
        result = create_invitation(
            db, squad_id, apero_id, current_user, payload.recipient_id
        )
    except SelfInvitation as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except InvitationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except InvitationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if not result.created:
        response.status_code = 200
    return {
        "invitation_id": str(result.invitation_id),
        "recipient_id": result.recipient_id,
        "window_index": result.window_index,
        "created_at": result.created_at,
        "apero_expires_at": result.apero_expires_at,
        "created": result.created,
        "status": "queued" if result.created else "already_requested",
    }
