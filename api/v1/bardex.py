"""Routeur de l'API Bardex (lecture et révélations, JWT requis).

Le préfixe est posé au montage par B2 dans `main.py` :

    from api.v1.bardex import router as bardex_router
    app.include_router(bardex_router, prefix="/api/bardex", tags=["Bardex"])
"""
import re
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.bardex import (
    BarOut,
    BardexCityOut,
    BardexCollectionOut,
    BardexRevealOut,
)
from services.bardex_reads import (
    get_collection,
    list_bars,
    list_cities,
    list_pending_reveals,
    mark_revealed,
)

router = APIRouter()

# Même borne que les routeurs existants : identifiants SQL `Integer` PostgreSQL.
_POSITIVE_SQL_ID = re.compile(r"[1-9][0-9]*")
MAX_SQL_INTEGER = 2_147_483_647


def _parse_positive_sql_id(raw: str, detail: str) -> int:
    if len(raw) > 10 or _POSITIVE_SQL_ID.fullmatch(raw) is None:
        raise HTTPException(status_code=422, detail=detail)
    number = int(raw)
    if number > MAX_SQL_INTEGER:
        raise HTTPException(status_code=422, detail=detail)
    return number


def _resolve_user(db: Session, user_ref: str, current_user: User) -> User:
    """`me`, `<int>` ou `u_<int>` ; 422 invalide, 404 introuvable."""
    if user_ref == "me":
        return current_user
    raw = user_ref[2:] if user_ref.startswith("u_") else user_ref
    user_id = _parse_positive_sql_id(raw, "Identifiant utilisateur invalide.")
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
    return user


@router.get("/bars", response_model=List[BarOut])
def read_bars(
    city: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return list_bars(db, current_user.id, city)


@router.get("/cities", response_model=List[BardexCityOut])
def read_cities(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return list_cities(db)


@router.get("/users/{user_ref}/collection", response_model=BardexCollectionOut)
def read_collection(
    user_ref: str,
    city: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return get_collection(db, _resolve_user(db, user_ref, current_user), city)


@router.get("/me/pending-reveals", response_model=List[BardexRevealOut])
def read_pending_reveals(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return list_pending_reveals(db, current_user.id)


@router.post("/captures/{capture_id}/revealed", status_code=204)
def mark_capture_revealed(
    capture_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        mark_revealed(db, current_user.id, capture_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return None
