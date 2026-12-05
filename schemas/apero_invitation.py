from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class InvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient_id: StrictInt = Field(gt=0)


class InvitationCandidate(BaseModel):
    user_id: int
    username: str
    can_invite: bool
    reason: Literal["self", "already_joined", "already_invited_this_window", "available"]
    next_invitable_at: Optional[datetime] = None


class InvitationCandidates(BaseModel):
    server_now: datetime
    window_index: Literal[0, 1]
    window_ends_at: datetime
    apero_expires_at: datetime
    items: list[InvitationCandidate]
    next_offset: Optional[int] = None


class InvitationResult(BaseModel):
    invitation_id: str
    recipient_id: int
    window_index: Literal[0, 1]
    created_at: datetime
    apero_expires_at: datetime
    created: bool
    status: Literal["queued", "already_requested"]
