from datetime import datetime
from typing import List, Optional, Dict, Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator, validator
from schemas.avatar_sprites import AvatarSprites


class AperoDecline(BaseModel):
    excuse: str


class ScheduledAperoCreate(BaseModel):
    bar_id: Optional[str] = None
    location_name: str = Field(min_length=1)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    scheduled_for: datetime

    @field_validator("location_name")
    @classmethod
    def location_name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Indique un nom d'apéro")
        return value

    @validator("latitude")
    def valid_latitude(cls, value):
        if value is None:
            return value
        if not -90 <= value <= 90:
            raise ValueError("latitude doit être comprise entre -90 et 90")
        return value

    @validator("longitude")
    def valid_longitude(cls, value):
        if value is None:
            return value
        if not -180 <= value <= 180:
            raise ValueError("longitude doit être comprise entre -180 et 180")
        return value

    @validator("scheduled_for")
    def timezone_aware(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_for doit inclure un fuseau horaire")
        return value

    @model_validator(mode="after")
    def check_location(self):
        """Un bar Bardex ou des coordonnées ; le nom de l'apéro reste toujours requis."""
        if self.bar_id:
            return self
        if self.latitude is not None and self.longitude is not None:
            return self
        raise ValueError("Indique un bar ou des coordonnées (latitude et longitude)")


class AperoLifecycleResponse(BaseModel):
    id: int
    status: str
    location_name: Optional[str] = None
    bar_id: Optional[str] = None
    latitude: float
    longitude: float
    creator_id: int
    scheduled_for: Optional[datetime] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    participants_count: int = 0


class ExcuseReactionState(BaseModel):
    counts: Dict[str, int] = Field(default_factory=dict)
    mine: Optional[str] = None


class ExcuseReactionUpdate(BaseModel):
    reaction: str = Field(min_length=1, max_length=16)
    operation_id: Optional[UUID] = None


class WorldParticipant(BaseModel):
    user_id: str
    username: str
    avatar_config: Dict[str, Any]
    avatar_sprites: AvatarSprites = Field(default_factory=AvatarSprites)
    proof_photo_url: Optional[str] = None
    joined_at: Optional[datetime] = None
    excuse: Optional[str] = None
    declined_at: Optional[datetime] = None
    reactions: ExcuseReactionState = Field(default_factory=ExcuseReactionState)


class WorldDetails(BaseModel):
    name: str
    theme_color: str
    participants: List[WorldParticipant]


class WorldsResponse(BaseModel):
    worlds: Dict[str, WorldDetails]


class AperoJoinRequest(BaseModel):
    lat: float
    lon: float
