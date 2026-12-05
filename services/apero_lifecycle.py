from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Optional
import os
import uuid

from sqlalchemy import or_
from sqlalchemy.orm import Session

from models.apero import Apero, AperoStatus, AperoParticipant, ParticipationStatus
from models.squad import Squad
from models.user import User
from schemas.apero import ScheduledAperoCreate
from services.bardex_capture import capture_bar, get_active_bar, proximity_conflict
from services.photo_validation import calculate_geodistance
from services.gamification import apply_apero_start_rewards, handle_ia_fraud

APERO_DURATION = timedelta(hours=4)
MAX_START_DISTANCE_METERS = 500
# R8 marathon : deux lancements du même créateur à des bars différents sont
# espacés d'au moins une heure (anti-farming).
MARATHON_COOLDOWN = timedelta(hours=1)
MARATHON_COOLDOWN_MESSAGE = (
    "Tu as lancé un apéro il y a moins d'une heure, patiente un peu avant le bar suivant"
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def last_launched_apero(db: Session, creator_id: int) -> Optional[Apero]:
    """Dernier apéro réellement lancé par ce créateur (démarrage effectif)."""
    return (
        db.query(Apero)
        .filter(Apero.creator_id == creator_id, Apero.started_at.isnot(None))
        .order_by(Apero.started_at.desc())
        .first()
    )


def close_marathon_aperos(
    db: Session, squad_id: int, bar_id: Optional[str], now: datetime
) -> int:
    """R8 : clôt les apéros ACTIVE de la squad d'un autre bar (ou sans bar).

    La fin réutilise la logique normale : ``status`` ENDED et ``ended_at = now``
    pour que les traitements quotidiens (badges, récompenses) les voient comme
    une expiration ordinaire. Ne commit pas.
    """
    if bar_id is None:
        return 0
    others = (
        db.query(Apero)
        .filter(
            Apero.squad_id == squad_id,
            Apero.status == AperoStatus.ACTIVE,
            or_(Apero.bar_id.is_(None), Apero.bar_id != bar_id),
        )
        .all()
    )
    for other in others:
        other.status = AperoStatus.ENDED
        if other.ended_at is None or aware(other.ended_at) > now:
            other.ended_at = now
    return len(others)


def is_apero_active(apero: Apero, now: Optional[datetime] = None) -> bool:
    now = now or utc_now()
    return apero.status == AperoStatus.ACTIVE and (apero.ended_at is None or aware(apero.ended_at) > now)


def can_start_scheduled(apero: Apero, now: Optional[datetime] = None) -> bool:
    return apero.status == AperoStatus.SCHEDULED and apero.scheduled_for is not None


def get_squad_member(db: Session, squad_id: int, user_id: int) -> Squad:
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if not squad:
        raise ValueError("Squad introuvable")
    if not any(member.id == user_id for member in squad.members):
        raise PermissionError("Tu ne fais pas partie de cette Squad")
    return squad


def get_apero_for_squad(db: Session, squad_id: int, apero_id: int) -> Apero:
    apero = db.query(Apero).filter(Apero.id == apero_id, Apero.squad_id == squad_id).first()
    if not apero:
        raise LookupError("Apéro introuvable dans cette squad")
    return apero


def schedule_apero(db: Session, user: User, squad_id: int, data: ScheduledAperoCreate) -> Apero:
    try:
        get_squad_member(db, squad_id, user.id)
    except ValueError as exc:
        raise LookupError(str(exc)) from exc
    scheduled_for = data.scheduled_for.astimezone(timezone.utc)
    if scheduled_for <= utc_now():
        raise ValueError("La date doit être dans le futur")
    bar_id = data.bar_id or None
    # Le schéma garantit un nom déjà nettoyé et non vide.
    location_name = data.location_name
    if bar_id is not None:
        bar = get_active_bar(db, bar_id)
        # T1 : seules les coordonnées du bar sont imposées (lat/lng ignorés) ;
        # location_name reste le nom de l'apéro, la création restant possible à distance.
        latitude, longitude = bar.latitude, bar.longitude
    else:
        # Le model_validator du schéma garantit des coordonnées si bar_id est absent.
        latitude, longitude = data.latitude, data.longitude
    existing_aperos = db.query(Apero).filter(
        Apero.squad_id == squad_id,
        Apero.status.in_([AperoStatus.SCHEDULED, AperoStatus.ACTIVE]),
    ).all()
    for existing in existing_aperos:
        existing_time = existing.scheduled_for if existing.status == AperoStatus.SCHEDULED else (existing.started_at or existing.created_at)
        if existing_time is not None:
            time_diff = abs((scheduled_for - aware(existing_time)).total_seconds())
            if time_diff < 4 * 3600:
                # D12 : même bar = conflit, deux bars distincts coexistent,
                # un lieu libre garde la règle des 500 m.
                distance = calculate_geodistance(
                    latitude, longitude, existing.latitude, existing.longitude
                )
                if proximity_conflict(bar_id, existing.bar_id, distance):
                    status = "programmé" if existing.status == AperoStatus.SCHEDULED else "en cours"
                    raise ValueError(f"Un apéro est déjà {status} à cet endroit dans ce créneau horaire")
    apero = Apero(
        squad_id=squad_id, creator_id=user.id, location_name=location_name,
        latitude=latitude, longitude=longitude, bar_id=bar_id,
        status=AperoStatus.SCHEDULED, scheduled_for=scheduled_for,
    )
    db.add(apero)
    db.commit()
    db.refresh(apero)
    return apero


def start_scheduled_apero(db: Session, apero_id: int, user_id: int, photo_path: str, now: Optional[datetime] = None):
    now = now or utc_now()
    # Lock the row on PostgreSQL; the conditional status check remains safe on SQLite.
    query = db.query(Apero).filter(Apero.id == apero_id, Apero.status == AperoStatus.SCHEDULED)
    if db.bind and db.bind.dialect.name != "sqlite":
        query = query.with_for_update()
    apero = query.first()
    if not apero:
        return None, "already_started"

    apero.status = AperoStatus.ACTIVE
    apero.started_at = now
    apero.ended_at = now + APERO_DURATION
    apero.photo_path = photo_path
    participant = AperoParticipant(
        apero_id=apero.id, user_id=user_id, status=ParticipationStatus.JOINED, photo_path=photo_path
    )
    db.add(participant)
    db.flush()
    return apero, "started"


class AperoStartConflict(ValueError):
    """The scheduled apero was already started by another request."""


def start_scheduled_apero_orchestrated(
    db: Session, apero: Apero, user_id: int, latitude: float, longitude: float,
    file_bytes: bytes, detector: Callable[[bytes], bool], file_extension: str,
) -> Apero:
    user = db.get(User, user_id)
    if user is None:
        raise LookupError("Utilisateur introuvable")
    # T5 : verrou utilisateur en tête, avant tout malus, puis verrou apéro (ordre users → aperos).
    db.refresh(user, with_for_update=True)
    # D12/R8 : un apéro actif au même bar (ou un lieu libre à ≤ 500 m) bloque le
    # démarrage ; un apéro actif d'un autre bar (ou sans bar) est clôturé au
    # profit du bar choisi (marathon).
    active_aperos = db.query(Apero).filter(
        Apero.squad_id == apero.squad_id, Apero.status == AperoStatus.ACTIVE
    ).all()
    marathon_switch = False
    for active_apero in active_aperos:
        if apero.bar_id is not None:
            if active_apero.bar_id == apero.bar_id:
                raise ValueError("Un apéro est déjà en cours à proximité")
            marathon_switch = True
            continue
        proximity_distance = calculate_geodistance(
            latitude, longitude, active_apero.latitude, active_apero.longitude
        )
        if proximity_conflict(apero.bar_id, active_apero.bar_id, proximity_distance):
            raise ValueError("Un apéro est déjà en cours à proximité")
    # R8 : un démarrage qui clôture un apéro d'un autre bar suit le même délai
    # anti-farming que la création immédiate. Le modèle ne mémorise que le
    # créateur et l'heure de démarrage : on retient donc les apéros créés puis
    # démarrés par l'utilisateur (création seule d'un programmé non comptée).
    if marathon_switch:
        last_launched = last_launched_apero(db, user.id)
        if (
            last_launched is not None
            and aware(last_launched.started_at) > utc_now() - MARATHON_COOLDOWN
        ):
            raise ValueError(MARATHON_COOLDOWN_MESSAGE)
    # D2 : démarrage seulement sur place ; le malus est persisté même si le
    # démarrage est refusé (comportement historique du routeur).
    distance = calculate_geodistance(latitude, longitude, apero.latitude, apero.longitude)
    if distance > MAX_START_DISTANCE_METERS:
        handle_ia_fraud(user, db)
        db.commit()
        raise PermissionError(f"Tu es à {int(distance)}m, approche-toi à moins de 500m")
    if not detector(file_bytes):
        handle_ia_fraud(user, db)
        db.commit()
        raise ValueError("Pas de boisson, pas de démarrage")
    os.makedirs("uploads/aperos", exist_ok=True)
    file_path = f"uploads/aperos/{uuid.uuid4()}.{file_extension}"
    try:
        with open(file_path, "wb") as output:
            output.write(file_bytes)
        started, result = start_scheduled_apero(db, apero.id, user_id, file_path)
        if started is None:
            raise AperoStartConflict("Cet apéro a déjà été démarré")
        apply_apero_start_rewards(user, started, db)
        # T4/T7 : capture du bar lié à l'apéro, même désactivé, avant le commit unique.
        if started.bar_id is not None:
            capture_bar(db, user, started.bar_id, started.id)
            # R8 : le démarrage dans un bar clôt l'apéro actif d'un autre bar.
            close_marathon_aperos(
                db, started.squad_id, started.bar_id, started.started_at or utc_now()
            )
        db.commit()
        return started
    except Exception:
        db.rollback()
        if os.path.exists(file_path):
            os.remove(file_path)
        raise
