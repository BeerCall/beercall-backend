import logging
from datetime import datetime, timezone
from typing import Optional

from db.database import SessionLocal
from models.apero import Apero
from models.photo_comment import ProofPhotoComment
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from services.notifications import PushRetryableError, send_durable_push

logger = logging.getLogger(__name__)

SUPPORTED_PUSH_KIND = "photo_comment_v1"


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


def dispatch_discussion_pushes(event_id: object) -> bool:
    """Deliver a private discussion push event, one recipient attempt per transaction.

    Each attempt acquires a fresh row lock, re-reads persisted state and only
    validates the next recipient under that lock. The local attempted set bounds
    this invocation to one attempt per recipient; it never replaces the lock or
    the fresh read. Returns True only when every recipient is terminal. A
    transient recipient stays pending, and unsupported/invalid envelopes stay
    pending.
    """
    attempted: set[str] = set()

    while True:
        with SessionLocal() as db:
            event = (
                db.query(RealtimeEvent)
                .filter(RealtimeEvent.id == event_id)
                .with_for_update(skip_locked=True)
                .first()
            )
            if event is None:
                return False

            payload = dict(event.payload or {})
            if payload.get("push_kind") != SUPPORTED_PUSH_KIND:
                # Unknown or not-yet-supported kinds stay pending, never acknowledged.
                return False

            envelope = _valid_envelope(payload, event.id)
            if envelope is None:
                logger.warning("Push event %s has an invalid photo_comment_v1 envelope; kept pending", event_id)
                return False

            recipients = envelope["recipients"]

            comment = db.get(ProofPhotoComment, envelope["comment_id"])
            if comment is None:
                return _mark_all_rejected(db, event, payload, recipients, envelope["completed"],
                                          dict(envelope["rejected"]), "comment_deleted")
            apero = db.get(Apero, envelope["beer_call_id"])
            if apero is None:
                return _mark_all_rejected(db, event, payload, recipients, envelope["completed"],
                                          dict(envelope["rejected"]), "comment_deleted")
            if (
                comment.apero_id != envelope["beer_call_id"]
                or comment.photo_owner_id != envelope["photo_owner_id"]
                or apero.squad_id != event.squad_id
            ):
                logger.warning(
                    "Push event %s context does not match its comment; kept pending",
                    event_id,
                )
                return False

            if not recipients:
                # Explicitly empty and valid: stay empty, no fallback.
                return True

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
                return all(_normalized(user_id) in done for user_id in recipients)

            user_id = remaining[0]
            attempted.add(_normalized(user_id))

            if datetime.now(timezone.utc) >= envelope["not_after"]:
                return _mark_all_rejected(db, event, payload, recipients, completed, rejected, "expired")

            user = db.get(User, user_id)
            if user is None:
                rejected[str(user_id)] = "recipient_missing"
                payload["push_rejected"] = dict(rejected)
                event.payload = dict(payload)
                db.commit()
                continue

            squad = db.query(Squad).filter(Squad.id == event.squad_id).first()
            if squad is None:
                return _mark_all_rejected(db, event, payload, recipients, completed, rejected, "recipient_missing")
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
            if not member.push_token:
                rejected[str(user_id)] = "no_token"
                payload["push_rejected"] = dict(rejected)
                event.payload = dict(payload)
                db.commit()
                continue

            try:
                outcome = send_durable_push(
                    member.push_token,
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
