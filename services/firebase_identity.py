"""Identité Firebase : session locale (émulateur) ou jeton custom production.

En local/test, le module remplace le snapshot ACL puis délivre un jeton non
signé accepté par l'émulateur. En production, il signe un jeton custom avec le
service account existant (application Admin dédiée) et n'écrit aucun ACL : les
règles RTDB production actuelles sont ouvertes pour les messages de chat.
Toute configuration incomplète échoue fermée (`FirebaseIdentityUnavailable`).
"""

import base64
import json
import os
import threading
import time
from typing import Any, Dict

import firebase_admin
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials, db as firebase_db
from sqlalchemy import text
from sqlalchemy.orm import Session

from models.apero import Apero
from models.squad import squad_members
from models.user import User

LOCAL_PROJECT_ID = "demo-beercall-local"
_LOCAL_APP_NAME = "beercall-identity-local"
_PROD_APP_NAME = "beercall-identity-prod"
_LEASE_MS = 60_000
_PROD_LEASE_MAX_MS = 55 * 60 * 1000
_ALLOWED_SQL_STATES = {"local", "test"}  # E2E isolé : mode local explicite, production toujours refusée par les autres gardes.

_lock = threading.Lock()


class FirebaseIdentityUnavailable(RuntimeError):
    """La session Firebase locale ne peut pas être délivrée."""


class _LocalNoopCredential(credentials.Base):
    """Aucun credential réel en mode émulateur ; le SDK RTDB utilise le jeton
    administrateur de l'émulateur quand l'URL est HTTP locale."""

    def get_access_token(self) -> None:
        return None


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _require_local_config() -> None:
    if _env("APP_ENV") not in _ALLOWED_SQL_STATES:
        raise FirebaseIdentityUnavailable("Firebase identity available only in APP_ENV=local.")
    if _env("FIREBASE_LOCAL_MODE").lower() not in {"1", "true", "yes"}:
        raise FirebaseIdentityUnavailable("FIREBASE_LOCAL_MODE is not enabled.")
    if _env("FIREBASE_PROJECT_ID") != LOCAL_PROJECT_ID:
        raise FirebaseIdentityUnavailable("Unexpected Firebase local project.")
    if _env("FIREBASE_AUTH_EMULATOR_HOST") != "firebase:9099":
        raise FirebaseIdentityUnavailable("Unexpected Firebase Auth emulator host.")
    if _env("FIREBASE_DATABASE_EMULATOR_HOST") != "firebase:9000":
        raise FirebaseIdentityUnavailable("Unexpected Firebase RTDB emulator host.")
    # Aucun credential de production ne doit être chargé dans ce mode.
    if _env("FIREBASE_CREDENTIALS_PATH") or _env("GOOGLE_APPLICATION_CREDENTIALS"):
        raise FirebaseIdentityUnavailable("Production credentials are forbidden in local mode.")


def _local_intent() -> bool:
    """Vrai dès qu'un marqueur local/test est présent, sans repli prod."""
    if _env("APP_ENV").lower() in _ALLOWED_SQL_STATES:
        return True
    if _env("FIREBASE_LOCAL_MODE").lower() in {"1", "true", "yes"}:
        return True
    if _env("FIREBASE_AUTH_EMULATOR_HOST") or _env("FIREBASE_DATABASE_EMULATOR_HOST"):
        return True
    return _env("FIREBASE_PROJECT_ID") == LOCAL_PROJECT_ID


def _require_prod_config() -> str:
    """Valide la configuration production et renvoie le chemin du credential."""
    if _local_intent():
        raise FirebaseIdentityUnavailable("Local Firebase mode is active.")
    url = _env("FIREBASE_DATABASE_URL")
    if not url.startswith("https://"):
        raise FirebaseIdentityUnavailable("Production RTDB URL is missing or invalid.")
    path = _env("FIREBASE_CREDENTIALS_PATH") or _env("GOOGLE_APPLICATION_CREDENTIALS")
    if not path or not os.path.isfile(path):
        raise FirebaseIdentityUnavailable("Production Firebase credentials are absent.")
    return path


def _prod_app() -> Any:
    _require_prod_config()
    try:
        return firebase_admin.get_app(_PROD_APP_NAME)
    except ValueError:
        pass
    with _lock:
        try:
            return firebase_admin.get_app(_PROD_APP_NAME)
        except ValueError:
            return firebase_admin.initialize_app(
                credentials.Certificate(_require_prod_config()),
                name=_PROD_APP_NAME,
            )


def _identity_app() -> Any:
    _require_local_config()
    try:
        return firebase_admin.get_app(_LOCAL_APP_NAME)
    except ValueError:
        pass
    with _lock:
        try:
            return firebase_admin.get_app(_LOCAL_APP_NAME)
        except ValueError:
            return firebase_admin.initialize_app(
                _LocalNoopCredential(),
                options={
                    "projectId": LOCAL_PROJECT_ID,
                    "databaseURL": f"http://firebase:9000/?ns={LOCAL_PROJECT_ID}",
                    # Borne par requête du client Admin local. Les retries du
                    # SDK peuvent dépasser ce délai ; ce n'est pas une borne
                    # totale de la requête applicative.
                    "httpTimeout": 5,
                },
                name=_LOCAL_APP_NAME,
            )


def _snapshot_for_user(db: Session, user_id: int, sql_expires_ms: int) -> Dict[str, Any]:
    # Timeout de verrou local à la transaction PostgreSQL uniquement. Aucun
    # réglage global, aucun effet SQLite/incompatible.
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '2s'"))

    # Le verrou SQL sérialise les renouvellements d'un même utilisateur : un
    # snapshot plus ancien ne peut pas écraser un snapshot plus récent.
    locked = db.query(User).filter(User.id == user_id).with_for_update().first()
    if not locked:
        raise LookupError("Utilisateur introuvable.")

    squad_rows = db.query(squad_members.c.squad_id).filter(
        squad_members.c.user_id == locked.id,
    ).all()
    squad_ids = [int(row[0]) for row in squad_rows]

    aperos: Dict[str, Dict[str, bool]] = {str(squad_id): {} for squad_id in squad_ids}
    if squad_ids:
        apero_rows = db.query(Apero.id, Apero.squad_id).filter(
            Apero.squad_id.in_(squad_ids),
        ).all()
        for apero_id, squad_id in apero_rows:
            aperos.setdefault(str(squad_id), {})[f"bc_{int(apero_id)}"] = True

    now_ms = int(time.time() * 1000)
    valid_until_ms = min(now_ms + _LEASE_MS, int(sql_expires_ms))
    if valid_until_ms <= now_ms:
        raise FirebaseIdentityUnavailable("SQL token is too close to expiration.")

    return {
        # Pseudo public nécessaire pour empêcher un client de s'attribuer un
        # autre username que celui du profil SQL.
        "username": str(locked.username),
        "squads": {str(squad_id): True for squad_id in squad_ids},
        "aperos": aperos,
        "valid_until_ms": valid_until_ms,
    }


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unsigned_local_custom_token(uid: str) -> str:
    """Custom token non signé accepté uniquement par l'émulateur Auth local."""
    now = int(time.time())
    header = {"alg": "none", "typ": "JWT"}
    payload = {
        "uid": uid,
        "sub": uid,
        "iss": "beercall-local-emulator",
        # Firebase custom tokens use this protocol audience, even in the
        # emulator. The target project is selected by the local Auth instance.
        "aud": "https://identitytoolkit.googleapis.com/google.identity.identitytoolkit.v1.IdentityToolkit",
        "iat": now,
        "exp": now + 3600,
    }
    return ".".join((
        _b64url(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")),
        _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")),
        "",
    ))


def issue_local_firebase_token(db: Session, user: User, sql_expires_ms: int) -> Dict[str, Any]:
    """Remplace le snapshot ACL complet puis délivre le token local.

    L'écriture ACL et le verrou SQL précèdent la délivrance du token : si elle
    échoue, aucun token n'est retourné et le chat reste fermé.
    """
    _require_local_config()

    try:
        app = _identity_app()
        snapshot = _snapshot_for_user(db, user.id, sql_expires_ms)
        firebase_db.reference(f"acl/users/{int(user.id)}", app=app).set(snapshot)
        # L'écriture ACL peut avoir duré : ne jamais délivrer une lease déjà
        # expirée, même si le snapshot SQL était valide au départ.
        if int(time.time() * 1000) >= int(snapshot["valid_until_ms"]):
            raise FirebaseIdentityUnavailable("Lease expired before token delivery.")
    except Exception as exc:
        db.rollback()
        if isinstance(exc, (FirebaseIdentityUnavailable, LookupError)):
            raise
        raise FirebaseIdentityUnavailable("ACL Firebase locale indisponible.") from exc
    else:
        db.commit()

    uid = str(int(user.id))
    return {
        "custom_token": _unsigned_local_custom_token(uid),
        "uid": uid,
        "valid_until_ms": snapshot["valid_until_ms"],
    }


def issue_prod_firebase_token(user: User, sql_expires_ms: int) -> Dict[str, Any]:
    """Signe un jeton custom production pour l'utilisateur SQL courant.

    Aucun ACL n'est écrit : les règles production des messages de chat sont
    ouvertes (`.read`/`.write = true`) et n'utilisent pas `acl/users`. Le jeton
    signé porte uniquement l'uid SQL ; la lease ne dépasse ni le JWT SQL ni la
    validité du jeton custom.
    """
    _require_prod_config()
    uid = str(int(user.id))
    now_ms = int(time.time() * 1000)
    valid_until_ms = min(int(sql_expires_ms), now_ms + _PROD_LEASE_MAX_MS)
    if valid_until_ms <= now_ms:
        raise FirebaseIdentityUnavailable("SQL token is too close to expiration.")
    try:
        raw_token = firebase_auth.create_custom_token(uid, app=_prod_app())
        custom_token = (
            raw_token.decode("utf-8")
            if isinstance(raw_token, (bytes, bytearray))
            else str(raw_token)
        )
    except FirebaseIdentityUnavailable:
        raise
    except Exception as exc:
        raise FirebaseIdentityUnavailable(
            "Production Firebase token is unavailable."
        ) from exc
    if not custom_token:
        raise FirebaseIdentityUnavailable("Production Firebase token is empty.")
    return {
        "custom_token": custom_token,
        "uid": uid,
        "valid_until_ms": valid_until_ms,
    }


def issue_firebase_token(db: Session, user: User, sql_expires_ms: int) -> Dict[str, Any]:
    """Choisit le mode local/test ou production, sans repli silencieux."""
    if _local_intent():
        return issue_local_firebase_token(db, user, sql_expires_ms)
    return issue_prod_firebase_token(user, sql_expires_ms)
