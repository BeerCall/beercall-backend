from pydantic import BaseModel, ConfigDict, Field


class ReactionNotifyRequest(BaseModel):
    """Requête client : uniquement la réaction observée.

    Le destinataire, l'auteur et le contenu ne sont jamais fournis par le
    client : le serveur les dérive de RTDB (Admin) et de SQL.
    """

    model_config = ConfigDict(extra="forbid")

    reaction_id: str = Field(min_length=1, max_length=16)
