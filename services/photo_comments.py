import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from models.apero import AperoParticipant, ParticipationStatus
from models.photo_comment import ProofPhotoComment
from models.realtime_event import RealtimeEvent
from models.squad import Squad
from models.user import User
from schemas.photo_comment import PhotoCommentOut
from services.apero_lifecycle import get_apero_for_squad, get_squad_member

PUSH_KIND = "photo_comment_v1"
PUSH_NOT_AFTER_DELAY = timedelta(hours=4)
EXCERPT_LIMIT = 80


def _member_squad(db: Session, squad_id: int, current_user: User):
    try:
        return get_squad_member(db, squad_id, current_user.id)
    except ValueError as exc:
        raise LookupError(str(exc)) from exc


def _photo_participant(
    db: Session,
    beer_call_id: int,
    photo_owner_id: int,
    *,
    for_update: bool = False,
) -> AperoParticipant:
    query = db.query(AperoParticipant).filter(
        AperoParticipant.apero_id == beer_call_id,
        AperoParticipant.user_id == photo_owner_id,
        AperoParticipant.status == ParticipationStatus.JOINED,
        AperoParticipant.photo_path.isnot(None),
    )
    if for_update:
        # Serialize concurrent comment creations on the same photo thread.
        query = query.with_for_update()
    participant = query.first()
    if not participant:
        raise LookupError("Preuve photo introuvable pour ce membre")
    return participant


def _notification_recipients(
    db: Session,
    squad_id: int,
    beer_call_id: int,
    photo_owner_id: int,
    author_id: int,
) -> list[int]:
    """Owner plus previous commenters, excluding the current author.

    Authors are read after the participant row lock so the snapshot reflects
    every comment committed before this creation. Only existing accounts that
    are still members of the squad are kept. The list may legitimately be empty.
    """
    author_rows = (
        db.query(ProofPhotoComment.author_id)
        .filter(
            ProofPhotoComment.apero_id == beer_call_id,
            ProofPhotoComment.photo_owner_id == photo_owner_id,
        )
        .distinct()
        .all()
    )
    candidates = {row[0] for row in author_rows}
    candidates.add(photo_owner_id)
    candidates.discard(author_id)
    if not candidates:
        return []

    member_rows = (
        db.query(User.id)
        .join(User.squads)
        .filter(User.id.in_(candidates), Squad.id == squad_id)
        .all()
    )
    return sorted({row[0] for row in member_rows})


def _created_at_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _excerpt(content: str) -> str:
    if len(content) <= EXCERPT_LIMIT:
        return content
    return f"{content[: EXCERPT_LIMIT - 3]}..."


def _serialize(comment: ProofPhotoComment, author_username: str, current_user: User) -> PhotoCommentOut:
    return PhotoCommentOut(
        id=comment.id,
        author_id=comment.author_id,
        author_username=author_username,
        content=comment.content,
        created_at=comment.created_at,
        can_delete=comment.author_id == current_user.id,
    )


def list_photo_comments(
    db: Session,
    squad_id: int,
    beer_call_id: int,
    photo_owner_id: int,
    current_user: User,
) -> list[PhotoCommentOut]:
    _member_squad(db, squad_id, current_user)
    get_apero_for_squad(db, squad_id, beer_call_id)
    _photo_participant(db, beer_call_id, photo_owner_id)
    rows = (
        db.query(ProofPhotoComment, User.username)
        .join(User, User.id == ProofPhotoComment.author_id)
        .filter(
            ProofPhotoComment.apero_id == beer_call_id,
            ProofPhotoComment.photo_owner_id == photo_owner_id,
        )
        .order_by(ProofPhotoComment.created_at.asc(), ProofPhotoComment.id.asc())
        .all()
    )
    return [_serialize(comment, username, current_user) for comment, username in rows]


def create_photo_comment(
    db: Session,
    squad_id: int,
    beer_call_id: int,
    photo_owner_id: int,
    current_user: User,
    content: str,
) -> PhotoCommentOut:
    _member_squad(db, squad_id, current_user)
    get_apero_for_squad(db, squad_id, beer_call_id)
    _photo_participant(db, beer_call_id, photo_owner_id)

    trimmed = content.strip()
    if not trimmed:
        raise ValueError("Le commentaire ne peut pas être vide.")
    if len(trimmed) > 500:
        raise ValueError("Le commentaire ne peut pas dépasser 500 caractères.")

    try:
        # Lock the photo owner's participation row before reading the thread so
        # concurrent creations of this photo are serialized and the snapshot is
        # based on the latest committed comments, not on pre-lock state.
        _photo_participant(db, beer_call_id, photo_owner_id, for_update=True)
        push_recipients = _notification_recipients(
            db,
            squad_id,
            beer_call_id,
            photo_owner_id,
            current_user.id,
        )

        comment = ProofPhotoComment(
            apero_id=beer_call_id,
            photo_owner_id=photo_owner_id,
            author_id=current_user.id,
            content=trimmed,
        )
        db.add(comment)
        # Flush assigns comment.id without committing; the event and the comment
        # stay in the same transaction.
        db.flush()

        # The UUID is assigned explicitly so push_message.data.event_id is known
        # before the event is inserted, without an intermediate commit.
        event_id = uuid.uuid4()
        created_at = _created_at_utc(comment.created_at)
        db.add(RealtimeEvent(
            id=event_id,
            squad_id=squad_id,
            payload={
                "type": "PHOTO_COMMENT",
                "action": "CREATE",
                "beer_call_id": beer_call_id,
                "photo_owner_id": photo_owner_id,
                "comment_id": comment.id,
                "author_id": current_user.id,
                "author_username": current_user.username,
                "push_kind": PUSH_KIND,
                "push_recipients": push_recipients,
                "push_completed": [],
                "push_rejected": {},
                "push_not_after": (created_at + PUSH_NOT_AFTER_DELAY).isoformat(),
                "push_message": {
                    "title": "💬 Nouveau commentaire photo",
                    "body": f"{current_user.username} : {_excerpt(trimmed)}",
                    "data": {
                        "type": "photo_comment",
                        "beer_call_id": str(beer_call_id),
                        "photo_owner_id": str(photo_owner_id),
                        "comment_id": str(comment.id),
                        "event_id": str(event_id),
                    },
                },
            },
        ))
        db.commit()
        db.refresh(comment)
    except Exception:
        db.rollback()
        raise

    return _serialize(comment, current_user.username, current_user)


def delete_photo_comment(
    db: Session,
    squad_id: int,
    beer_call_id: int,
    comment_id: int,
    current_user: User,
) -> None:
    _member_squad(db, squad_id, current_user)
    get_apero_for_squad(db, squad_id, beer_call_id)
    comment = db.query(ProofPhotoComment).filter(
        ProofPhotoComment.id == comment_id,
        ProofPhotoComment.apero_id == beer_call_id,
    ).first()
    if not comment:
        raise LookupError("Commentaire introuvable")
    if comment.author_id != current_user.id:
        raise PermissionError("Tu ne peux supprimer que tes propres commentaires")
    try:
        db.add(RealtimeEvent(
            squad_id=squad_id,
            payload={
                "type": "PHOTO_COMMENT",
                "action": "DELETE",
                "beer_call_id": beer_call_id,
                "photo_owner_id": comment.photo_owner_id,
                "comment_id": comment.id,
            },
        ))
        db.delete(comment)
        db.commit()
    except Exception:
        db.rollback()
        raise
