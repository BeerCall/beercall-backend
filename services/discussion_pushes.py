import logging
from datetime import datetime, timezone
from typing import Optional

from db.database import SessionLocal
from models.photo_comment import ProofPhotoComment
from models.realtime_event import RealtimeEvent
from models.squad import Squad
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


def _normalized(value: object) -> str:
    return str(value)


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
    transient recipient stays pending, and unsupported kinds stay pending.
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

            recipients = list(payload.get("push_recipients") or [])
            if not recipients:
                return True

            completed = list(payload.get("push_completed") or [])
            rejected = dict(payload.get("push_rejected") or {})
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

            not_after = _parse_utc(payload.get("push_not_after"))
            if not_after is None:
                logger.warning(
                    "Push event %s has an invalid push_not_after; kept pending",
                    event_id,
                )
                return False
            if datetime.now(timezone.utc) >= not_after:
                return _mark_all_rejected(db, event, payload, recipients, completed, rejected, "expired")

            message = payload.get("push_message")
            if not isinstance(message, dict):
                logger.warning("Push event %s has no valid push_message; kept pending", event_id)
                return False
            title = message.get("title")
            body = message.get("body")
            data = message.get("data")
            if not isinstance(title, str) or not isinstance(body, str) or not isinstance(data, dict):
                logger.warning("Push event %s has an invalid push_message; kept pending", event_id)
                return False

            comment_id = payload.get("comment_id")
            try:
                comment_pk = int(comment_id)
            except (TypeError, ValueError):
                logger.warning("Push event %s has an invalid comment_id; kept pending", event_id)
                return False
            if db.get(ProofPhotoComment, comment_pk) is None:
                return _mark_all_rejected(db, event, payload, recipients, completed, rejected, "comment_deleted")

            squad = db.query(Squad).filter(Squad.id == event.squad_id).first()
            if squad is None:
                return _mark_all_rejected(db, event, payload, recipients, completed, rejected, "recipient_missing")
            member = next(
                (candidate for candidate in squad.members
                 if _normalized(candidate.id) == _normalized(user_id)),
                None,
            )
            if member is None:
                rejected[str(user_id)] = "recipient_missing"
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
                    title=title,
                    body=body,
                    data=data,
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
