"""Bornes communes des identifiants SQL exposés par l'API.

Les identifiants de route sont strictement ASCII et bornés avant toute
conversion, pour éviter aussi bien les chiffres Unicode (`²`) que les
dépassements d'`Integer` PostgreSQL.
"""
import re
from typing import Optional

_POSITIVE_SQL_ID = re.compile(r"[1-9][0-9]*")
MAX_SQL_INTEGER = 2_147_483_647


def parse_positive_sql_id(raw: str) -> Optional[int]:
    """Renvoie l'identifiant positif, ou None s'il est invalide ou hors bornes.

    Refus AVANT int() : une chaîne de plus de 10 chiffres dépasse de toute
    façon l'Integer PostgreSQL et Python peut refuser la conversion au-delà
    de sa limite interne (~4300 chiffres).
    """
    if len(raw) > 10 or _POSITIVE_SQL_ID.fullmatch(raw) is None:
        return None
    number = int(raw)
    return number if number <= MAX_SQL_INTEGER else None
