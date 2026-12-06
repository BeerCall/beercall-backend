from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.sql import func

from db.database import Base


class Bar(Base):
    """Carte Bardex d'un bar, synchronisée depuis un fichier de ville."""

    __tablename__ = "bars"
    __table_args__ = (
        CheckConstraint(
            "rarity IN ('common', 'rare', 'epic', 'legendary')",
            name="ck_bars_rarity",
        ),
        CheckConstraint("reward_pills >= 0", name="ck_bars_reward_pills"),
        CheckConstraint(
            "latitude >= -90 AND latitude <= 90", name="ck_bars_latitude"
        ),
        CheckConstraint(
            "longitude >= -180 AND longitude <= 180", name="ck_bars_longitude"
        ),
        Index("ix_bars_city_active", "city", "active"),
    )

    id = Column(String(96), primary_key=True)
    city = Column(String(64), nullable=False)
    dex_num = Column(String(16), nullable=False)
    name = Column(String(160), nullable=False)
    address = Column(String(255), nullable=True)
    district = Column(String(80), nullable=True)
    type = Column(String(64), nullable=False)
    icon = Column(String(16), nullable=False)
    rarity = Column(String(16), nullable=False)
    rarity_label = Column(String(32), nullable=False)
    gradient = Column(String(32), nullable=False)
    reward_pills = Column(Integer, nullable=False)
    concept_title = Column(String(160), nullable=True)
    flavor_text = Column(Text, nullable=True)
    artwork_path = Column(String(255), nullable=True)
    thumb_path = Column(String(255), nullable=True)
    latitude = Column(Float, nullable=False)
    longitude = Column(Float, nullable=False)
    active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class UserBarCapture(Base):
    """Capture unique d'un bar par un utilisateur (1re validation à ≤ 500 m)."""

    __tablename__ = "user_bar_captures"
    __table_args__ = (
        UniqueConstraint("user_id", "bar_id", name="uq_user_bar_capture"),
        Index(
            "ix_user_bar_captures_pending",
            "user_id",
            postgresql_where=text("revealed_at IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    bar_id = Column(
        String(96),
        ForeignKey("bars.id", ondelete="RESTRICT"),
        nullable=False,
    )
    apero_id = Column(
        Integer,
        ForeignKey("aperos.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    captured_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    reward_pills_awarded = Column(Integer, nullable=False)
    # Trophées (badges) gagnés par le flux qui a débloqué la carte.
    trophies_awarded = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    revealed_at = Column(DateTime(timezone=True), nullable=True)
