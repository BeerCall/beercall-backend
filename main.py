import os
import asyncio
import mimetypes
from contextlib import asynccontextmanager
from dotenv import load_dotenv

# Charger les variables d'environnement du fichier .env
load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

# StaticFiles s'appuie sur le mimetypes standard : sans cet enregistrement,
# un GLB est servi en application/octet-stream par certains interpréteurs.
mimetypes.add_type("model/gltf-binary", ".glb")

from api.v1.squads import router as squad_router
from api.v1.users import router as user_router
from api.v1.games import router as games_router
from api.v1.invitations import router as invitations_router
from api.v1.reactions import router as reactions_router
from api.v1.chat_messages import router as chat_messages_router
from api.v1.bardex import router as bardex_router
from db.database import Base
from db.database import engine, SessionLocal
from models import gamification
from services.avatar_catalog import CatalogError, build_catalog
from services.avatar_catalog_sync import sync_catalog
from services.bardex_catalog import DEFAULT_DATA_DIR as BARDEX_DATA_DIR
from services.bardex_catalog import sync_catalog as sync_bardex_catalog

from api.v1.health import router as health_router

import logging
from datetime import datetime, timezone

from core.realtime_relay import realtime_relay_loop

# Uvicorn configures its own loggers, not the application root logger.
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Démarrage du serveur Beer Call et synchronisation du catalogue...")
    db = SessionLocal()

    try:
        catalog = build_catalog()
        report = sync_catalog(db, catalog)
        db.commit()
        logger.info("catalogue synchronisé : %s", report.counts)
    except CatalogError as error:
        db.rollback()
        logger.error("catalogue indisponible au démarrage : %s", error)

    try:
        for report in sync_bardex_catalog(
            db, sorted(BARDEX_DATA_DIR.glob("*.json"))
        ):
            logger.info("catalogue Bardex synchronisé : %s", report)
    except Exception as error:  # catalogue non critique : le serveur démarre quand même
        db.rollback()
        logger.error("catalogue Bardex indisponible au démarrage : %s", error)

    BADGES = [
        # --- LES CLASSIQUES (Présence) ---
        {"id": "BAPTEME", "name": "Le Baptême", "description": "1er apéro rejoint", "icon": "👼"},
        {"id": "HABITUE", "name": "L'Habitué", "description": "10 apéros rejoints", "icon": "🍻"},
        {"id": "PILIER", "name": "Le Pilier de Comptoir", "description": "50 apéros rejoints", "icon": "🗿"},
        {"id": "LEGENDE", "name": "La Légende", "description": "100 apéros rejoints", "icon": "👑"},

        # --- LES ANIMATEURS (Création) ---
        {"id": "ETINCELLE", "name": "L'Étincelle", "description": "1er apéro créé", "icon": "⚡"},
        {"id": "RABATTEUR", "name": "Le Rabatteur", "description": "10 apéros créés", "icon": "📢"},
        {"id": "AUBERGISTE", "name": "L'Aubergiste", "description": "50 apéros créés", "icon": "🍺"},
        {"id": "DIEU_FETE", "name": "Dieu de la Fête", "description": "100 apéros créés", "icon": "🎆"},

        # --- LA VITESSE (Réactivité) ---
        {"id": "SNIPER", "name": "Le Sniper", "description": "A rejoint en < 10s", "icon": "🎯"},
        {"id": "LUCKY_LUKE", "name": "Lucky Luke", "description": "Présence validée en < 30s", "icon": "⏱️"},
        {"id": "INCRUSTE", "name": "L'Incruste", "description": "A rejoint en < 3 min", "icon": "🥷"},
        {"id": "RETARDATAIRE", "name": "Le Retardataire", "description": "A rejoint dans les 10 dernières minutes",
         "icon": "🐌"},

        # --- LES SÉRIES (Rétention / Streaks) ---
        {"id": "MARATHONIEN", "name": "Le Marathonien", "description": "Présent 3 apéros de suite", "icon": "🏃‍♂️"},
        {"id": "INCREVABLE", "name": "L'Increvable", "description": "Présent 10 apéros de suite", "icon": "🧟‍♂️"},

        # --- LE TROLL & LE CHAMBRAGE ---
        {"id": "FAUSSAIRE", "name": "Le Faussaire", "description": "Triche avérée 3 fois", "icon": "🤥"},
        {"id": "ENNEMI_PUBLIC", "name": "Ennemi Public", "description": "Triche avérée 10 fois", "icon": "🦹‍♂️"},
        {"id": "NAGEUR", "name": "Le Nageur", "description": "A esquivé 5 apéros (La Piscine)", "icon": "🏊"},
        {"id": "CASANIER", "name": "Le Casanier", "description": "A décliné avec excuse 5 fois", "icon": "🏠"},
        {"id": "SOMNAMBULE", "name": "Le Somnambule", "description": "A fait le mort 10 fois (Le Dodo)", "icon": "👻"},
        {"id": "REVENANT", "name": "Le Revenant", "description": "Retour au Bar après 10 absences", "icon": "🧟"},

        # --- BOUTIQUE & ÉVÉNEMENTS ---
        {"id": "FLAMBEUR", "name": "Le Flambeur", "description": "A acheté un objet à 5000 capsules", "icon": "💸"},
        {"id": "PADDOCK_MASTER", "name": "Maître du Paddock",
         "description": "Possède un accessoire des 11 écuries F1 (Cadillac & Audi incluses !)", "icon": "🏎️"},
        {"id": "FASHION_VICTIM", "name": "Fashion Victim", "description": "Possède 10 skins différents", "icon": "👗"},
        {"id": "REMI_SANS_AMIS", "name": "rémi sans amis", "description": "Seul participant à un apéro", "icon": "🍺"},
        {"id": "FLOP_PERSONNE_N_EST_VENU", "name": "flop, personne n'est venu", "description": "Apéro programmé sans participant", "icon": "🫥"}
    ]

    for b in BADGES:
        existing_badge = db.query(gamification.Badge).filter(gamification.Badge.id == b["id"]).first()
        if not existing_badge:
            new_badge = gamification.Badge(**b)
            db.add(new_badge)
    db.commit()

    db.close()

    # --- Démarrage du Realtime Relay ---
    relay_stop_event = asyncio.Event()
    relay_task = asyncio.create_task(realtime_relay_loop(relay_stop_event))

    yield

    relay_stop_event.set()
    await relay_task
    
    logger.info("🛑 Arrêt du serveur Beer Call. À la prochaine ! 🍻")


# Initialisation DB

app = FastAPI(title="Beer Call API", lifespan=lifespan)

# CONFIGURATION CORS - À placer IMPÉRATIVEMENT avant app.include_router
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],  # L'URL du Front (Vite par défaut)
    allow_credentials=True,
    allow_methods=["*"],  # Autorise OPTIONS, POST, GET, etc.
    allow_headers=["*"],  # Autorise Content-Type, Authorization, etc.
)

# Inclusion des routes
app.include_router(squad_router, prefix="/api/squads", tags=["Squads"])
app.include_router(invitations_router, prefix="/api/squads", tags=["Invitations"])
app.include_router(reactions_router, prefix="/api/squads", tags=["Reactions"])
app.include_router(chat_messages_router, prefix="/api/squads", tags=["Chat"])
app.include_router(games_router, prefix="/api/aperos", tags=["Games"])
app.include_router(user_router, prefix="/api/auth", tags=["Authentication"])
app.include_router(health_router, prefix="/api/health", tags=["Health"])
app.include_router(bardex_router, prefix="/api/bardex", tags=["Bardex"])

# S'assurer que le dossier existe pour éviter un crash au démarrage
os.makedirs("uploads/aperos", exist_ok=True)

# Exposer le dossier 'uploads' pour que le front puisse charger les images
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
app.mount("/models", StaticFiles(directory="static/models"), name="models")
