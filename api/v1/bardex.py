"""Routeur de l'API Bardex (lecture et révélations, JWT requis).

Le préfixe est posé au montage par B2 dans `main.py` :

    from api.v1.bardex import router as bardex_router
    app.include_router(bardex_router, prefix="/api/bardex", tags=["Bardex"])
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from core.security import get_current_user
from db.database import get_db
from models.user import User
from schemas.bardex import (
    BarOut,
    BardexBarStats,
    BardexCityOut,
    BardexCollectionOut,
    BardexRevealOut,
)
from services.bardex_reads import (
    get_bar_stats,
    get_collection,
    list_bars,
    list_cities,
    list_pending_reveals,
    mark_revealed,
    resolve_user,
)

router = APIRouter()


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


@router.get("/bars/{bar_id}/stats", response_model=BardexBarStats)
def read_bar_stats(
    bar_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        return get_bar_stats(db, bar_id, current_user.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/users/{user_ref}/collection", response_model=BardexCollectionOut)
def read_collection(
    user_ref: str,
    city: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        user = resolve_user(db, user_ref, current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return get_collection(db, user, city, exact_dates=user.id == current_user.id)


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
