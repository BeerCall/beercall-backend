"""Schémas Pydantic 2 de l'API Bardex (lecture et révélations)."""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel

Rarity = Literal["common", "rare", "epic", "legendary"]


class BarOut(BaseModel):
    id: str
    dex_num: str
    name: str
    address: Optional[str] = None
    district: Optional[str] = None
    city: str
    type: str
    icon: str
    rarity: Rarity
    rarity_label: str
    gradient: List[str]
    reward_pills: int
    latitude: float
    longitude: float
    captured: bool
    concept_title: Optional[str] = None
    flavor_text: Optional[str] = None
    artwork_url: Optional[str] = None
    thumb_url: Optional[str] = None


class BardexCardOut(BarOut):
    captured_at: Optional[datetime] = None
    active: bool


class BardexCityProgress(BaseModel):
    city: str
    captured: int
    total: int


class BardexCityOut(BaseModel):
    city: str
    total: int


class BardexCollectionOut(BaseModel):
    user_id: int
    username: str
    captured: int
    total: int
    cities: List[BardexCityProgress]
    cards: List[BardexCardOut]


class BardexRevealOut(BaseModel):
    capture_id: int
    captured_at: datetime
    reward_pills_awarded: int
    trophies_awarded: int = 0
    bar: BarOut


class BardexPodiumEntry(BaseModel):
    # S-1 : nuls pour les visiteurs hors des squads communes (anonymisés).
    user_id: Optional[int] = None
    username: str
    visits: int


class BardexBarStats(BaseModel):
    bar_id: str
    my_visits: int
    total_visitors: int
    # Rang de l'appelant dans le classement du bar (podium), None sans visite.
    my_rank: Optional[int] = None
    podium: List[BardexPodiumEntry]

