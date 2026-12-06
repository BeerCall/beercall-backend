"""Capture Bardex : crédit unique d'une carte de bar à portée de l'utilisateur.

Aucune fonction de ce module ne commit : la capture et le crédit de capsules
appartiennent à la transaction métier de l'appelant (finalisation de job,
démarrage ou join d'apéro).
"""
from typing import Optional

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from models.bardex import Bar, UserBarCapture
from models.user import User
from services.photo_validation import calculate_geodistance


class BarNotFound(LookupError):
    """Bar inexistant ou, quand c'est exigé, inactif."""


class BarOutOfRange(ValueError):
    """L'utilisateur est trop loin du bar pour le capturer."""

    def __init__(self, distance: float, bar_name: str) -> None:
        self.distance = distance
        self.bar_name = bar_name
        super().__init__(f"Tu es à {int(distance)} m de {bar_name}")


def get_active_bar(db: Session, bar_id: str) -> Bar:
    """Bar du catalogue actif, requis à la création d'un appel."""
    bar = db.get(Bar, bar_id)
    if bar is None or not bar.active:
        raise BarNotFound("Bar introuvable")
    return bar


def assert_within_bar(bar: Bar, lat: float, lng: float) -> float:
    """Vérifie que la position est dans la zone du bar et renvoie la distance."""
    # Import tardif : apero_lifecycle importe ce module (cycle au chargement).
    from services.apero_lifecycle import MAX_START_DISTANCE_METERS

    distance = calculate_geodistance(lat, lng, bar.latitude, bar.longitude)
    if distance > MAX_START_DISTANCE_METERS:
        raise BarOutOfRange(distance, bar.name)
    return distance


def proximity_conflict(
    bar_a: Optional[str], bar_b: Optional[str], distance: float
) -> bool:
    """D12 : deux bars distincts ne sont jamais en conflit.

    Si les deux apéros portent un ``bar_id``, seul le même bar entre en
    conflit ; sinon (bar absent ou lieu libre) la règle des 500 m s'applique.
    """
    # Import tardif : apero_lifecycle importe ce module (cycle au chargement).
    from services.apero_lifecycle import MAX_START_DISTANCE_METERS

    if bar_a is not None and bar_b is not None:
        return bar_a == bar_b
    return distance <= MAX_START_DISTANCE_METERS


def capture_bar(
    db: Session,
    user: User,
    bar_id: str,
    apero_id: Optional[int],
    trophies_awarded: int = 0,
) -> Optional[int]:
    """Insère la 1re capture du bar et crédite les capsules une seule fois.

    ``trophies_awarded`` est le gain de trophées (badges) du flux appelant,
    calculé par celui-ci avec les récompenses existantes ; il reste sans effet
    si la capture existait déjà. Retourne l'id de la capture insérée, ou None
    si l'utilisateur possédait déjà la carte. La transaction reste ouverte à
    l'appelant.
    """
    # La FK garantit l'existence du bar ; un bar désactivé reste capturable (T7).
    bar = db.get(Bar, bar_id)
    statement = (
        insert(UserBarCapture)
        .values(
            user_id=user.id,
            bar_id=bar.id,
            apero_id=apero_id,
            reward_pills_awarded=bar.reward_pills,
            trophies_awarded=max(0, trophies_awarded),
        )
        .on_conflict_do_nothing(index_elements=["user_id", "bar_id"])
        .returning(UserBarCapture.id)
    )
    capture_id = db.execute(statement).scalar()
    if capture_id is not None:
        user.capsules += bar.reward_pills
    return capture_id
