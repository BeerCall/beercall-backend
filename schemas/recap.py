"""Schémas Pydantic 2 du récap annuel.

Miroir exact du contrat R0 §14.4 (`src/types/recap.ts`). Toutes les clés sont
toujours présentes ; les champs nullables valent ``null`` plutôt qu'absents.
"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from schemas.avatar_sprites import AvatarSprites
from schemas.bardex import Rarity

HibernationState = Literal["ranked", "single_apero", "never_came"]
FavoritePlaceKind = Literal["bar", "name"]


class RecapPeriod(BaseModel):
    """Fenêtre annuelle dans le fuseau effectif, bornes incluses/exclue."""

    year: int
    timezone: str
    from_: datetime = Field(alias="from")
    to: datetime
    as_of: datetime
    is_partial: bool

    model_config = ConfigDict(populate_by_name=True)


class RecapUser(BaseModel):
    id: str
    username: str
    avatar_sprites: AvatarSprites


class RecapSquadRef(BaseModel):
    id: str
    name: str
    icon: str
    color: str


class RecapMySquad(RecapSquadRef):
    my_apero_count: int
    member_count: int


class RecapTotals(BaseModel):
    apero_count: int
    hosted_count: int
    declined_count: int
    unanswered_count: int
    night_count: int
    friend_count: int
    squad_count: int
    bar_count: int
    city_count: int


class RecapAperoMoment(BaseModel):
    started_at: datetime
    place_name: Optional[str] = None
    squad: RecapSquadRef


class RecapFriend(BaseModel):
    rank: int
    user: RecapUser
    shared_count: int
    last_shared_at: datetime


class RecapRushWeek(BaseModel):
    start_date: str
    end_date: str
    apero_count: int


class RecapPeakDay(BaseModel):
    date: str
    apero_count: int


class RecapFavoritePlace(BaseModel):
    kind: FavoritePlaceKind
    name: str
    visit_count: int
    bar_id: Optional[str] = None
    icon: Optional[str] = None
    city: Optional[str] = None
    thumb_url: Optional[str] = None


class RecapBardexCard(BaseModel):
    bar_id: str
    name: str
    icon: str
    city: str
    rarity: Rarity
    rarity_label: str
    thumb_url: Optional[str] = None
    captured_at: datetime


class RecapBardex(BaseModel):
    capture_count: int
    best_card: Optional[RecapBardexCard] = None


class RecapFavoriteWeekday(BaseModel):
    weekday: int
    apero_count: int


class RecapFavoriteHour(BaseModel):
    hour: int
    apero_count: int


class RecapReaction(BaseModel):
    average_seconds: int
    best_seconds: int
    sample_count: int


class RecapStreak(BaseModel):
    count: int
    squad: RecapSquadRef
    from_at: datetime
    to_at: datetime


class RecapHibernation(BaseModel):
    days: int
    from_at: datetime
    to_at: datetime


class PersonalRecap(BaseModel):
    period: RecapPeriod
    available_years: List[int]
    me: RecapUser
    squads: List[RecapMySquad]
    totals: RecapTotals
    first_apero: Optional[RecapAperoMoment] = None
    last_apero: Optional[RecapAperoMoment] = None
    best_friends: List[RecapFriend]
    rush_week: Optional[RecapRushWeek] = None
    peak_day: Optional[RecapPeakDay] = None
    favorite_place: Optional[RecapFavoritePlace] = None
    bardex: RecapBardex
    favorite_weekday: Optional[RecapFavoriteWeekday] = None
    favorite_hour: Optional[RecapFavoriteHour] = None
    reaction: Optional[RecapReaction] = None
    longest_streak: Optional[RecapStreak] = None
    unanswered_streak: Optional[RecapStreak] = None
    hibernation: Optional[RecapHibernation] = None


class RecapPlayerRank(BaseModel):
    rank: int
    user: RecapUser
    score: int
    hosted_count: int
    joined_count: int
    declined_count: int


class RecapPoolRank(BaseModel):
    rank: int
    user: RecapUser
    declined_count: int
    ratio: Optional[float] = None


class RecapSpenderRank(BaseModel):
    rank: int
    user: RecapUser
    capsules: int
    item_count: int


class RecapHibernationRank(BaseModel):
    rank: Optional[int] = None
    user: RecapUser
    state: HibernationState
    days: Optional[int] = None
    from_at: Optional[datetime] = None
    to_at: Optional[datetime] = None


class SquadRecap(BaseModel):
    period: RecapPeriod
    squad: RecapSquadRef
    me_id: str
    member_count: int
    apero_count: int
    players: List[RecapPlayerRank]
    piscine: List[RecapPoolRank]
    spenders: List[RecapSpenderRank]
    hibernation: List[RecapHibernationRank]
