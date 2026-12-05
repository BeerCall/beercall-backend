import os
import re
import uuid
from typing import List

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Request, BackgroundTasks, WebSocket, WebSocketDisconnect, Header
from fastapi.responses import JSONResponse
import asyncio
from db.database import SessionLocal

from sqlalchemy.orm import Session

from core.security import get_current_user
from core.websocket import manager
from db.database import get_db
from models.apero import Apero, AperoStatus
from models.apero import AperoParticipant, ParticipationStatus
from models.squad import Squad
from models.user import User
from schemas.apero import AperoDecline, WorldsResponse, ScheduledAperoCreate, ExcuseReactionState, ExcuseReactionUpdate
from schemas.squad import SquadCreate, SquadDetailsResponse
from services.apero_lifecycle import APERO_DURATION, MAX_START_DISTANCE_METERS, get_apero_for_squad, get_squad_member, validate_distance
from services.apero_lifecycle import AperoStartConflict, start_scheduled_apero_orchestrated
from services.apero_lifecycle import schedule_apero
from schemas.squad import SquadResponse, SquadJoin
from services.squads import create_squad as create_squad_service
from services.squads import join_squad as join_squad_service
from services.beer_call_participation import ParticipationConflict, join_beer_call as join_beer_call_service
from services.beer_call_participation import decline_beer_call as decline_beer_call_service
from services.excuse_reactions import get_excuse_reaction_states, toggle_excuse_reaction
from services.gamification import handle_ia_fraud, award_badge, check_and_award_ghost_badges, apply_apero_start_rewards, apply_beer_call_creation_rewards, apply_beer_call_join_rewards
from services.notifications import send_push_notifications, notify_scheduled_apero, notify_started_scheduled_apero
from services.photo_validation import is_drink_detected, calculate_geodistance, validate_image_file
from schemas.location import MemberLocationResponse
from schemas.photo_comment import PhotoCommentCreate, PhotoCommentOut
from services.photo_comments import (
    create_photo_comment,
    delete_photo_comment,
    list_photo_comments,
)
from services.squad_reads import get_squad_details_summary
from services.avatar_sprites import avatar_sprites_for
from services.user_location import get_squad_member_locations

import logging

logger = logging.getLogger(__name__)

router = APIRouter()

# IDs SQL `Integer` PostgreSQL : signé 32 bits. Les identifiants de route sont
# strictement ASCII et bornés avant toute conversion, pour éviter aussi bien
# les chiffres Unicode (`²`) que les dépassements d'`int` côté base.
_POSITIVE_SQL_ID = re.compile(r"[1-9][0-9]*")
MAX_SQL_INTEGER = 2_147_483_647


def _parse_positive_sql_id(raw: str, detail: str) -> int:
    # Refus AVANT int() : une chaîne de plus de 10 chiffres dépasse de toute
    # façon l'Integer PostgreSQL et Python peut refuser la conversion au-delà
    # de sa limite interne (~4300 chiffres).
    if len(raw) > 10 or _POSITIVE_SQL_ID.fullmatch(raw) is None:
        raise HTTPException(status_code=422, detail=detail)
    number = int(raw)
    if number > MAX_SQL_INTEGER:
        raise HTTPException(status_code=422, detail=detail)
    return number


def _parse_apero_id(value: str) -> int:
    """Accepte uniquement un identifiant positif, nu ou préfixé `bc_`."""
    raw = value[3:] if value.startswith("bc_") else value
    return _parse_positive_sql_id(raw, "Identifiant d'apéro invalide.")


def _parse_reaction_target_id(value: str) -> int:
    """Accepte uniquement un identifiant utilisateur positif, nu ou préfixé `u_`."""
    raw = value[2:] if value.startswith("u_") else value
    return _parse_positive_sql_id(raw, "Participant invalide.")

@router.websocket("/{squad_id}/ws")
async def websocket_squad_endpoint(websocket: WebSocket, squad_id: int):
    """Point d'entrée WebSocket pour le Temps Réel (Vision Produit)."""
    db = SessionLocal()
    try:
        success = await manager.connect(websocket, squad_id, db)
    finally:
        db.close()
    if not success:
        return
    try:
        while True:
            data = await websocket.receive_text()
            if data == "PING":
                await websocket.send_text("PONG")
    except WebSocketDisconnect:
        manager.disconnect(websocket, squad_id)


from services.websocket_tickets import generate_ticket_for_squad

@router.post("/{squad_id}/ws-ticket")
def create_websocket_ticket(
        squad_id: int,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if not squad:
        raise HTTPException(status_code=404, detail="Squad introuvable")

    if current_user not in squad.members:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette Squad")

    return generate_ticket_for_squad(db, current_user.id, squad_id)


# POST : Créer une Squad
@router.post("/", response_model=SquadResponse)
def create_squad(
        squad_data: SquadCreate,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    return create_squad_service(db, current_user, squad_data)


# GET : Lister mes Squads
@router.get("/", response_model=List[SquadResponse])
def get_my_squads(current_user: User = Depends(get_current_user)):
    # Grâce à backref="squads" dans le modèle, on accède directement aux squads de l'user
    return current_user.squads


from datetime import datetime, timezone, timedelta
from asgiref.sync import async_to_sync

def process_beer_call_creation(
    squad_id: int,
    creator_id: int,
    location_name: str,
    latitude: float,
    longitude: float,
    file_bytes: bytes,
    file_extension: str,
    db: Session
):
    try:
        current_user = db.query(User).filter(User.id == creator_id).first()
        squad = db.query(Squad).filter(Squad.id == squad_id).first()
        
        ia_validation = is_drink_detected(file_bytes)

        if not ia_validation:
            handle_ia_fraud(current_user, db)
            db.commit()
            async_to_sync(manager.broadcast_to_squad)(squad_id, {"type": "REFRESH_SQUAD", "action": "REJECTED"})
            return

        os.makedirs("uploads/aperos", exist_ok=True)
        file_name = f"{uuid.uuid4()}.{file_extension}"
        file_path = f"uploads/aperos/{file_name}"

        with open(file_path, "wb") as f:
            f.write(file_bytes)

        now = datetime.now(timezone.utc)
        new_apero = Apero(
            squad_id=squad_id,
            creator_id=current_user.id,
            location_name=location_name,
            latitude=latitude,
            longitude=longitude,
            photo_path=file_path,
            status=AperoStatus.ACTIVE,
            started_at=now,
            ended_at=now + APERO_DURATION,
        )

        db.add(new_apero)
        db.flush() 

        creator_participant = AperoParticipant(
            apero_id=new_apero.id,
            user_id=current_user.id,
            status=ParticipationStatus.JOINED,
            photo_path=file_path
        )
        db.add(creator_participant)
        
        apply_beer_call_creation_rewards(current_user, squad_id, location_name, db)

        db.commit()
        
        async_to_sync(manager.broadcast_to_squad)(squad_id, {"type": "REFRESH_SQUAD", "action": "CREATE"})

        target_tokens = [m.push_token for m in squad.members if m.id != current_user.id and m.push_token]
        if target_tokens:
            send_push_notifications(
                tokens=target_tokens,
                title="🍻 RUPTURE DE SOBRIÉTÉ !",
                body=f"{current_user.username} a craqué et réclame du renfort ! Viens sauver son foie !"
            )
            
    except Exception as e:
        logger.exception("Erreur inattendue lors de la création du Beer Call")
        db.rollback()
        if 'file_path' in locals() and os.path.exists(file_path):
            os.remove(file_path)
        raise HTTPException(status_code=500, detail="Internal Server Error")


from services.beer_call_jobs import enqueue_beer_call_job, InvalidIdempotencyKey, IdempotencyConflict
from services.bardex_capture import BarNotFound, BarOutOfRange

@router.post("/{squad_id}/beer-calls/")
async def create_beer_call(
        squad_id: int,
        idempotency_key: str = Header(..., alias="Idempotency-Key"),
        file: UploadFile = File(...),
        latitude: float = Form(...),
        longitude: float = Form(...),
        location_name: str | None = Form(None),
        bar_id: str | None = Form(None),
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    # 1. Vérifier que la Squad existe et que l'user en fait partie
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if not squad:
        raise HTTPException(status_code=404, detail="Squad introuvable")

    if current_user not in squad.members:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette Squad")

    # Un bar Bardex ou un lieu libre nommé est requis.
    if not bar_id and not (location_name and location_name.strip()):
        raise HTTPException(status_code=422, detail="Indique un bar ou un nom de lieu")

    # 2. Validation fichier basique
    file_bytes = await file.read()
    try:
        file_extension = validate_image_file(file_bytes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # 3. Enqueue
    try:
        result = enqueue_beer_call_job(
            db=db,
            creator_id=current_user.id,
            squad_id=squad_id,
            idempotency_key=idempotency_key,
            latitude=latitude,
            longitude=longitude,
            location_name=location_name,
            file_bytes=file_bytes,
            file_extension=file_extension,
            bar_id=bar_id,
        )
    except BarNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except BarOutOfRange as e:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Tu es à {int(e.distance)} m de {e.bar_name} : approche-toi à moins de 500 m "
                "pour lancer l'appel ici."
            ),
        )
    except InvalidIdempotencyKey as e:
        raise HTTPException(status_code=422, detail=str(e))
    except IdempotencyConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    return JSONResponse(
        status_code=202,
        content={
            "message": "Photo reçue, l'IA analyse ton verre... 📸🤖",
            "status": "processing",
            "job_id": result["job_id"]
        }
    )

from models.beer_call_job import BeerCallJob

@router.get("/{squad_id}/beer-calls/jobs/{job_id}")
async def get_beer_call_job(
    squad_id: int,
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if not squad:
        raise HTTPException(status_code=404, detail="Squad introuvable")

    if current_user not in squad.members:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette Squad")

    job = db.query(BeerCallJob).filter(
        BeerCallJob.id == job_id,
        BeerCallJob.squad_id == squad_id
    ).first()

    if not job:
        raise HTTPException(status_code=404, detail="Job introuvable")

    return {
        "id": str(job.id),
        "status": job.status.value,
        "reject_reason": "Désolé, aucune boisson détectée !" if job.status.value == "rejected" else None
    }

@router.post("/{squad_id}/scheduled-beer-calls/")
def create_scheduled_beer_call(
        squad_id: int,
        scheduled: ScheduledAperoCreate,
        background_tasks: BackgroundTasks,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    try:
        apero = schedule_apero(db, current_user, squad_id, scheduled)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    squad = db.get(Squad, squad_id)

    # --- VISION PRODUIT : Temps Réel (WebSockets) ---
    background_tasks.add_task(manager.broadcast_to_squad, squad_id, {"type": "REFRESH_SQUAD", "action": "SCHEDULE"})

    tokens = [m.push_token for m in squad.members if m.id != current_user.id and m.push_token]
    background_tasks.add_task(notify_scheduled_apero, tokens, squad_id, apero.id,
                              apero.location_name, scheduled.scheduled_for.astimezone(timezone.utc).isoformat())
    return apero


@router.post("/{squad_id}/beer-calls/{apero_id}/start/")
async def start_scheduled_beer_call(
        squad_id: int, apero_id: str, background_tasks: BackgroundTasks,
        file: UploadFile = File(...), latitude: float = Form(...), longitude: float = Form(...),
        db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
):
    try:
        squad = get_squad_member(db, squad_id, current_user.id)
        apero = get_apero_for_squad(db, squad_id, int(apero_id.replace("bc_", "")))
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if apero.status != AperoStatus.SCHEDULED:
        raise HTTPException(status_code=409, detail="Cet apéro n'est plus programmé")

    # Empêcher le démarrage si un apéro est déjà en cours au même endroit
    active_aperos = db.query(Apero).filter(Apero.squad_id == squad_id, Apero.status == AperoStatus.ACTIVE).all()
    for active_apero in active_aperos:
        if calculate_geodistance(latitude, longitude, active_apero.latitude, active_apero.longitude) <= 500:
            raise HTTPException(status_code=400, detail="Un apéro est déjà en cours à proximité")

    distance = validate_distance(apero, latitude, longitude)
    if distance > MAX_START_DISTANCE_METERS:
        handle_ia_fraud(current_user, db)
        db.commit()
        raise HTTPException(status_code=403, detail=f"Tu es à {int(distance)}m, approche-toi à moins de 500m")
    file_bytes = await file.read()
    try:
        started = start_scheduled_apero_orchestrated(
            db, apero, current_user.id, file_bytes, is_drink_detected,
            (file.filename or 'jpg').split('.')[-1],
        )
    except AperoStartConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # --- VISION PRODUIT : Temps Réel (WebSockets) ---
    background_tasks.add_task(manager.broadcast_to_squad, squad_id, {"type": "REFRESH_SQUAD", "action": "START"})

    tokens = [m.push_token for m in squad.members if m.id != current_user.id and m.push_token]
    background_tasks.add_task(notify_started_scheduled_apero, tokens, squad_id, started.id, started.location_name or "ce lieu")
    return {"message": "Apéro démarré", "apero_id": started.id, "status": started.status.value,
            "started_at": started.started_at, "ended_at": started.ended_at}


@router.get("/{squad_id}", response_model=SquadDetailsResponse)
def get_squad_details(
        squad_id: int,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    # 1. Vérifier que la Squad existe et que l'user en fait partie
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    if not squad:
        raise HTTPException(status_code=404, detail="Squad introuvable")

    if current_user not in squad.members:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette Squad")

    return get_squad_details_summary(db=db, squad=squad, current_user_id=current_user.id)


@router.post("/join", response_model=SquadResponse)
def join_squad(
        join_data: SquadJoin,
        background_tasks: BackgroundTasks,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    try:
        squad = join_squad_service(db, current_user, join_data.invite_code)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    target_tokens = [m.push_token for m in squad.members if m.id != current_user.id and m.push_token]
    background_tasks.add_task(
        send_push_notifications,
        tokens=target_tokens,
        title="🥩 NOUVELLE CHAIR À PÂTÉ !",
        body=f"{current_user.username} vient de débarquer dans '{squad.name}'. Préparez le bizutage !"
    )

    return squad


@router.post("/{squad_id}/beer-calls/{apero_id}/join/")
async def join_beer_call(
        squad_id: int,
        background_tasks: BackgroundTasks,
        apero_id: str,
        lat: float = Form(...),
        lon: float = Form(...),
        file: UploadFile = File(...),
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    actual_apero_id = int(apero_id.replace("bc_", ""))

    file_bytes = await file.read()
    try:
        total_gained = join_beer_call_service(
            db, current_user, squad_id, actual_apero_id, lat, lon, file_bytes, is_drink_detected,
        )
    except ParticipationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # --- VISION PRODUIT : Temps Réel (WebSockets) ---
    background_tasks.add_task(manager.broadcast_to_squad, squad_id, {"type": "REFRESH_SQUAD", "action": "JOIN"})

    # --- Notifications (ton code conservé à 100%) ---
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    declined_participants = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == actual_apero_id,
        AperoParticipant.status == ParticipationStatus.DECLINED
    ).all()
    declined_ids = [p.user_id for p in declined_participants]

    target_tokens = [
        m.push_token for m in squad.members
        if m.id != current_user.id and m.id not in declined_ids and m.push_token
    ]

    background_tasks.add_task(
        send_push_notifications,
        tokens=target_tokens,
        title="🚀 UN SOIVARD DE PLUS !",
        body=f"{current_user.username} a ramené sa fraise ! Tournée générale !"
    )

    return {"message": "Tu es au Bar ! 🍻", "bonus": total_gained}


# Endpoint 2 : Décliner (La Piscine)
@router.post("/{squad_id}/beer-calls/{apero_id}/decline/")
async def decline_beer_call(
        squad_id: int,
        background_tasks: BackgroundTasks,
        apero_id: str,
        decline_data: AperoDecline,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    actual_apero_id = int(apero_id.replace("bc_", ""))
    try:
        decline_beer_call_service(db, current_user, squad_id, actual_apero_id, decline_data.excuse)
    except ParticipationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # --- VISION PRODUIT : Temps Réel (WebSockets) ---
    background_tasks.add_task(manager.broadcast_to_squad, squad_id, {"type": "REFRESH_SQUAD", "action": "DECLINE"})

    # NOTIF : Uniquement ceux qui ont rejoint le Bar (JOINED)
    squad = db.query(Squad).filter(Squad.id == squad_id).first()
    apero = db.query(Apero).filter(Apero.id == actual_apero_id).first()

    joined_participants = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == actual_apero_id,
        AperoParticipant.status == ParticipationStatus.JOINED
    ).all()

    target_tokens = [
        p.user.push_token for p in joined_participants
        if p.user_id != current_user.id and p.user.push_token
    ]

    location = apero.location_name or "inconnu"
    background_tasks.add_task(
        send_push_notifications,
        tokens=target_tokens,
        title="🤡 ALERTE FRAGILE !",
        body=f"{current_user.username} s'est dégonflé pour {location}... Tu paieras le triple la prochaine fois !"
    )

    return {"message": "Plouf ! Direction la piscine. 🌊", "bonus": 15}


@router.get("/{squad_id}/beer-calls/{beer_call_id}/worlds", response_model=WorldsResponse)
def get_beer_call_worlds(
        squad_id: int,
        beer_call_id: str,
        request: Request,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    from sqlalchemy.orm import joinedload

    actual_apero_id = int(beer_call_id.replace("bc_", ""))

    # 1. Vérifications d'usage optimisées (Zero N+1)
    squad = db.query(Squad).options(
        joinedload(Squad.members)
    ).filter(Squad.id == squad_id).first()
    
    if not squad or current_user not in squad.members:
        raise HTTPException(status_code=403, detail="Accès refusé.")

    try:
        get_apero_for_squad(db, squad_id, actual_apero_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    # 2. Récupérer tous les participants avec l'User pré-chargé (Eager Loading)
    participants_db = db.query(AperoParticipant).options(
        joinedload(AperoParticipant.user)
    ).filter(AperoParticipant.apero_id == actual_apero_id).all()

    reaction_states = get_excuse_reaction_states(db, actual_apero_id, current_user.id)

    bar_participants = []
    piscine_participants = []
    responded_user_ids = set()

    # 3. Répartir les gens dans le Bar ou la Piscine
    for p in participants_db:
        responded_user_ids.add(p.user_id)
        user = p.user

        if p.status == ParticipationStatus.JOINED:
            bar_participants.append({
                "user_id": f"u_{user.id}",
                "username": user.username,
                "avatar_config": user.avatar_config or {},
                "avatar_sprites": avatar_sprites_for(user),
                "proof_photo_url": ("/" + p.photo_path.lstrip("/")) if p.photo_path else None,
                "joined_at": datetime.now(timezone.utc)
            })
        elif p.status == ParticipationStatus.DECLINED:
            piscine_participants.append({
                "user_id": f"u_{user.id}",
                "username": user.username,
                "avatar_config": user.avatar_config or {},
                "avatar_sprites": avatar_sprites_for(user),
                "excuse": p.excuse,
                "declined_at": datetime.now(timezone.utc),
                "reactions": reaction_states.get(p.id, {"counts": {}, "mine": None}),
            })

    # 4. Trouver les Fantômes (Le Dodo) sans requêtes SQL additionnelles
    dodo_participants = []
    for member in squad.members:
        if member.id not in responded_user_ids:
            dodo_participants.append({
                "user_id": f"u_{member.id}",
                "username": member.username,
                "avatar_config": member.avatar_config or {},
                "avatar_sprites": avatar_sprites_for(member),
            })

    # 5. Renvoyer le JSON parfaitement formaté pour la 3D
    return {
        "worlds": {
            "bar": {
                "name": "Le Bar",
                "theme_color": "#D97706",
                "participants": bar_participants
            },
            "piscine": {
                "name": "La Piscine",
                "theme_color": "#06B6D4",
                "participants": piscine_participants
            },
            "dodo": {
                "name": "Le Dodo",
                "theme_color": "#7C3AED",
                "participants": dodo_participants
            }
        }
    }


@router.post(
    "/{squad_id}/beer-calls/{beer_call_id}/worlds/piscine/{target_user_id}/reaction",
    response_model=ExcuseReactionState,
)
def react_to_excuse(
        squad_id: int,
        beer_call_id: str,
        target_user_id: str,
        reaction_data: ExcuseReactionUpdate,
        background_tasks: BackgroundTasks,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    actual_apero_id = _parse_apero_id(beer_call_id)
    target_id = _parse_reaction_target_id(target_user_id)

    try:
        state = toggle_excuse_reaction(
            db,
            current_user,
            squad_id,
            actual_apero_id,
            target_id,
            reaction_data.reaction,
            reaction_data.operation_id,
        )
    except ParticipationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Invalidation temps réel existante, sans push ni contenu privé :
    # les autres membres de la squad rechargent les compteurs de la Piscine.
    background_tasks.add_task(
        manager.broadcast_to_squad,
        squad_id,
        {"type": "REFRESH_SQUAD", "action": "REACTION"},
    )
    return state


@router.get("/{squad_id}/member-locations", response_model=List[MemberLocationResponse])
def get_member_locations(
        squad_id: int,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    try:
        return get_squad_member_locations(db, squad_id, current_user.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


def _parse_entity_id(value: str, prefix: str, label: str) -> int:
    try:
        return int(value.replace(prefix, ""))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Identifiant {label} invalide") from exc


def _comment_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/{squad_id}/beer-calls/{beer_call_id}/photos/{photo_owner_id}/comments",
    response_model=list[PhotoCommentOut],
)
def get_photo_comments(
        squad_id: int,
        beer_call_id: str,
        photo_owner_id: str,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_entity_id(beer_call_id, "bc_", "d'apéro")
    owner_id = _parse_entity_id(photo_owner_id, "u_", "de propriétaire")
    try:
        return list_photo_comments(db, squad_id, apero_id, owner_id, current_user)
    except (PermissionError, LookupError, ValueError) as exc:
        raise _comment_http_error(exc) from exc


@router.post(
    "/{squad_id}/beer-calls/{beer_call_id}/photos/{photo_owner_id}/comments",
    response_model=PhotoCommentOut,
    status_code=201,
)
def post_photo_comment(
        squad_id: int,
        beer_call_id: str,
        photo_owner_id: str,
        payload: PhotoCommentCreate,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_entity_id(beer_call_id, "bc_", "d'apéro")
    owner_id = _parse_entity_id(photo_owner_id, "u_", "de propriétaire")
    try:
        return create_photo_comment(db, squad_id, apero_id, owner_id, current_user, payload.content)
    except (PermissionError, LookupError, ValueError) as exc:
        raise _comment_http_error(exc) from exc


@router.delete(
    "/{squad_id}/beer-calls/{beer_call_id}/comments/{comment_id}",
    status_code=204,
)
def remove_photo_comment(
        squad_id: int,
        beer_call_id: str,
        comment_id: int,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    apero_id = _parse_entity_id(beer_call_id, "bc_", "d'apéro")
    try:
        delete_photo_comment(db, squad_id, apero_id, comment_id, current_user)
    except (PermissionError, LookupError, ValueError) as exc:
        raise _comment_http_error(exc) from exc
    return None
