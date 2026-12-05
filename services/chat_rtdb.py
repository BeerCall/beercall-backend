"""Lecture RTDB serveur partagée — réactions chat et futurs messages.

Un seul point d'entrée, `read_chat_message`, utilisé par les notifications de
réaction et par la future notification de nouveaux messages. Le mode est choisi
par la configuration, jamais par un client :

- local/test : émulateur interne, garde `firebase_identity._require_local_config()`,
  `access_token=owner` (voie Admin locale) ;
- production : URL RTDB publique HTTPS + credential service account, OAuth2
  Google mis en cache, requête REST bornée (3 s au total, 0 retry, 0 redirect,
  256 Kio maximum) ;
- toute configuration incomplète ou incohérente échoue en `ChatRtdbUnavailable`
  (le routeur répond 503), sans repli local/prod.

Le contenu lu n'est jamais journalisé. Les chemins sont construits uniquement à
partir d'identifiants validés ; aucun chemin arbitraire n'est accepté.
"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

from services import firebase_identity

LOCAL_RTDB_URL = "http://firebase:9000"
READ_DEADLINE_SECONDS = 3.0
MAX_READ_BYTES = 262_144
TOKEN_DEADLINE_SECONDS = 2.0
TOKEN_REFRESH_MARGIN_SECONDS = 60
RTDB_SCOPES = (
    "https://www.googleapis.com/auth/firebase.database",
    "https://www.googleapis.com/auth/userinfo.email",
)
_JSON_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LOCAL_APP_ENVS = frozenset({"local", "test"})
_DEMO_PROJECT_ID = "demo-beercall-local"
_ALLOWED_HOST_SUFFIXES = (".firebaseio.com", ".firebasedatabase.app")

_credentials_lock = threading.Lock()
_credentials: service_account.Credentials | None = None
_refresh_lock = threading.Lock()
# google.auth.transport.requests.Request utilise 120 s par défaut. On impose
# explicitement le sous-budget du refresh ; aucun retry n'est ajouté.
_google_request = functools.partial(
    GoogleAuthRequest(), timeout=TOKEN_DEADLINE_SECONDS,
)


class ChatRtdbUnavailable(RuntimeError):
    """Lecture RTDB serveur indisponible : la requête peut être retentée."""


@dataclass(frozen=True)
class ChatMessageSnapshot:
    """Vue minimale et validée d'un message de chat RTDB.

    `reactions` est normalisé en dict `actor_id -> reaction_id`. `text` et
    `timestamp` sont exposés pour la feature D, jamais journalisés ici.
    """

    author_id: int
    text: str | None
    reactions: Mapping[str, str]
    timestamp: float | None


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _credential_path() -> str:
    return _env("FIREBASE_RTDB_CREDENTIALS_PATH") or _env("FIREBASE_CREDENTIALS_PATH")


def _local_intent() -> bool:
    if _env("APP_ENV").lower() in _LOCAL_APP_ENVS:
        return True
    if _env("FIREBASE_LOCAL_MODE").lower() in {"1", "true", "yes"}:
        return True
    if _env("FIREBASE_AUTH_EMULATOR_HOST") or _env("FIREBASE_DATABASE_EMULATOR_HOST"):
        return True
    return _env("FIREBASE_PROJECT_ID") == _DEMO_PROJECT_ID


def _mode() -> str:
    """local, prod ou off ; incohérence explicite => indisponible (503)."""
    url = _env("FIREBASE_DATABASE_URL")
    credential = _credential_path()
    local = _local_intent()

    if local:
        if url or credential:
            raise ChatRtdbUnavailable("Configuration RTDB locale et production incohérente")
        return "local"
    if url and credential:
        return "prod"
    if url or credential:
        raise ChatRtdbUnavailable("Configuration RTDB production incomplète")
    return "off"


def _message_path(squad_id: int, beer_call_id: int | None, message_id: str) -> str:
    if not isinstance(squad_id, int) or isinstance(squad_id, bool) or squad_id <= 0:
        raise ValueError("squad_id invalide")
    if beer_call_id is not None:
        if (not isinstance(beer_call_id, int) or isinstance(beer_call_id, bool)
                or beer_call_id <= 0):
            raise ValueError("beer_call_id invalide")
    if not isinstance(message_id, str) or not _SEGMENT.fullmatch(message_id):
        raise ValueError("message_id invalide")
    # Le client nomme l'apéro `bc_<id>` dans l'URL et dans RTDB.
    if beer_call_id is None:
        return f"squads/{squad_id}/messages/{message_id}"
    return f"squads/{squad_id}/beer-calls/bc_{beer_call_id}/messages/{message_id}"


def _reaction_map(value: object) -> dict[str, str]:
    """Firebase REST rend les clés entières denses comme tableau : [None,'tchin']."""
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = ((str(index), item) for index, item in enumerate(value))
    else:
        return {}
    return {str(key): item for key, item in items if isinstance(item, str)}


def _snapshot(payload: object) -> ChatMessageSnapshot | None:
    if not isinstance(payload, dict):
        return None
    raw_author = payload.get("userId")
    try:
        author_id = int(str(raw_author))
    except (TypeError, ValueError):
        return None
    text = payload.get("text")
    if not isinstance(text, str):
        text = None
    raw_timestamp = payload.get("timestamp")
    timestamp = (
        float(raw_timestamp)
        if isinstance(raw_timestamp, (int, float)) and not isinstance(raw_timestamp, bool)
        else None
    )
    return ChatMessageSnapshot(
        author_id=author_id,
        text=text,
        reactions=_reaction_map(payload.get("reactions")),
        timestamp=timestamp,
    )


def _rtdb_credentials() -> service_account.Credentials:
    global _credentials
    with _credentials_lock:
        if _credentials is not None:
            return _credentials
        path = _credential_path()
        if not path or not os.path.isfile(path):
            raise ChatRtdbUnavailable("Credential RTDB production absent")
        try:
            _credentials = service_account.Credentials.from_service_account_file(
                path, scopes=RTDB_SCOPES,
            )
        except Exception as exc:
            raise ChatRtdbUnavailable("Credential RTDB production invalide") from exc
        return _credentials


def _project_id() -> str:
    project_id = getattr(_rtdb_credentials(), "project_id", None)
    if not isinstance(project_id, str) or not project_id:
        raise ChatRtdbUnavailable("Projet RTDB production indeterminable")
    return project_id


def _prod_base_url() -> str:
    raw = _env("FIREBASE_DATABASE_URL")
    if not raw:
        raise ChatRtdbUnavailable("URL RTDB production absente")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ChatRtdbUnavailable("URL RTDB production invalide") from exc
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ChatRtdbUnavailable("URL RTDB production invalide")
    if port not in (None, 443):
        raise ChatRtdbUnavailable("URL RTDB production invalide")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ChatRtdbUnavailable("URL RTDB production invalide")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not any(host.endswith(suffix) for suffix in _ALLOWED_HOST_SUFFIXES):
        raise ChatRtdbUnavailable("Hôte RTDB production invalide")
    project_id = _project_id()
    if project_id == _DEMO_PROJECT_ID:
        raise ChatRtdbUnavailable("Projet RTDB de démonstration refusé en production")
    if not (host == f"{project_id}.firebaseio.com"
            or host.startswith(f"{project_id}-")):
        raise ChatRtdbUnavailable("URL RTDB et projet du credential incohérents")
    return f"https://{host}"


def _token_is_fresh(credential: service_account.Credentials) -> bool:
    # google-auth stocke `expiry` en datetime NAÏF UTC (google.auth._helpers.utcnow()).
    # Comparer dans le même référentiel naïf ; accepter aussi un expiry aware par
    # prudence, sans jamais laisser un TypeError forcer un refresh à chaque appel.
    if not credential.token:
        return False
    if credential.expiry is None:
        # Sémantique google-auth : sans expiry, le token n'expire pas.
        return True
    expiry = credential.expiry
    if expiry.tzinfo is not None:
        expiry = expiry.astimezone(timezone.utc).replace(tzinfo=None)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        remaining = (expiry - now).total_seconds()
    except TypeError:
        return False
    return remaining > TOKEN_REFRESH_MARGIN_SECONDS


def _token_blocking() -> str:
    credential = _rtdb_credentials()
    if _token_is_fresh(credential):
        return credential.token
    # Single-flight : si un refresh est déjà en cours, on échoue vite au lieu
    # d'empiler des threads qui attendraient le même verrou.
    if not _refresh_lock.acquire(blocking=False):
        raise ChatRtdbUnavailable("Rafraîchissement du token RTDB déjà en cours")
    try:
        if _token_is_fresh(credential):
            return credential.token
        credential.refresh(_google_request)
        if not credential.token:
            raise ChatRtdbUnavailable("Token RTDB production absent")
        return credential.token
    except ChatRtdbUnavailable:
        raise
    except Exception as exc:
        raise ChatRtdbUnavailable("Token RTDB production indisponible") from exc
    finally:
        _refresh_lock.release()


async def _prod_token() -> str:
    try:
        async with asyncio.timeout(TOKEN_DEADLINE_SECONDS):
            return await asyncio.to_thread(_token_blocking)
    except ChatRtdbUnavailable:
        raise
    except TimeoutError as exc:
        raise ChatRtdbUnavailable("Token RTDB production expiré") from exc
    except Exception as exc:
        raise ChatRtdbUnavailable("Token RTDB production indisponible") from exc


async def _bounded_get_json(
        url: str, *, headers: Mapping[str, str],
        params: Mapping[str, str] | None = None) -> object:
    body = bytearray()
    try:
        async with asyncio.timeout(READ_DEADLINE_SECONDS):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(READ_DEADLINE_SECONDS),
                follow_redirects=False,
                trust_env=False,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as client:
                async with client.stream(
                        "GET", url, headers=headers, params=params) as response:
                    if response.status_code != 200:
                        raise ChatRtdbUnavailable(
                            f"Réponse RTDB inattendue ({response.status_code})"
                        )
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_READ_BYTES:
                            raise ChatRtdbUnavailable("Réponse RTDB trop volumineuse")
            return json.loads(bytes(body).decode("utf-8") or "null")
    except ChatRtdbUnavailable:
        raise
    except Exception as exc:
        # Timeout, HTTP, décodage ou JSON invalide : tout échec est fail-closed.
        # CancelledError n'hérite pas d'Exception et n'est donc pas avalé ici.
        raise ChatRtdbUnavailable("Lecture RTDB indisponible") from exc


async def _read_local(path: str) -> object:
    try:
        firebase_identity._require_local_config()
    except Exception as exc:
        raise ChatRtdbUnavailable("Mode RTDB local indisponible") from exc
    return await _bounded_get_json(
        f"{LOCAL_RTDB_URL}/{path}.json",
        headers=_JSON_HEADERS,
        params={
            "ns": firebase_identity.LOCAL_PROJECT_ID,
            "access_token": "owner",
        },
    )


async def _read_prod(path: str) -> object:
    # Deadline totale de 3 s : configuration, token OAuth2 et requête REST.
    try:
        async with asyncio.timeout(READ_DEADLINE_SECONDS):
            base_url = _prod_base_url()
            token = await _prod_token()
            headers = {**_JSON_HEADERS, "Authorization": f"Bearer {token}"}
            return await _bounded_get_json(f"{base_url}/{path}.json", headers=headers)
    except ChatRtdbUnavailable:
        raise
    except TimeoutError as exc:
        raise ChatRtdbUnavailable("Lecture RTDB production expirée") from exc


async def read_chat_message(squad_id: int, beer_call_id: int | None,
                            message_id: str) -> ChatMessageSnapshot | None:
    """Lit un message de chat et renvoie une vue minimale validée.

    Signature stable pour les réactions et la feature D. Lève `ValueError` si
    les identifiants sont invalides, `ChatRtdbUnavailable` si le transport ou la
    configuration est indisponible. Aucun retry, aucun redirect.
    """
    path = _message_path(squad_id, beer_call_id, message_id)
    mode = _mode()
    if mode == "local":
        payload = await _read_local(path)
    elif mode == "prod":
        payload = await _read_prod(path)
    else:
        raise ChatRtdbUnavailable("RTDB serveur non configuré")
    return _snapshot(payload)
