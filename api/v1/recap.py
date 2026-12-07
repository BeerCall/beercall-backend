"""Routeur du récap annuel (lecture seule, JWT requis).

Le préfixe est posé au montage par `main.py` :

    app.include_router(recap_router, prefix="/api/recap", tags=["Recap"])

Aucune logique métier ici : le service lève `ValueError`/`LookupError`/
`PermissionError`, le routeur les traduit en 422/404/403 avec
`Cache-Control: no-store`.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from core.ids import parse_positive_sql_id
from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.recap import PersonalRecap, SquadRecap
from services.recap import get_personal_recap, get_squad_recap

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}


@router.get("/me", response_model=PersonalRecap)
def read_my_recap(
    response: Response,
    year: Optional[int] = None,
    tz: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PersonalRecap:
    try:
        result = get_personal_recap(db, current_user, year, tz)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=NO_STORE)
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/squads/{squad_id}", response_model=SquadRecap)
def read_squad_recap(
    squad_id: str,
    response: Response,
    year: Optional[int] = None,
    tz: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SquadRecap:
    raw = squad_id[3:] if squad_id.startswith("sq_") else squad_id
    parsed_id = parse_positive_sql_id(raw)
    if parsed_id is None:
        raise HTTPException(
            status_code=422,
            detail="Identifiant de squad invalide.",
            headers=NO_STORE,
        )
    try:
        result = get_squad_recap(db, current_user, parsed_id, year, tz)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=NO_STORE)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc), headers=NO_STORE)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc), headers=NO_STORE)
    response.headers["Cache-Control"] = "no-store"
    return result
