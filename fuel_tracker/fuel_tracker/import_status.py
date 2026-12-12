"""Czas ostatniego udanego pobrania cen paliw (encja `last_ok`, czytana przez
monitor nocnych importów w HA).

Trzymany w tabeli `settings` poza SETTINGS_TYPES, więc przeżywa restart i nie
trafia do UI ustawień.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone

from . import prices

log = logging.getLogger(__name__)

_LAST_OK_KEY = "import_last_ok"
# prices.fetch_region_prices() łyka błędy sieci i parsowania — zwraca {}.
_NO_PRICES = "brak cen"


def record(conn: sqlite3.Connection, error: str | None = None,
           now: datetime | None = None) -> dict:
    """Zapisuje wynik przebiegu i zwraca wartości encji dla publishera. Po
    błędzie czas ostatniego sukcesu zostaje."""
    attempt = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    if error is None:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_LAST_OK_KEY, attempt))
        conn.commit()
    row = conn.execute("SELECT value FROM settings WHERE key = ?",
                       (_LAST_OK_KEY,)).fetchone()
    return {
        "last_ok": row["value"] if row else None,
        "last_ok_attrs": {"last_attempt": attempt, "last_error": error},
    }


def refresh(conn: sqlite3.Connection, region: str) -> tuple[dict, dict]:
    """prices.refresh() z zapisem wyniku: (pobrane ceny, wartości encji).
    Z wyjątku tylko typ — treść bywa długa i zawiera adresy zapytań."""
    try:
        fetched = prices.refresh(conn, region)
        error = None if fetched else _NO_PRICES
    except Exception as exc:
        log.exception("Odświeżenie cen paliw nieudane")
        fetched, error = {}, type(exc).__name__
    return fetched, record(conn, error)
