"""Import du catalogue Bardex (dry-run ou application).

Depuis ``beercall-backend`` :

    python -m scripts.bardex_import --all --dry-run
    python -m scripts.bardex_import --file data/bardex/bordeaux.json
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from db.database import SessionLocal
from services.bardex_catalog import DEFAULT_DATA_DIR, sync_catalog


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Synchronise la table bars avec les fichiers de ville Bardex."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--file", type=Path, help="Fichier de ville v1 à importer.")
    group.add_argument(
        "--all",
        action="store_true",
        help="Importe tous les fichiers de data/bardex (défaut).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Calcule le plan sans modifier la base.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    files = [args.file] if args.file else sorted(DEFAULT_DATA_DIR.glob("*.json"))
    db = SessionLocal()
    try:
        reports = sync_catalog(db, files, dry_run=args.dry_run)
    finally:
        db.close()

    print(json.dumps(reports, ensure_ascii=False, indent=2))
    return 1 if any(report["errors"] for report in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
