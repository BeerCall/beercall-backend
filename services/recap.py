"""Calculs du récap annuel, strictement en lecture (contrat R0 §14).

Le service ne modifie ni ne commite jamais la base : l'expiration d'un apéro est
calculée en mémoire (`fin = ended_at, sinon started_at + 4 h`). Les erreurs de
domaine sont `ValueError` (année invalide), `LookupError` (squad inconnue) et
`PermissionError` (non-membre) ; le routeur les traduit en 422/404/403.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo, available_timezones

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from models.apero import Apero, AperoParticipant, AperoStatus, ParticipationStatus
from models.bardex import Bar, UserBarCapture
from models.gamification import Skin, user_skins
from models.squad import Squad
from models.user import User
from schemas.recap import (
    PersonalRecap,
    RecapAperoMoment,
    RecapBardex,
    RecapBardexCard,
    RecapFavoriteHour,
    RecapFavoritePlace,
    RecapFavoriteWeekday,
    RecapFriend,
    RecapHibernation,
    RecapHibernationRank,
    RecapMySquad,
    RecapPeakDay,
    RecapPeriod,
    RecapPlayerRank,
    RecapPoolRank,
    RecapReaction,
    RecapRushWeek,
    RecapSpenderRank,
    RecapSquadRef,
    RecapStreak,
    RecapTotals,
    RecapUser,
    SquadRecap,
)
from services.avatar_sprites import avatar_sprites_for

DEFAULT_TIMEZONE = "Europe/Paris"
MIN_YEAR = 2024
APERO_DURATION = timedelta(hours=4)
COUNTED_STATUSES = (AperoStatus.ACTIVE, AperoStatus.ENDED)
_RARITY_ORDER = {"common": 0, "rare": 1, "epic": 2, "legendary": 3}
_STATE_ORDER = {"ranked": 0, "single_apero": 1, "never_came": 2}


@dataclass(frozen=True)
class _Period:
    year: int
    timezone: str
    zone: ZoneInfo
    start: datetime
    end: datetime
    as_of: datetime

    @property
    def is_partial(self) -> bool:
        return self.as_of < self.end


@dataclass(frozen=True)
class _AperoRow:
    apero_id: int
    squad_id: int
    creator_id: int
    location_name: Optional[str]
    photo_path: Optional[str]
    bar_id: Optional[str]
    created_at: datetime
    status: AperoStatus
    started_at: datetime
    ended_at: Optional[datetime]


@dataclass(frozen=True)
class _JoinedApero(_AperoRow):
    joined_at: datetime
    participant_photo_path: Optional[str]


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _local(value: datetime, period: _Period) -> datetime:
    return _as_utc(value).astimezone(period.zone)


@lru_cache(maxsize=1)
def _available_timezones() -> FrozenSet[str]:
    return frozenset(available_timezones())


def _resolve_timezone(tz: Optional[str]) -> str:
    """Fuseau IANA demandé, repli silencieux sur Europe/Paris."""
    if tz and tz in _available_timezones():
        return tz
    return DEFAULT_TIMEZONE


def _build_period(year: Optional[int], tz_name: str) -> _Period:
    zone = ZoneInfo(tz_name)
    now = datetime.now(timezone.utc).astimezone(zone)
    if year is None:
        year = now.year
    if year < MIN_YEAR or year > now.year:
        raise ValueError("Année invalide.")
    return _Period(
        year=year,
        timezone=tz_name,
        zone=zone,
        start=datetime(year, 1, 1, tzinfo=zone),
        end=datetime(year + 1, 1, 1, tzinfo=zone),
        as_of=now,
    )


def _period_schema(period: _Period) -> RecapPeriod:
    return RecapPeriod(
        year=period.year,
        timezone=period.timezone,
        from_=_local(period.start, period),
        to=_local(period.end, period),
        as_of=_local(period.as_of, period),
        is_partial=period.is_partial,
    )


def _recap_user(user: User) -> RecapUser:
    return RecapUser(
        id=f"u_{user.id}",
        username=user.username,
        avatar_sprites=avatar_sprites_for(user),
    )


def _squad_ref(squad: Squad) -> RecapSquadRef:
    return RecapSquadRef(
        id=f"sq_{squad.id}",
        name=squad.name,
        icon=squad.icon or "beer",
        color=squad.color or "#FFCC00",
    )


def _local_date(value: datetime, period: _Period) -> date:
    return _as_utc(value).astimezone(period.zone).date()


def _effective_end(row: _AperoRow) -> datetime:
    if row.ended_at is not None:
        return _as_utc(row.ended_at)
    return _as_utc(row.started_at) + APERO_DURATION


def _is_closed(row: _AperoRow, as_of: datetime) -> bool:
    if row.status == AperoStatus.ENDED:
        return True
    return _effective_end(row) <= as_of


def _joined_aperos(db: Session, user_id: int, period: _Period) -> List[_JoinedApero]:
    rows = (
        db.query(
            Apero.id,
            Apero.squad_id,
            Apero.creator_id,
            Apero.location_name,
            Apero.photo_path,
            Apero.bar_id,
            Apero.created_at,
            Apero.status,
            Apero.started_at,
            Apero.ended_at,
            AperoParticipant.created_at.label("joined_at"),
            AperoParticipant.photo_path.label("participant_photo_path"),
        )
        .join(AperoParticipant, AperoParticipant.apero_id == Apero.id)
        .filter(
            AperoParticipant.user_id == user_id,
            AperoParticipant.status == ParticipationStatus.JOINED,
            Apero.status.in_(COUNTED_STATUSES),
            Apero.started_at.isnot(None),
            Apero.started_at >= period.start,
            Apero.started_at < period.end,
        )
        .all()
    )
    return [
        _JoinedApero(
            apero_id=row[0],
            squad_id=row[1],
            creator_id=row[2],
            location_name=row[3],
            photo_path=row[4],
            bar_id=row[5],
            created_at=_as_utc(row[6]),
            status=row[7],
            started_at=_as_utc(row[8]),
            ended_at=_as_utc(row[9]) if row[9] is not None else None,
            joined_at=_as_utc(row[10]),
            participant_photo_path=row[11],
        )
        for row in rows
    ]


def _joined_started_at(db: Session, user_id: int) -> List[datetime]:
    """Dates de début (distinctes) de tous les apéros rejoints, pour available_years."""
    rows = (
        db.query(Apero.started_at)
        .join(AperoParticipant, AperoParticipant.apero_id == Apero.id)
        .filter(
            AperoParticipant.user_id == user_id,
            AperoParticipant.status == ParticipationStatus.JOINED,
            Apero.status.in_(COUNTED_STATUSES),
            Apero.started_at.isnot(None),
        )
        .distinct()
        .all()
    )
    return [row[0] for row in rows]


def _squad_aperos(
    db: Session, squad_ids: Sequence[int], period: _Period
) -> List[_AperoRow]:
    if not squad_ids:
        return []
    rows = (
        db.query(
            Apero.id,
            Apero.squad_id,
            Apero.creator_id,
            Apero.location_name,
            Apero.photo_path,
            Apero.bar_id,
            Apero.created_at,
            Apero.status,
            Apero.started_at,
            Apero.ended_at,
        )
        .filter(
            Apero.squad_id.in_(list(squad_ids)),
            Apero.status.in_(COUNTED_STATUSES),
            Apero.started_at.isnot(None),
            Apero.started_at >= period.start,
            Apero.started_at < period.end,
        )
        .all()
    )
    return [
        _AperoRow(
            apero_id=row[0],
            squad_id=row[1],
            creator_id=row[2],
            location_name=row[3],
            photo_path=row[4],
            bar_id=row[5],
            created_at=_as_utc(row[6]),
            status=row[7],
            started_at=_as_utc(row[8]),
            ended_at=_as_utc(row[9]) if row[9] is not None else None,
        )
        for row in rows
    ]


def _statuses_for(db: Session, user_id: int, apero_ids: Sequence[int]) -> Dict[int, ParticipationStatus]:
    if not apero_ids:
        return {}
    rows = (
        db.query(AperoParticipant.apero_id, AperoParticipant.status)
        .filter(
            AperoParticipant.user_id == user_id,
            AperoParticipant.apero_id.in_(list(apero_ids)),
        )
        .all()
    )
    return {apero_id: status for apero_id, status in rows}


def _squad_origins(db: Session, user_id: int) -> Dict[int, datetime]:
    """Plus petit created_at des apéros créés ou rejoints, par squad (historique)."""
    origins: Dict[int, datetime] = {}
    created_rows = (
        db.query(Apero.squad_id, func.min(Apero.created_at))
        .filter(Apero.creator_id == user_id)
        .group_by(Apero.squad_id)
        .all()
    )
    for squad_id, first in created_rows:
        origins[squad_id] = _as_utc(first)
    joined_rows = (
        db.query(Apero.squad_id, func.min(Apero.created_at))
        .join(AperoParticipant, AperoParticipant.apero_id == Apero.id)
        .filter(
            AperoParticipant.user_id == user_id,
            AperoParticipant.status == ParticipationStatus.JOINED,
        )
        .group_by(Apero.squad_id)
        .all()
    )
    for squad_id, first in joined_rows:
        value = _as_utc(first)
        existing = origins.get(squad_id)
        if existing is None or value < existing:
            origins[squad_id] = value
    return origins


def _better_run(
    count: int,
    start: datetime,
    squad_id: int,
    best: Optional[Tuple[int, datetime, datetime, int]],
) -> bool:
    if best is None:
        return True
    best_count, best_start, _best_end, best_squad = best
    if count != best_count:
        return count > best_count
    if start != best_start:
        return start < best_start
    return squad_id < best_squad


def _streaks(
    db: Session,
    user_id: int,
    period: _Period,
    origins: Dict[int, datetime],
    squad_by_id: Dict[int, Squad],
) -> Tuple[Optional[RecapStreak], Optional[RecapStreak], int]:
    """Séries de présence et de dodo, par squad, sur les apéros éligibles de l'année."""
    rows = _squad_aperos(db, list(origins), period)
    statuses = _statuses_for(db, user_id, [row.apero_id for row in rows])
    per_squad: Dict[int, List[_AperoRow]] = {}
    for row in rows:
        if row.created_at < origins[row.squad_id]:
            continue
        per_squad.setdefault(row.squad_id, []).append(row)

    best_presence: Optional[Tuple[int, datetime, datetime, int]] = None
    best_unanswered: Optional[Tuple[int, datetime, datetime, int]] = None
    unanswered_count = 0
    for squad_id, items in per_squad.items():
        items.sort(key=lambda row: (row.started_at, row.apero_id))
        run_count = 0
        run_start: Optional[datetime] = None
        run_end: Optional[datetime] = None
        dodo_count = 0
        dodo_start: Optional[datetime] = None
        dodo_end: Optional[datetime] = None
        for row in items:
            status = statuses.get(row.apero_id)
            if status == ParticipationStatus.JOINED:
                if run_count == 0:
                    run_start = row.started_at
                run_count += 1
                run_end = row.started_at
                if run_start is not None and run_end is not None and _better_run(
                    run_count, run_start, squad_id, best_presence
                ):
                    best_presence = (run_count, run_start, run_end, squad_id)
            elif status is None and not _is_closed(row, period.as_of):
                continue
            else:
                run_count = 0
                run_start = None
                run_end = None

            is_dodo = status is None or status == ParticipationStatus.GHOST
            if is_dodo:
                if not _is_closed(row, period.as_of):
                    continue
                if dodo_count == 0:
                    dodo_start = row.started_at
                dodo_count += 1
                dodo_end = row.started_at
                unanswered_count += 1
                if dodo_start is not None and dodo_end is not None and _better_run(
                    dodo_count, dodo_start, squad_id, best_unanswered
                ):
                    best_unanswered = (dodo_count, dodo_start, dodo_end, squad_id)
            else:
                dodo_count = 0
                dodo_start = None
                dodo_end = None

    def as_streak(best: Optional[Tuple[int, datetime, datetime, int]]) -> Optional[RecapStreak]:
        if best is None:
            return None
        count, start, end, squad_id = best
        return RecapStreak(
            count=count,
            squad=_squad_ref(squad_by_id[squad_id]),
            from_at=_local(start, period),
            to_at=_local(end, period),
        )

    return as_streak(best_presence), as_streak(best_unanswered), unanswered_count


def _longest_gap(
    entries: Sequence[Tuple[datetime, int]], period: _Period
) -> Optional[Tuple[int, datetime, datetime]]:
    if len(entries) < 2:
        return None
    best: Optional[Tuple[int, datetime, datetime]] = None
    previous = entries[0]
    for current in entries[1:]:
        days = (_local_date(current[0], period) - _local_date(previous[0], period)).days
        if best is None or days > best[0]:
            best = (days, previous[0], current[0])
        previous = current
    return best


def _rush_week(year_joined: Sequence[_JoinedApero], period: _Period) -> Optional[RecapRushWeek]:
    if not year_joined:
        return None
    buckets: Dict[date, int] = {}
    for row in year_joined:
        local = _local_date(row.started_at, period)
        monday = local - timedelta(days=local.weekday())
        buckets[monday] = buckets.get(monday, 0) + 1
    best_monday = min(buckets, key=lambda monday: (-buckets[monday], monday))
    start = max(best_monday, date(period.year, 1, 1))
    end = min(best_monday + timedelta(days=6), date(period.year, 12, 31))
    return RecapRushWeek(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        apero_count=buckets[best_monday],
    )


def _peak_day(year_joined: Sequence[_JoinedApero], period: _Period) -> Optional[RecapPeakDay]:
    if not year_joined:
        return None
    buckets: Dict[date, int] = {}
    for row in year_joined:
        local = _local_date(row.started_at, period)
        buckets[local] = buckets.get(local, 0) + 1
    best_day = min(buckets, key=lambda local: (-buckets[local], local))
    return RecapPeakDay(date=best_day.isoformat(), apero_count=buckets[best_day])


def _favorite_weekday(
    year_joined: Sequence[_JoinedApero], period: _Period
) -> Optional[RecapFavoriteWeekday]:
    if not year_joined:
        return None
    buckets: Dict[int, int] = {}
    for row in year_joined:
        weekday = row.started_at.astimezone(period.zone).isoweekday()
        buckets[weekday] = buckets.get(weekday, 0) + 1
    best = min(buckets, key=lambda value: (-buckets[value], value))
    return RecapFavoriteWeekday(weekday=best, apero_count=buckets[best])


def _favorite_hour(
    year_joined: Sequence[_JoinedApero], period: _Period
) -> Optional[RecapFavoriteHour]:
    if not year_joined:
        return None
    buckets: Dict[int, int] = {}
    for row in year_joined:
        hour = row.started_at.astimezone(period.zone).hour
        buckets[hour] = buckets.get(hour, 0) + 1
    best = min(buckets, key=lambda value: (-buckets[value], value))
    return RecapFavoriteHour(hour=best, apero_count=buckets[best])


def _favorite_place(
    db: Session,
    user_id: int,
    year_joined: Sequence[_JoinedApero],
    bars_by_id: Dict[str, Bar],
    period: _Period,
) -> Optional[RecapFavoritePlace]:
    if not year_joined:
        return None
    bar_rows = [row for row in year_joined if row.bar_id]
    if bar_rows:
        visits: Dict[str, int] = {}
        last_visit: Dict[str, datetime] = {}
        for row in bar_rows:
            bar_id = row.bar_id or ""
            visits[bar_id] = visits.get(bar_id, 0) + 1
            if bar_id not in last_visit or row.started_at > last_visit[bar_id]:
                last_visit[bar_id] = row.started_at
        ordered = sorted(
            visits,
            key=lambda bar_id: (
                -visits[bar_id],
                -last_visit[bar_id].timestamp(),
                bars_by_id[bar_id].name,
                bar_id,
            ),
        )
        best_id = ordered[0]
        bar = bars_by_id[best_id]
        revealed = (
            db.query(UserBarCapture.id)
            .filter(
                UserBarCapture.user_id == user_id,
                UserBarCapture.bar_id == best_id,
                UserBarCapture.revealed_at.isnot(None),
            )
            .first()
        )
        return RecapFavoritePlace(
            kind="bar",
            name=bar.name,
            visit_count=visits[best_id],
            bar_id=best_id,
            icon=bar.icon,
            city=bar.city,
            thumb_url=bar.thumb_path if revealed is not None else None,
        )

    buckets: Dict[str, Tuple[int, datetime, str]] = {}
    for row in sorted(year_joined, key=lambda item: (item.started_at, item.apero_id)):
        name = (row.location_name or "").strip()
        if not name:
            continue
        key = name.casefold()
        count = buckets[key][0] if key in buckets else 0
        buckets[key] = (count + 1, row.started_at, name)
    if not buckets:
        return None
    ordered_names = sorted(
        buckets,
        key=lambda key: (-buckets[key][0], -buckets[key][1].timestamp(), buckets[key][2]),
    )
    best_key = ordered_names[0]
    count, _last, display = buckets[best_key]
    return RecapFavoritePlace(
        kind="name",
        name=display,
        visit_count=count,
        bar_id=None,
        icon=None,
        city=None,
        thumb_url=None,
    )


def _bardex(
    db: Session, user_id: int, period: _Period
) -> RecapBardex:
    rows = (
        db.query(UserBarCapture, Bar)
        .join(Bar, Bar.id == UserBarCapture.bar_id)
        .filter(
            UserBarCapture.user_id == user_id,
            UserBarCapture.revealed_at.isnot(None),
            UserBarCapture.captured_at >= period.start,
            UserBarCapture.captured_at < period.end,
        )
        .all()
    )
    in_year = list(rows)
    if not in_year:
        return RecapBardex(capture_count=0, best_card=None)
    in_year.sort(
        key=lambda pair: (
            -_RARITY_ORDER.get(pair[1].rarity, 0),
            -_as_utc(pair[0].captured_at).timestamp(),
            pair[1].id,
        )
    )
    capture, bar = in_year[0]
    best_card = RecapBardexCard(
        bar_id=bar.id,
        name=bar.name,
        icon=bar.icon,
        city=bar.city,
        rarity=bar.rarity,
        rarity_label=bar.rarity_label,
        thumb_url=bar.thumb_path,
        captured_at=_local(capture.captured_at, period),
    )
    return RecapBardex(capture_count=len(in_year), best_card=best_card)


def _reaction(year_joined: Sequence[_JoinedApero]) -> Optional[RecapReaction]:
    samples: List[float] = []
    for row in year_joined:
        is_initiator = (
            row.participant_photo_path is not None
            and row.participant_photo_path == row.photo_path
        )
        if is_initiator:
            continue
        samples.append(max(0.0, (row.joined_at - row.started_at).total_seconds()))
    if not samples:
        return None
    return RecapReaction(
        average_seconds=int(round(sum(samples) / len(samples))),
        best_seconds=int(round(min(samples))),
        sample_count=len(samples),
    )


def _hibernation(
    year_joined: Sequence[_JoinedApero], period: _Period
) -> Optional[RecapHibernation]:
    ordered = sorted(year_joined, key=lambda row: (row.started_at, row.apero_id))
    gap = _longest_gap([(row.started_at, row.apero_id) for row in ordered], period)
    if gap is None:
        return None
    days, start, end = gap
    return RecapHibernation(days=days, from_at=_local(start, period), to_at=_local(end, period))


def _place_name(row: _AperoRow, bars_by_id: Dict[str, Bar]) -> Optional[str]:
    if row.bar_id:
        return bars_by_id[row.bar_id].name
    return row.location_name


def _moment(
    row: _JoinedApero,
    bars_by_id: Dict[str, Bar],
    squad_by_id: Dict[int, Squad],
    period: _Period,
) -> RecapAperoMoment:
    return RecapAperoMoment(
        started_at=_local(row.started_at, period),
        place_name=_place_name(row, bars_by_id),
        squad=_squad_ref(squad_by_id[row.squad_id]),
    )


def get_personal_recap(
    db: Session,
    user: User,
    year: Optional[int],
    tz: Optional[str],
) -> PersonalRecap:
    period = _build_period(year, _resolve_timezone(tz))
    year_joined = _joined_aperos(db, user.id, period)
    origins = _squad_origins(db, user.id)

    my_squad_ids = [squad.id for squad in user.squads]
    current_squads = (
        db.query(Squad)
        .options(joinedload(Squad.members))
        .filter(Squad.id.in_(my_squad_ids))
        .all()
        if my_squad_ids
        else []
    )
    ref_squad_ids = {row.squad_id for row in year_joined} | set(origins)
    squad_by_id = {
        squad.id: squad
        for squad in (
            db.query(Squad).filter(Squad.id.in_(ref_squad_ids)).all()
            if ref_squad_ids
            else []
        )
    }
    for squad in current_squads:
        squad_by_id.setdefault(squad.id, squad)

    bar_ids = {row.bar_id for row in year_joined if row.bar_id}
    bars_by_id = {
        bar.id: bar
        for bar in (
            db.query(Bar).filter(Bar.id.in_(bar_ids)).all() if bar_ids else []
        )
    }

    my_counts: Dict[int, int] = {}
    for row in year_joined:
        my_counts[row.squad_id] = my_counts.get(row.squad_id, 0) + 1
    squads = [
        RecapMySquad(
            **_squad_ref(squad).model_dump(),
            my_apero_count=my_counts.get(squad.id, 0),
            member_count=len(squad.members),
        )
        for squad in current_squads
    ]
    squads.sort(key=lambda item: (-item.my_apero_count, item.name, int(item.id[3:])))

    started_by_apero = {row.apero_id: row.started_at for row in year_joined}
    friend_shared: Dict[int, List[datetime]] = {}
    if started_by_apero:
        participant_rows = (
            db.query(AperoParticipant.apero_id, AperoParticipant.user_id)
            .filter(
                AperoParticipant.apero_id.in_(list(started_by_apero)),
                AperoParticipant.status == ParticipationStatus.JOINED,
                AperoParticipant.user_id != user.id,
            )
            .all()
        )
        for apero_id, other_id in participant_rows:
            friend_shared.setdefault(other_id, []).append(started_by_apero[apero_id])
    friend_users = (
        db.query(User).filter(User.id.in_(list(friend_shared))).all()
        if friend_shared
        else []
    )
    friend_entries = [
        (friend, len(friend_shared[friend.id]), max(friend_shared[friend.id]))
        for friend in friend_users
    ]
    friend_entries.sort(
        key=lambda item: (
            -item[1],
            -item[2].timestamp(),
            item[0].username.casefold(),
            item[0].id,
        )
    )
    friend_counts = [entry[1] for entry in friend_entries]
    best_friends = [
        RecapFriend(
            rank=1 + sum(1 for value in friend_counts if value > shared_count),
            user=_recap_user(friend),
            shared_count=shared_count,
            last_shared_at=_local(last_shared, period),
        )
        for friend, shared_count, last_shared in friend_entries[:3]
    ]

    declined_rows = (
        db.query(Apero.started_at)
        .join(AperoParticipant, AperoParticipant.apero_id == Apero.id)
        .filter(
            AperoParticipant.user_id == user.id,
            AperoParticipant.status == ParticipationStatus.DECLINED,
            Apero.status.in_(COUNTED_STATUSES),
            Apero.started_at.isnot(None),
            Apero.started_at >= period.start,
            Apero.started_at < period.end,
        )
        .all()
    )
    declined_count = len(declined_rows)

    ordered = sorted(year_joined, key=lambda row: (row.started_at, row.apero_id))
    first_apero = _moment(ordered[0], bars_by_id, squad_by_id, period) if ordered else None
    last_apero = _moment(ordered[-1], bars_by_id, squad_by_id, period) if ordered else None

    longest_streak, unanswered_streak, unanswered_count = _streaks(
        db, user.id, period, origins, squad_by_id
    )

    night_count = sum(
        1
        for row in year_joined
        if row.started_at.astimezone(period.zone).hour >= 22
        or row.started_at.astimezone(period.zone).hour < 5
    )

    joined_years = {
        _local_date(started_at, period).year
        for started_at in _joined_started_at(db, user.id)
    }
    available_years = sorted(
        (value for value in joined_years if value >= MIN_YEAR), reverse=True
    )
    hosted_count = (
        db.query(func.count(Apero.id))
        .filter(
            Apero.creator_id == user.id,
            Apero.status.in_(COUNTED_STATUSES),
            Apero.started_at.isnot(None),
            Apero.started_at >= period.start,
            Apero.started_at < period.end,
        )
        .scalar()
        or 0
    )

    return PersonalRecap(
        period=_period_schema(period),
        available_years=available_years,
        me=_recap_user(user),
        squads=squads,
        totals=RecapTotals(
            apero_count=len(year_joined),
            hosted_count=hosted_count,
            declined_count=declined_count,
            unanswered_count=unanswered_count,
            night_count=night_count,
            friend_count=len(friend_shared),
            squad_count=len(my_counts),
            bar_count=len(bar_ids),
            city_count=len({bar.city for bar in bars_by_id.values()}),
        ),
        first_apero=first_apero,
        last_apero=last_apero,
        best_friends=best_friends,
        rush_week=_rush_week(year_joined, period),
        peak_day=_peak_day(year_joined, period),
        favorite_place=_favorite_place(db, user.id, year_joined, bars_by_id, period),
        bardex=_bardex(db, user.id, period),
        favorite_weekday=_favorite_weekday(year_joined, period),
        favorite_hour=_favorite_hour(year_joined, period),
        reaction=_reaction(year_joined),
        longest_streak=longest_streak,
        unanswered_streak=unanswered_streak,
        hibernation=_hibernation(year_joined, period),
    )


def get_squad_recap(
    db: Session,
    current_user: User,
    squad_id: int,
    year: Optional[int],
    tz: Optional[str],
) -> SquadRecap:
    period = _build_period(year, _resolve_timezone(tz))
    squad = (
        db.query(Squad)
        .options(joinedload(Squad.members))
        .filter(Squad.id == squad_id)
        .first()
    )
    if squad is None:
        raise LookupError("Squad introuvable")
    members = list(squad.members)
    if not any(member.id == current_user.id for member in members):
        raise PermissionError("Tu ne fais pas partie de cette Squad")

    counted = _squad_aperos(db, [squad_id], period)
    counted_ids = {row.apero_id for row in counted}
    started_by_apero = {row.apero_id: row.started_at for row in counted}

    joined_counts: Dict[int, int] = {}
    declined_counts: Dict[int, int] = {}
    joined_aperos: Dict[int, List[Tuple[datetime, int]]] = {}
    if counted_ids:
        participant_rows = (
            db.query(
                AperoParticipant.apero_id,
                AperoParticipant.user_id,
                AperoParticipant.status,
            )
            .filter(
                AperoParticipant.apero_id.in_(list(counted_ids)),
                AperoParticipant.status.in_(
                    [ParticipationStatus.JOINED, ParticipationStatus.DECLINED]
                ),
            )
            .all()
        )
        for apero_id, member_id, status in participant_rows:
            if status == ParticipationStatus.JOINED:
                joined_counts[member_id] = joined_counts.get(member_id, 0) + 1
                joined_aperos.setdefault(member_id, []).append(
                    (started_by_apero[apero_id], apero_id)
                )
            else:
                declined_counts[member_id] = declined_counts.get(member_id, 0) + 1

    hosted_counts: Dict[int, int] = {}
    for row in counted:
        hosted_counts[row.creator_id] = hosted_counts.get(row.creator_id, 0) + 1

    player_entries = []
    for member in members:
        hosted = hosted_counts.get(member.id, 0)
        joined = joined_counts.get(member.id, 0)
        declined = declined_counts.get(member.id, 0)
        player_entries.append(
            (member, hosted, joined, declined, 50 * hosted + 30 * joined + 5 * declined)
        )
    player_entries.sort(
        key=lambda item: (
            -item[4],
            -item[2],
            item[0].username.casefold(),
            item[0].id,
        )
    )
    scores = [entry[4] for entry in player_entries]
    players = [
        RecapPlayerRank(
            rank=1 + sum(1 for value in scores if value > score),
            user=_recap_user(member),
            score=score,
            hosted_count=hosted,
            joined_count=joined,
            declined_count=declined,
        )
        for member, hosted, joined, declined, score in player_entries
    ]

    pool_entries = []
    for member in members:
        joined = joined_counts.get(member.id, 0)
        declined = declined_counts.get(member.id, 0)
        total = joined + declined
        ratio = round(declined / total, 4) if total else None
        pool_entries.append((member, declined, ratio))
    pool_entries.sort(
        key=lambda item: (
            -item[1],
            float("inf") if item[2] is None else -item[2],
            item[0].username.casefold(),
            item[0].id,
        )
    )
    declined_values = [entry[1] for entry in pool_entries]
    piscine = [
        RecapPoolRank(
            rank=1 + sum(1 for value in declined_values if value > declined),
            user=_recap_user(member),
            declined_count=declined,
            ratio=ratio,
        )
        for member, declined, ratio in pool_entries
    ]

    member_ids = [member.id for member in members]
    created_at = {member.id: _as_utc(member.created_at) for member in members}
    capsules: Dict[int, int] = {}
    item_counts: Dict[int, int] = {}
    purchase_rows = (
        db.query(user_skins.c.user_id, user_skins.c.unlocked_at, Skin.price_caps)
        .join(Skin, Skin.id == user_skins.c.skin_id)
        .filter(
            user_skins.c.user_id.in_(member_ids),
            Skin.price_caps > 0,
            user_skins.c.unlocked_at.isnot(None),
            user_skins.c.unlocked_at >= period.start,
            user_skins.c.unlocked_at < period.end,
        )
        .all()
    )
    for member_id, unlocked_at, price_caps in purchase_rows:
        unlocked = _as_utc(unlocked_at)
        if unlocked <= created_at[member_id] + timedelta(minutes=2):
            continue
        capsules[member_id] = capsules.get(member_id, 0) + price_caps
        item_counts[member_id] = item_counts.get(member_id, 0) + 1
    spender_entries = [
        (member, capsules.get(member.id, 0), item_counts.get(member.id, 0))
        for member in members
    ]
    spender_entries.sort(
        key=lambda item: (
            -item[1],
            -item[2],
            item[0].username.casefold(),
            item[0].id,
        )
    )
    capsule_values = [entry[1] for entry in spender_entries]
    spenders = [
        RecapSpenderRank(
            rank=1 + sum(1 for value in capsule_values if value > capsule_total),
            user=_recap_user(member),
            capsules=capsule_total,
            item_count=item_count,
        )
        for member, capsule_total, item_count in spender_entries
    ]

    hibernation_entries = []
    for member in members:
        entries = sorted(
            joined_aperos.get(member.id, []), key=lambda item: (item[0], item[1])
        )
        if len(entries) >= 2:
            gap = _longest_gap(entries, period)
            assert gap is not None
            hibernation_entries.append((member, "ranked", gap[0], gap[1], gap[2]))
        elif len(entries) == 1:
            hibernation_entries.append((member, "single_apero", None, None, None))
        else:
            hibernation_entries.append((member, "never_came", None, None, None))
    hibernation_entries.sort(
        key=lambda item: (
            _STATE_ORDER[item[1]],
            -(item[2] if item[2] is not None else -1),
            item[0].username.casefold(),
            item[0].id,
        )
    )
    ranked_days = [
        entry[2] for entry in hibernation_entries if entry[1] == "ranked"
    ]
    hibernation = []
    for member, state, days, from_at, to_at in hibernation_entries:
        rank = (
            1 + sum(1 for value in ranked_days if value is not None and value > days)
            if state == "ranked" and days is not None
            else None
        )
        hibernation.append(
            RecapHibernationRank(
                rank=rank,
                user=_recap_user(member),
                state=state,
                days=days,
                from_at=_local(from_at, period) if from_at is not None else None,
                to_at=_local(to_at, period) if to_at is not None else None,
            )
        )

    return SquadRecap(
        period=_period_schema(period),
        squad=_squad_ref(squad),
        me_id=f"u_{current_user.id}",
        member_count=len(members),
        apero_count=len(counted),
        players=players,
        piscine=piscine,
        spenders=spenders,
        hibernation=hibernation,
    )
