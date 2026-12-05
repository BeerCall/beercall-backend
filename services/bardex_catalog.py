"""Synchronisation de la table ``bars`` depuis les fichiers de ville v1.

Un fichier décrit une ville entière : les bars présents sont créés, mis à jour
ou réactivés (upsert par ``id``), ceux de la même ville absents passent à
``active = false`` ; aucune ligne n'est jamais supprimée. Chaque fichier est
une transaction indépendante : une erreur est rapportée sans empêcher la
synchronisation des autres villes (démarrage du backend).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models.bardex import Bar

logger = logging.getLogger("bardex_catalog")

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "bardex"

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_RARITIES = {"common", "rare", "epic", "legendary"}


class CatalogFileError(ValueError):
    """Fichier de ville illisible, invalide ou incohérent."""


@dataclass(frozen=True)
class CityCatalog:
    city: str
    bars: list[dict[str, Any]]


def _bar_record(bar: dict[str, Any], city: str) -> dict[str, Any]:
    """Valide une entrée v1 et la convertit en colonnes de ``bars``."""
    gradient = bar.get("gradient") or []
    problems = [
        message
        for ok, message in (
            (bar.get("city") == city, "ville incohérente"),
            (bool(_SLUG.fullmatch(str(bar.get("id", "")))), "id invalide"),
            (bar.get("rarity") in _RARITIES, "rareté invalide"),
            (
                len(gradient) == 3
                and all(_HEX.fullmatch(str(stop)) for stop in gradient),
                "dégradé invalide",
            ),
            (
                type(bar.get("rewardPills")) is int
                and bar["rewardPills"] >= 0,
                "rewardPills invalide",
            ),
            (
                isinstance(bar.get("lat"), (int, float))
                and -90 <= bar["lat"] <= 90,
                "latitude invalide",
            ),
            (
                isinstance(bar.get("lng"), (int, float))
                and -180 <= bar["lng"] <= 180,
                "longitude invalide",
            ),
        )
        if not ok
    ]
    if problems:
        raise CatalogFileError(f"{bar.get('id')}: {', '.join(problems)}")
    return {
        "id": bar["id"],
        "city": city,
        "dex_num": str(bar["dexNum"]),
        "name": str(bar["name"]),
        "address": bar.get("address") or None,
        "district": bar.get("district") or None,
        "type": bar["type"],
        "icon": bar["icon"],
        "rarity": bar["rarity"],
        "rarity_label": bar["rarityLabel"],
        "gradient": ",".join(stop.lower() for stop in gradient),
        "reward_pills": bar["rewardPills"],
        "concept_title": bar.get("conceptTitle") or None,
        "flavor_text": bar.get("flavorText") or None,
        "artwork_path": bar.get("artwork") or None,
        "thumb_path": bar.get("thumb") or None,
        "latitude": bar["lat"],
        "longitude": bar["lng"],
    }


def read_catalog(path: str | Path) -> CityCatalog:
    """Lit et valide un fichier v1 sans toucher à la base."""
    with open(path, encoding="utf-8") as stream:
        payload = json.load(stream)
    bars = payload.get("bars", [])
    if (
        payload.get("schemaVersion") != 1
        or not isinstance(payload.get("city"), str)
        or not isinstance(bars, list)
    ):
        raise CatalogFileError(f"{path}: en-tête v1 invalide")
    records = [_bar_record(bar, payload["city"]) for bar in bars]
    ids = [record["id"] for record in records]
    if len(ids) != len(set(ids)):
        raise CatalogFileError(f"{path}: identifiants dupliqués")
    dex_nums = [record["dex_num"] for record in records]
    if len(dex_nums) != len(set(dex_nums)):
        raise CatalogFileError(f"{path}: numéros de dex dupliqués")
    return CityCatalog(payload["city"], records)


def _empty_report(city: str) -> dict[str, Any]:
    return {
        "city": city,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "deactivated": 0,
        "reactivated": 0,
        "errors": [],
    }


def _ensure_city(db: Session, catalog: CityCatalog) -> None:
    """Refuse un id déjà rattaché à une autre ville."""
    foreign = (
        db.query(Bar.id)
        .filter(
            Bar.id.in_([record["id"] for record in catalog.bars]),
            Bar.city != catalog.city,
        )
        .all()
    )
    if foreign:
        raise CatalogFileError(
            "identifiants déjà rattachés à une autre ville : "
            + ", ".join(row_id for (row_id,) in foreign)
        )


def _assign(row: Bar, values: dict[str, Any]) -> None:
    for key, value in values.items():
        setattr(row, key, value)
    row.active = True


def _apply_catalog(
    db: Session, catalog: CityCatalog, dry_run: bool
) -> dict[str, Any]:
    report = _empty_report(catalog.city)
    rows = {
        row.id: row for row in db.query(Bar).filter(Bar.city == catalog.city).all()
    }
    for values in catalog.bars:
        row = rows.pop(values["id"], None)
        if row is None:
            report["created"] += 1
            if not dry_run:
                db.add(Bar(**values, active=True))
        elif not row.active or any(
            getattr(row, key) != value for key, value in values.items()
        ):
            report["reactivated" if not row.active else "updated"] += 1
            if not dry_run:
                _assign(row, values)
        else:
            report["unchanged"] += 1
    for row in rows.values():
        if row.active:
            report["deactivated"] += 1
            if not dry_run:
                row.active = False
    if not dry_run:
        db.flush()
    return report


def sync_catalog(
    db: Session,
    paths: Iterable[str | Path],
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Synchronise une ville par fichier ; une erreur est rapportée, pas levée."""
    reports: list[dict[str, Any]] = []
    for path in paths:
        try:
            catalog = read_catalog(path)
            _ensure_city(db, catalog)
            report = _apply_catalog(db, catalog, dry_run)
            if dry_run:
                db.rollback()
            else:
                db.commit()
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            SQLAlchemyError,
        ) as error:
            db.rollback()
            logger.error("catalogue Bardex %s : %s", path, error)
            report = _empty_report(Path(path).stem)
            report["errors"] = [str(error)]
        reports.append(report)
    return reports
