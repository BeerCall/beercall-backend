import json
import logging
import os
import uuid
import re
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from db.database import SessionLocal
from models.apero import Apero, AperoParticipant, AperoStatus, ParticipationStatus
from models.apero_invitation import AperoInvitation
from models.photo_comment import ProofPhotoComment
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from services.notifications import PushRetryableError, send_durable_push

logger = logging.getLogger(__name__)

SUPPORTED_PUSH_KINDS = frozenset({
    "photo_comment_v1",
    "apero_invitation_v1",
    "reaction_notify_v1",
    "chat_message_notify_v1",
})


class PushDispatchBusy(RuntimeError):
    """A concurrent consumer holds the event row; retry later without penalty."""


def _parse_utc(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _strict_positive_id(value: object) -> Optional[int]:
    if type(value) is int and value > 0:
        return value
    return None


_DECIMAL_ID_RE = re.compile(r"[1-9][0-9]{0,18}")


def _strict_positive_id_str(value: object) -> Optional[int]:
    """Identifiant positif encodé en chaîne décimale canonique (données FCM)."""
    if isinstance(value, str) and _DECIMAL_ID_RE.fullmatch(value):
        return int(value)
    return None


def _normalized(value: object) -> str:
    return str(value)


def _valid_rejected(rejected: object) -> bool:
    if not isinstance(rejected, dict):
        return False
    for key, value in rejected.items():
        if isinstance(key, int) and not isinstance(key, bool):
            normalized_key = key
        elif isinstance(key, str) and key.isdigit():
            normalized_key = int(key)
        else:
            return False
        if normalized_key <= 0 or not isinstance(value, str) or not value:
            return False
    return True


def _valid_envelope(payload: dict, event_id: object) -> Optional[dict]:
    """Return validated envelope fields, or None when the event must stay pending."""
    kind = payload.get("push_kind")
    if kind == "photo_comment_v1":
        return _valid_photo_envelope(payload, event_id)
    if kind == "apero_invitation_v1":
        return _valid_invitation_envelope(payload, event_id)
    if kind == "reaction_notify_v1":
        return _valid_reaction_envelope(payload, event_id)
    if kind == "chat_message_notify_v1":
        return _valid_chat_message_envelope(payload, event_id)
    return None


def _valid_photo_envelope(payload: dict, event_id: object) -> Optional[dict]:
    if payload.get("type") != "PHOTO_COMMENT" or payload.get("action") != "CREATE":
        return None
    if "push_recipients" not in payload or not isinstance(payload.get("push_recipients"), list):
        return None
    recipients = payload.get("push_recipients")
    validated_recipients = []
    for user_id in recipients:
        parsed = _strict_positive_id(user_id)
        if parsed is None:
            return None
        validated_recipients.append(parsed)
    if len(set(validated_recipients)) != len(validated_recipients):
        return None

    completed = payload.get("push_completed", [])
    if not isinstance(completed, list):
        return None
    validated_completed = []
    for user_id in completed:
        parsed = _strict_positive_id(user_id)
        if parsed is None:
            return None
        validated_completed.append(parsed)

    rejected = payload.get("push_rejected", {})
    if not _valid_rejected(rejected):
        return None

    completed_set = set(validated_completed)
    rejected_set = {int(key) for key in rejected}
    recipient_set = set(validated_recipients)
    if completed_set & rejected_set:
        return None
    if not completed_set <= recipient_set or not rejected_set <= recipient_set:
        return None

    not_after = _parse_utc(payload.get("push_not_after"))
    if not_after is None:
        return None

    message = payload.get("push_message")
    if not isinstance(message, dict):
        return None
    title = message.get("title")
    body = message.get("body")
    data = message.get("data")
    if not isinstance(title, str) or not title:
        return None
    if not isinstance(body, str) or not body:
        return None
    if not isinstance(data, dict):
        return None

    comment_id = _strict_positive_id(payload.get("comment_id"))
    beer_call_id = _strict_positive_id(payload.get("beer_call_id"))
    photo_owner_id = _strict_positive_id(payload.get("photo_owner_id"))
    if comment_id is None or beer_call_id is None or photo_owner_id is None:
        return None

    expected_data = {
        "type": "photo_comment",
        "comment_id": str(comment_id),
        "beer_call_id": str(beer_call_id),
        "photo_owner_id": str(photo_owner_id),
        "event_id": str(event_id),
    }
    for key, expected in expected_data.items():
        if _normalized(data.get(key)) != expected:
            return None

    return {
        "kind": "photo_comment_v1",
        "recipients": validated_recipients,
        "completed": validated_completed,
        "rejected": dict(rejected),
        "not_after": not_after,
        "title": title,
        "body": body,
        "data": data,
        "comment_id": comment_id,
        "beer_call_id": beer_call_id,
        "photo_owner_id": photo_owner_id,
    }


def _valid_invitation_envelope(payload: dict, event_id: object) -> Optional[dict]:
    """Closed apero_invitation_v1 envelope, independent from the photo one."""
    if payload.get("type") != "APERO_INVITATION" or payload.get("action") != "CREATE":
        return None
    recipients = payload.get("push_recipients")
    if not isinstance(recipients, list) or len(recipients) != 1:
        return None
    recipient_id = _strict_positive_id(recipients[0])
    if recipient_id is None:
        return None
    if _strict_positive_id(payload.get("push_recipient_id")) != recipient_id:
        return None

    completed = payload.get("push_completed", [])
    if not isinstance(completed, list):
        return None
    validated_completed = []
    for value in completed:
        parsed = _strict_positive_id(value)
        if parsed is None:
            return None
        validated_completed.append(parsed)
    rejected = payload.get("push_rejected", {})
    if not _valid_rejected(rejected):
        return None
    completed_set = set(validated_completed)
    rejected_set = {int(key) for key in rejected}
    recipient_set = {recipient_id}
    if completed_set & rejected_set:
        return None
    if not completed_set <= recipient_set or not rejected_set <= recipient_set:
        return None

    not_after = _parse_utc(payload.get("push_not_after"))
    if not_after is None:
        return None
    message = payload.get("push_message")
    if not isinstance(message, dict):
        return None
    title = message.get("title")
    body = message.get("body")
    data = message.get("data")
    if not isinstance(title, str) or not title:
        return None
    if not isinstance(body, str) or not body:
        return None
    if not isinstance(data, dict):
        return None

    apero_id = _strict_positive_id(payload.get("push_apero_id"))
    if apero_id is None:
        return None
    raw_invitation_id = payload.get("push_invitation_id")
    try:
        invitation_id = uuid.UUID(str(raw_invitation_id))
    except (TypeError, ValueError):
        return None
    expected_data = {
        "type": "apero_invitation",
        "event_id": str(event_id),
        "invitation_id": str(invitation_id),
    }
    for key, expected in expected_data.items():
        if _normalized(data.get(key)) != expected:
            return None

    return {
        "kind": "apero_invitation_v1",
        "recipients": [recipient_id],
        "completed": validated_completed,
        "rejected": dict(rejected),
        "not_after": not_after,
        "title": title,
        "body": body,
        "data": data,
        "apero_id": apero_id,
        "invitation_id": invitation_id,
        "recipient_id": recipient_id,
    }


def _valid_reaction_envelope(payload: dict, event_id: object) -> Optional[dict]:
    """Enveloppe fermée reaction_notify_v1 : un seul destinataire, texte neutre."""
    from services.excuse_reactions import LEGACY_REACTION_IDS, REACTION_IDS

    if payload.get("type") != "REACTION" or payload.get("action") != "CREATE":
        return None
    recipients = payload.get("push_recipients")
    if not isinstance(recipients, list) or len(recipients) != 1:
        return None
    recipient_id = _strict_positive_id(recipients[0])
    if recipient_id is None:
        return None
    target_kind = payload.get("target_kind")
    if target_kind not in {"chat_message", "excuse"}:
        return None
    target_ref = payload.get("target_ref")
    if not isinstance(target_ref, str) or not (1 <= len(target_ref) <= 128):
        return None
    reaction = payload.get("reaction_id")
    if reaction not in REACTION_IDS or reaction in LEGACY_REACTION_IDS:
        return None
    actor_id = _strict_positive_id(payload.get("actor_id"))
    if actor_id is None or actor_id == recipient_id:
        return None
    actor_username = payload.get("actor_username")
    if not isinstance(actor_username, str) or not (1 <= len(actor_username) <= 64):
        return None

    completed = payload.get("push_completed", [])
    if not isinstance(completed, list):
        return None
    validated_completed = []
    for value in completed:
        parsed = _strict_positive_id(value)
        if parsed is None:
            return None
        validated_completed.append(parsed)
    rejected = payload.get("push_rejected", {})
    if not _valid_rejected(rejected):
        return None
    completed_set = set(validated_completed)
    rejected_set = {int(key) for key in rejected}
    recipient_set = {recipient_id}
    if completed_set & rejected_set:
        return None
    if not completed_set <= recipient_set or not rejected_set <= recipient_set:
        return None

    not_after = _parse_utc(payload.get("push_not_after"))
    if not_after is None:
        return None
    message = payload.get("push_message")
    if not isinstance(message, dict):
        return None
    title = message.get("title")
    body = message.get("body")
    data = message.get("data")
    if not isinstance(title, str) or not title:
        return None
    if not isinstance(body, str) or not body:
        return None
    if not isinstance(data, dict):
        return None
    if _normalized(data.get("type")) != "reaction":
        return None
    if _normalized(data.get("event_id")) != _normalized(event_id):
        return None
    if _normalized(data.get("target_ref")) != _normalized(target_ref):
        return None
    if _normalized(data.get("target_kind")) != _normalized(target_kind):
        return None
    if _normalized(data.get("reaction_id")) != _normalized(reaction):
        return None
    # Les valeurs de `data` sont des chaînes (contrainte FCM) : identifiants
    # décimaux canoniques uniquement.
    if _strict_positive_id_str(data.get("actor_id")) != actor_id:
        return None
    if _strict_positive_id_str(data.get("squad_id")) is None:
        return None
    if target_kind == "chat_message":
        message_id = data.get("message_id")
        if not isinstance(message_id, str) or not (1 <= len(message_id) <= 64):
            return None
    else:
        if _strict_positive_id_str(data.get("participant_id")) is None:
            return None
    beer_ref = data.get("beer_call_id")
    if beer_ref is not None:
        if not isinstance(beer_ref, str) or not re.fullmatch(r"bc_[1-9][0-9]*", beer_ref):
            return None

    return {
        "kind": "reaction_notify_v1",
        "recipients": [recipient_id],
        "completed": validated_completed,
        "rejected": dict(rejected),
        "not_after": not_after,
        "title": title,
        "body": body,
        "data": data,
        "target_kind": target_kind,
        "target_ref": target_ref,
        "reaction_id": reaction,
    }


def _valid_chat_message_envelope(payload: dict, event_id: object) -> Optional[dict]:
    """Enveloppe fermée chat_message_notify_v1 : membres sauf l'auteur."""
    if payload.get("type") != "CHAT_MESSAGE" or payload.get("action") != "CREATE":
        return None

    recipients = payload.get("push_recipients")
    if not isinstance(recipients, list):
        return None
    validated_recipients = []
    for value in recipients:
        parsed = _strict_positive_id(value)
        if parsed is None:
            return None
        validated_recipients.append(parsed)
    if len(set(validated_recipients)) != len(validated_recipients):
        return None

    actor_id = _strict_positive_id(payload.get("actor_id"))
    if actor_id is None:
        return None
    if any(user_id == actor_id for user_id in validated_recipients):
        return None
    actor_username = payload.get("actor_username")
    if not isinstance(actor_username, str) or not (1 <= len(actor_username) <= 64):
        return None

    message_id = payload.get("message_id")
    if not isinstance(message_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,64}", message_id
    ):
        return None
    beer_call_id = payload.get("beer_call_id")
    if beer_call_id is not None:
        beer_call_id = _strict_positive_id(beer_call_id)
        if beer_call_id is None:
            return None

    target_ref = payload.get("target_ref")
    if not isinstance(target_ref, str) or not (1 <= len(target_ref) <= 160):
        return None

    completed = payload.get("push_completed", [])
    if not isinstance(completed, list):
        return None
    validated_completed = []
    for value in completed:
        parsed = _strict_positive_id(value)
        if parsed is None:
            return None
        validated_completed.append(parsed)
    rejected = payload.get("push_rejected", {})
    if not _valid_rejected(rejected):
        return None
    completed_set = set(validated_completed)
    rejected_set = {int(key) for key in rejected}
    recipient_set = set(validated_recipients)
    if completed_set & rejected_set:
        return None
    if not completed_set <= recipient_set or not rejected_set <= recipient_set:
        return None

    not_after = _parse_utc(payload.get("push_not_after"))
    if not_after is None:
        return None
    message = payload.get("push_message")
    if not isinstance(message, dict):
        return None
    title = message.get("title")
    body = message.get("body")
    data = message.get("data")
    if not isinstance(title, str) or not (1 <= len(title) <= 120):
        return None
    if not isinstance(body, str) or not (1 <= len(body) <= 200):
        return None
    if not isinstance(data, dict):
        return None

    if _normalized(data.get("type")) != "chat_message":
        return None
    if _normalized(data.get("event_id")) != _normalized(event_id):
        return None
    squad_id = _strict_positive_id_str(data.get("squad_id"))
    if squad_id is None:
        return None
    if _strict_positive_id_str(data.get("author_id")) != actor_id:
        return None
    if _normalized(data.get("message_id")) != _normalized(message_id):
        return None
    expected_prefix = f"global:{squad_id}:{message_id}"
    if beer_call_id is None:
        if "beer_call_id" in data:
            return None
        expected_ref = expected_prefix
        tag = f"chat:{squad_id}"
    else:
        beer_ref = data.get("beer_call_id")
        if not isinstance(beer_ref, str) or not re.fullmatch(r"bc_[1-9][0-9]*", beer_ref):
            return None
        if beer_ref != f"bc_{beer_call_id}":
            return None
        expected_ref = f"bc:{squad_id}:{beer_call_id}:{message_id}"
        tag = f"chat:{squad_id}:bc_{beer_call_id}"
    if target_ref != expected_ref:
        return None

    return {
        "kind": "chat_message_notify_v1",
        "recipients": validated_recipients,
        "completed": validated_completed,
        "rejected": dict(rejected),
        "not_after": not_after,
        "title": title,
        "body": body,
        "data": data,
        "squad_id": squad_id,
        "beer_call_id": beer_call_id,
        "message_id": message_id,
        "actor_id": actor_id,
        "tag": tag,
    }


def _mark_all_rejected(db, event: RealtimeEvent, payload: dict, recipients: list,
                       completed: list, rejected: dict, reason: str) -> bool:
    delivered = {_normalized(value) for value in completed}
    rejected_keys = {_normalized(key) for key in rejected}
    for user_id in recipients:
        normalized = _normalized(user_id)
        if normalized in delivered or normalized in rejected_keys:
            continue
        rejected[str(user_id)] = reason
    payload["push_rejected"] = dict(rejected)
    event.payload = dict(payload)
    db.commit()
    return True



OBSERVER_DIR_ENV = "E2E_PUSH_OBSERVER_DIR"
OBSERVER_SINK_URL = "http://notification-sink:8766/deliver"
OBSERVER_MAX_RECORDS = 5000
OBSERVER_MAX_BYTES = 4 * 1024 * 1024
CONSUMER_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _observer_directory() -> Optional[str]:
    directory = os.environ.get(OBSERVER_DIR_ENV, "")
    if not directory:
        return None
    if (os.environ.get("APP_ENV") != "test"
            or os.environ.get("FIREBASE_CREDENTIALS_PATH", "") != ""
            or not os.environ.get("PUSH_SINK_SECRET")
            or os.environ.get("E2E_PUSH_SINK_URL") != OBSERVER_SINK_URL):
        # Never enable qualification evidence from a partial production config.
        raise RuntimeError("E2E push observer configuration is invalid")
    return directory


_OBSERVER_DIRECTORY = _observer_directory()
_OBSERVER_LOCK = threading.Lock()
_OBSERVERS: dict[str, "_PushObserver"] = {}


class _PushObserver:
    def __init__(self, directory: str, consumer: str):
        self._consumer = consumer
        self._lock = threading.Lock()
        self._records = 0
        self._bytes = 0
        self._failed = False
        path = os.path.join(directory, f"e2e-push-observer-{consumer}.jsonl")
        os.makedirs(directory, exist_ok=True)
        existing = os.path.getsize(path) if os.path.exists(path) else 0
        if existing > OBSERVER_MAX_BYTES:
            raise RuntimeError("E2E push observer evidence is too large")
        self._bytes = existing
        self._fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)

    def _write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(self._fd, view)
            if written <= 0:
                # No progress: qualification evidence is invalid, stop hard.
                os._exit(3)
            view = view[written:]

    def record(self, event_id: object, phase: str, outcome: Optional[str]) -> None:
        line = json.dumps({
            "consumer": self._consumer,
            "event_id": str(event_id),
            "phase": phase,
            "outcome": outcome,
            "ts": time.time_ns(),
        }, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"
        with self._lock:
            if self._failed:
                os._exit(3)
            if self._records >= OBSERVER_MAX_RECORDS or self._bytes + len(line) > OBSERVER_MAX_BYTES:
                self._failed = True
                marker = json.dumps({
                    "consumer": self._consumer,
                    "event_id": str(event_id),
                    "phase": "saturation",
                    "outcome": "lost",
                    "ts": time.time_ns(),
                }, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"
                try:
                    self._write(marker)
                except OSError:
                    pass
                # Even if the marker could not be written, the process must die:
                # health/exit is the observable invalidation of the proof.
                os._exit(3)
            try:
                self._write(line)
            except OSError:
                self._failed = True
                os._exit(3)
            self._records += 1
            self._bytes += len(line)


def _observer_for(consumer: str) -> Optional[_PushObserver]:
    if _OBSERVER_DIRECTORY is None:
        return None
    if not CONSUMER_RE.fullmatch(consumer):
        raise RuntimeError("E2E push observer consumer is invalid")
    with _OBSERVER_LOCK:
        observer = _OBSERVERS.get(consumer)
        if observer is None:
            try:
                observer = _PushObserver(_OBSERVER_DIRECTORY, consumer)
            except Exception:
                # Unwritable/oversized evidence cannot be a silent success.
                os._exit(3)
            _OBSERVERS[consumer] = observer
        return observer


def dispatch_discussion_pushes(event_id: object, consumer: str = "unknown",
                               terminal_only: bool = False) -> bool:
    """Deliver a private discussion push event, one recipient attempt per transaction.

    Each attempt acquires a fresh row lock, re-reads persisted state and only
    validates the next recipient under that lock. The local attempted set bounds
    this invocation to one attempt per recipient; it never replaces the lock or
    the fresh read. Returns True only when every recipient is terminal. A
    transient recipient stays pending, and unsupported/invalid envelopes stay
    pending.

    ``consumer`` is only used by the bounded qualification observer; it never
    changes dispatch, acknowledgement or lock behaviour. Raises
    :class:`PushDispatchBusy` when another consumer holds the row: callers keep
    the event pending without counting a failure or acknowledging it.

    ``terminal_only`` is the bounded reconciliation mode: it takes the same row
    lock, re-reads the persisted payload, runs the same envelope/kind/context
    validation, and returns True only when every recipient is already settled.
    It never sends a push, never mutates the payload and never records a
    rejection; unknown, invalid, mismatching or pending events return False.
    """
    observer = _observer_for(consumer)
    if observer is not None:
        observer.record(event_id, "enter", None)

    def _exit(result: bool, outcome: str) -> bool:
        if observer is not None:
            observer.record(event_id, "exit", outcome)
        return result

    attempted: set[str] = set()

    try:
        while True:
            with SessionLocal() as db:
                event = (
                    db.query(RealtimeEvent)
                    .filter(RealtimeEvent.id == event_id)
                    .with_for_update(skip_locked=True)
                    .first()
                )
                if event is None:
                    # Contention is not a dispatch failure: a concurrent consumer
                    # holds the row. Only a truly absent event is a terminal miss.
                    exists = (
                        db.query(RealtimeEvent.id)
                        .filter(RealtimeEvent.id == event_id)
                        .first()
                        is not None
                    )
                    if observer is not None:
                        phase = "skip_locked" if exists else "event_missing"
                        outcome = "lock_unavailable" if exists else "missing"
                        observer.record(event_id, phase, outcome)
                    if exists:
                        raise PushDispatchBusy(str(event_id))
                    return _exit(False, "missing")

                if observer is not None:
                    observer.record(event_id, "locked", None)

                payload = dict(event.payload or {})
                if payload.get("push_kind") not in SUPPORTED_PUSH_KINDS:
                    # Unknown or not-yet-supported kinds stay pending, never acknowledged.
                    return _exit(False, "unsupported_kind")

                envelope = _valid_envelope(payload, event.id)
                if envelope is None:
                    logger.warning("Push event %s has an invalid push envelope; kept pending", event_id)
                    return _exit(False, "invalid_envelope")

                recipients = envelope["recipients"]
                kind = envelope["kind"]

                if kind == "reaction_notify_v1":
                    # Contexte serveur : cohérence squad + apéro (si chat d'apéro).
                    if _normalized(envelope["data"].get("squad_id")) != str(event.squad_id):
                        return _exit(False, "context_mismatch")
                    beer_ref = envelope["data"].get("beer_call_id")
                    if beer_ref is not None:
                        apero_id_ref = int(str(beer_ref).split("_", 1)[1])
                        apero_ctx = db.get(Apero, apero_id_ref)
                        if apero_ctx is None or apero_ctx.squad_id != event.squad_id:
                            return _exit(False, "context_mismatch")
                elif kind == "chat_message_notify_v1":
                    # Contexte serveur : le message appartient bien à l'événement.
                    if envelope["squad_id"] != event.squad_id:
                        return _exit(False, "context_mismatch")
                    if envelope["beer_call_id"] is not None:
                        apero_ctx = db.get(Apero, envelope["beer_call_id"])
                        if apero_ctx is None or apero_ctx.squad_id != event.squad_id:
                            return _exit(False, "context_mismatch")
                elif kind == "photo_comment_v1":
                    comment = db.get(ProofPhotoComment, envelope["comment_id"])
                    if comment is None:
                        if terminal_only:
                            return _exit(False, "pending")
                        result = _mark_all_rejected(db, event, payload, recipients, envelope["completed"],
                                                    dict(envelope["rejected"]), "comment_deleted")
                        return _exit(result, "terminal")
                    apero = db.get(Apero, envelope["beer_call_id"])
                    if apero is None:
                        if terminal_only:
                            return _exit(False, "pending")
                        result = _mark_all_rejected(db, event, payload, recipients, envelope["completed"],
                                                    dict(envelope["rejected"]), "comment_deleted")
                        return _exit(result, "terminal")
                    if (
                        comment.apero_id != envelope["beer_call_id"]
                        or comment.photo_owner_id != envelope["photo_owner_id"]
                        or apero.squad_id != event.squad_id
                    ):
                        logger.warning(
                            "Push event %s context does not match its comment; kept pending",
                            event_id,
                        )
                        return _exit(False, "context_mismatch")
                else:
                    invitation = db.get(AperoInvitation, envelope["invitation_id"])
                    if (
                        invitation is None
                        or invitation.apero_id != envelope["apero_id"]
                        or invitation.recipient_id != envelope["recipient_id"]
                        or _normalized(invitation.event_id) != _normalized(event.id)
                    ):
                        logger.warning(
                            "Push event %s invitation context mismatch; kept pending", event_id
                        )
                        return _exit(False, "invitation_mismatch")
                    apero = db.get(Apero, invitation.apero_id)
                    if apero is None or apero.squad_id != event.squad_id:
                        logger.warning(
                            "Push event %s invitation apero mismatch; kept pending", event_id
                        )
                        return _exit(False, "invitation_mismatch")
                    if apero.status in {AperoStatus.ENDED, AperoStatus.CANCELLED}:
                        if terminal_only:
                            return _exit(False, "pending")
                        result = _mark_all_rejected(db, event, payload, recipients,
                                                    envelope["completed"], dict(envelope["rejected"]),
                                                    "apero_closed")
                        return _exit(result, "terminal")
                    already_joined = db.query(AperoParticipant.id).filter(
                        AperoParticipant.apero_id == apero.id,
                        AperoParticipant.user_id == invitation.recipient_id,
                        AperoParticipant.status == ParticipationStatus.JOINED,
                    ).first()
                    if already_joined is not None:
                        if terminal_only:
                            return _exit(False, "pending")
                        result = _mark_all_rejected(db, event, payload, recipients,
                                                    envelope["completed"], dict(envelope["rejected"]),
                                                    "already_joined")
                        return _exit(result, "terminal")

                if terminal_only:
                    # Reconciliation: never send, never mutate. Only report an
                    # event whose recipients were already settled elsewhere.
                    done = {_normalized(value) for value in envelope["completed"]}
                    done.update(_normalized(key) for key in envelope["rejected"])
                    settled = all(_normalized(user_id) in done for user_id in recipients)
                    return _exit(settled, "terminal" if settled else "pending")

                if not recipients:
                    # Explicitly empty and valid: stay empty, no fallback.
                    return _exit(True, "terminal")

                completed = envelope["completed"]
                rejected = dict(envelope["rejected"])
                done = {_normalized(value) for value in completed}
                done.update(_normalized(key) for key in rejected)
                remaining = [
                    user_id for user_id in recipients
                    if _normalized(user_id) not in done
                    and _normalized(user_id) not in attempted
                ]
                if not remaining:
                    settled = all(_normalized(user_id) in done for user_id in recipients)
                    return _exit(settled, "terminal" if settled else "pending")

                user_id = remaining[0]
                attempted.add(_normalized(user_id))

                if datetime.now(timezone.utc) >= envelope["not_after"]:
                    result = _mark_all_rejected(db, event, payload, recipients, completed, rejected, "expired")
                    return _exit(result, "terminal")

                user = db.get(User, user_id)
                if user is None:
                    rejected[str(user_id)] = "recipient_missing"
                    payload["push_rejected"] = dict(rejected)
                    event.payload = dict(payload)
                    db.commit()
                    continue

                if kind in {"photo_comment_v1", "reaction_notify_v1", "chat_message_notify_v1"}:
                    squad = db.query(Squad).filter(Squad.id == event.squad_id).first()
                    if squad is None:
                        result = _mark_all_rejected(db, event, payload, recipients, completed, rejected, "recipient_missing")
                        return _exit(result, "terminal")
                    member = next(
                        (candidate for candidate in squad.members
                         if _normalized(candidate.id) == _normalized(user_id)),
                        None,
                    )
                    if member is None:
                        rejected[str(user_id)] = "not_member"
                        payload["push_rejected"] = dict(rejected)
                        event.payload = dict(payload)
                        db.commit()
                        continue
                    push_token = member.push_token
                else:
                    # Invitation : le destinataire peut être hors squad, aucun droit
                    # privé n'est créé ou vérifié ici.
                    push_token = user.push_token
                if not push_token:
                    rejected[str(user_id)] = "no_token"
                    payload["push_rejected"] = dict(rejected)
                    event.payload = dict(payload)
                    db.commit()
                    continue

                try:
                    if kind == "chat_message_notify_v1":
                        # Tag par conversation : le message suivant remplace la
                        # notification affichée au lieu de s'empiler.
                        outcome = send_durable_push(
                            push_token,
                            str(event.id),
                            title=envelope["title"],
                            body=envelope["body"],
                            data=envelope["data"],
                            tag=envelope["tag"],
                            renotify=True,
                        )
                    else:
                        outcome = send_durable_push(
                            push_token,
                            str(event.id),
                            title=envelope["title"],
                            body=envelope["body"],
                            data=envelope["data"],
                        )
                except PushRetryableError as exc:
                    logger.warning(
                        "Push pending for event %s recipient %s (%s); continuing",
                        event_id,
                        user_id,
                        exc.category,
                    )
                    continue
                except Exception as exc:
                    logger.error(
                        "Unexpected push failure for event %s recipient %s (%s); kept pending",
                        event_id,
                        user_id,
                        type(exc).__name__,
                    )
                    continue

                if outcome.status == "accepted":
                    completed.append(user_id)
                    payload["push_completed"] = list(completed)
                else:
                    rejected[str(user_id)] = outcome.reason or "rejected"
                    payload["push_rejected"] = dict(rejected)
                event.payload = dict(payload)
                db.commit()
    except BaseException:
        if observer is not None:
            observer.record(event_id, "exit", "error")
        raise
