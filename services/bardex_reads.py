"""Lectures Bardex : catalogue, collection masquée (D9) et révélations (T6).

Les cartes non capturées par l'utilisateur concerné masquent les champs de
découverte ; chaque lecture reste bornée (aucune requête par carte).
"""
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from core.ids import parse_positive_sql_id
from models.apero import Apero, AperoParticipant, AperoStatus, ParticipationStatus
from models.bardex import Bar, UserBarCapture
from models.squad import squad_members
from models.user import User
from schemas.bardex import (
    BarOut,
    BardexBarStats,
    BardexCardOut,
    BardexCityOut,
    BardexCityProgress,
    BardexCollectionOut,
    BardexPodiumEntry,
    BardexRevealOut,
)


def resolve_user(db: Session, user_ref: str, current_user: User) -> User:
    """`me`, `<int>` ou `u_<int>` ; ValueError invalide, LookupError introuvable."""
    if user_ref == "me":
        return current_user
    raw = user_ref[2:] if user_ref.startswith("u_") else user_ref
    user_id = parse_positive_sql_id(raw)
    if user_id is None:
        raise ValueError("Identifiant utilisateur invalide.")
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise LookupError("Utilisateur introuvable.")
    return user


def _gradient(raw: str) -> List[str]:
    """Décode la colonne `#a,#b,#c` en stops de dégradé."""
    return [stop.strip() for stop in (raw or "").split(",") if stop.strip()]


def _bar_out(bar: Bar, captured: bool) -> BarOut:
    """Sérialise une carte ; D9 masque la découverte si non capturée."""
    return BarOut(
        id=bar.id,
        dex_num=bar.dex_num,
        name=bar.name,
        address=bar.address,
        district=bar.district,
        city=bar.city,
        type=bar.type,
        icon=bar.icon,
        rarity=bar.rarity,
        rarity_label=bar.rarity_label,
        gradient=_gradient(bar.gradient),
        reward_pills=bar.reward_pills,
        latitude=bar.latitude,
        longitude=bar.longitude,
        captured=captured,
        concept_title=bar.concept_title if captured else None,
        flavor_text=bar.flavor_text if captured else None,
        artwork_url=bar.artwork_path if captured else None,
        thumb_url=bar.thumb_path if captured else None,
    )


def _capture_join(user_id: int) -> ColumnElement[bool]:
    return (UserBarCapture.bar_id == Bar.id) & (UserBarCapture.user_id == user_id)


def list_bars(
    db: Session, user_id: int, city: Optional[str] = None
) -> List[BarOut]:
    """Catalogue actif (tri dex_num), masqué pour les bars non capturés."""
    query = (
        db.query(Bar, UserBarCapture.id)
        .outerjoin(UserBarCapture, _capture_join(user_id))
        .filter(Bar.active.is_(True))
    )
    if city:
        query = query.filter(Bar.city == city)
    rows = query.order_by(Bar.city.asc(), Bar.dex_num.asc()).all()
    return [_bar_out(bar, capture_id is not None) for bar, capture_id in rows]


def list_cities(db: Session) -> List[BardexCityOut]:
    """Villes et totaux de bars actifs."""
    rows = (
        db.query(Bar.city, func.count(Bar.id))
        .filter(Bar.active.is_(True))
        .group_by(Bar.city)
        .order_by(Bar.city.asc())
        .all()
    )
    return [BardexCityOut(city=city, total=total) for city, total in rows]


def _city_progress(
    db: Session, user_id: int, city: Optional[str] = None
) -> List[BardexCityProgress]:
    """Progression par ville, comptée sur les bars actifs uniquement (T7)."""
    query = (
        db.query(Bar.city, func.count(Bar.id), func.count(UserBarCapture.id))
        .outerjoin(UserBarCapture, _capture_join(user_id))
        .filter(Bar.active.is_(True))
    )
    if city:
        query = query.filter(Bar.city == city)
    rows = query.group_by(Bar.city).order_by(Bar.city.asc()).all()
    return [
        BardexCityProgress(city=row_city, captured=captured, total=total)
        for row_city, total, captured in rows
    ]


def _capture_date(value: Optional[datetime]) -> Optional[datetime]:
    """Réduit une date de capture à minuit UTC (collection d'autrui, RGPD)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def get_collection(
    db: Session, user: User, city: Optional[str] = None, *, exact_dates: bool = True
) -> BardexCollectionOut:
    """Cartes actives + bars inactifs déjà capturés, masquage D9.

    La collection d'un autre utilisateur ne révèle que la date des captures
    (jour UTC), pas l'heure exacte de passage (historique de localisation).
    """
    query = (
        db.query(Bar, UserBarCapture.captured_at)
        .outerjoin(UserBarCapture, _capture_join(user.id))
        .filter(or_(Bar.active.is_(True), UserBarCapture.id.isnot(None)))
    )
    if city:
        query = query.filter(Bar.city == city)
    rows = query.order_by(Bar.city.asc(), Bar.dex_num.asc()).all()

    cards = []
    for bar, captured_at in rows:
        payload = _bar_out(bar, captured_at is not None)
        cards.append(
            BardexCardOut(
                **payload.model_dump(),
                captured_at=captured_at if exact_dates else _capture_date(captured_at),
                active=bar.active,
            )
        )

    cities = _city_progress(db, user.id, city)
    return BardexCollectionOut(
        user_id=user.id,
        username=user.username,
        captured=sum(entry.captured for entry in cities),
        total=sum(entry.total for entry in cities),
        cities=cities,
        cards=cards,
    )


def list_pending_reveals(db: Session, user_id: int) -> List[BardexRevealOut]:
    """Captures non révélées, triées par date de capture, carte complète."""
    rows = (
        db.query(UserBarCapture, Bar)
        .join(Bar, Bar.id == UserBarCapture.bar_id)
        .filter(
            UserBarCapture.user_id == user_id,
            UserBarCapture.revealed_at.is_(None),
        )
        .order_by(UserBarCapture.captured_at.asc(), UserBarCapture.id.asc())
        .all()
    )
    return [
        BardexRevealOut(
            capture_id=capture.id,
            captured_at=capture.captured_at,
            reward_pills_awarded=capture.reward_pills_awarded,
            trophies_awarded=capture.trophies_awarded or 0,
            bar=_bar_out(bar, True),
        )
        for capture, bar in rows
    ]


def mark_revealed(db: Session, user_id: int, capture_id: int) -> None:
    """Marque une capture comme révélée (idempotent) ; LookupError si étrangère."""
    capture = (
        db.query(UserBarCapture)
        .filter(
            UserBarCapture.id == capture_id,
            UserBarCapture.user_id == user_id,
        )
        .first()
    )
    if capture is None:
        raise LookupError("Capture introuvable")
    if capture.revealed_at is None:
        capture.revealed_at = datetime.now(timezone.utc)
        db.commit()


def get_bar_stats(db: Session, bar_id: str, user_id: int) -> BardexBarStats:
    """R6 : visites et podium du bar.

    S-2 : une visite est la participation JOINED d'un utilisateur à un apéro
    du bar réellement démarré (started_at non nul, ACTIVE ou ENDED). S-1 : le
    pseudo et l'id ne sont exposés que pour l'appelant et les membres d'une
    squad commune ; les autres deviennent « Anonyme » sans id. Une requête
    agrégée unique donne le classement global et les compteurs (pas de N+1).
    """
    if db.get(Bar, bar_id) is None:
        raise LookupError("Bar introuvable")

    # S-1 : identifiants visibles = appelant + membres de ses squads.
    visible_ids = {
        row_user_id
        for (row_user_id,) in db.query(squad_members.c.user_id).filter(
            squad_members.c.squad_id.in_(
                db.query(squad_members.c.squad_id).filter(
                    squad_members.c.user_id == user_id
                )
            )
        )
    }
    visible_ids.add(user_id)

    visits_count = func.count(Apero.id).label("visits")
    first_visit = func.min(Apero.created_at)
    rows = (
        db.query(AperoParticipant.user_id, User.username, visits_count)
        .join(Apero, Apero.id == AperoParticipant.apero_id)
        .join(User, User.id == AperoParticipant.user_id)
        .filter(
            Apero.bar_id == bar_id,
            Apero.started_at.isnot(None),
            Apero.status.in_([AperoStatus.ACTIVE, AperoStatus.ENDED]),
            AperoParticipant.status == ParticipationStatus.JOINED,
        )
        .group_by(AperoParticipant.user_id, User.username)
        .order_by(visits_count.desc(), first_visit.asc(), AperoParticipant.user_id.asc())
        .all()
    )

    podium = [
        BardexPodiumEntry(
            user_id=row_user_id if row_user_id in visible_ids else None,
            username=username if row_user_id in visible_ids else "Anonyme",
            visits=count,
        )
        for row_user_id, username, count in rows[:3]
    ]
    my_visits = next(
        (count for row_user_id, _username, count in rows if row_user_id == user_id),
        0,
    )
    # Même tri que le podium ; None si l'appelant n'a aucune visite du bar.
    my_rank = next(
        (
            index + 1
            for index, (row_user_id, _username, _count) in enumerate(rows)
            if row_user_id == user_id
        ),
        None,
    )
    return BardexBarStats(
        bar_id=bar_id,
        my_visits=my_visits,
        total_visitors=len(rows),
        my_rank=my_rank,
        podium=podium,
    )
