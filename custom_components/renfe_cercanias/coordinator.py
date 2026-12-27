"""Gestor GTFS y coordinador RT para Renfe Cercanias."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import logging
import os
import re
import sqlite3
import tempfile
import unicodedata
import zipfile
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import math
from typing import Any

from zoneinfo import ZoneInfo
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .secure_download import download_gtfs
from .realtime import TripUpdate, parse_trip_updates, prediction, resolve_updates, mapping, items, field
from .const import (
    DEFAULT_NUCLEUS,
    DOMAIN,
    GTFS_BATCH_SIZE,
    GTFS_MAX_AGE_SECS,
    GTFS_STATIC_URL,
    MADRID_LINES,
    MADRID_POPULAR_STATIONS,
    RT_POSITIONS_URL,
    RT_UPDATES_URL,
    SCAN_INTERVAL_SECS,
    TZ_MADRID,
)

_LOGGER = logging.getLogger(__name__)

# Cache timezone at module level to avoid blocking I/O in async functions
_TZ_MADRID = ZoneInfo(TZ_MADRID)


def _normalize_text(value: str) -> str:
    """Normaliza texto para busquedas tolerantes a mayusculas y acentos."""
    normalized = unicodedata.normalize("NFKD", (value or "").strip().lower())
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


class RenfeGtfsManager:
    """Gestiona descarga y cache del GTFS estatico en SQLite."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._db_path = hass.config.path("renfe_cercanias", "gtfs.db")
        self._lock = asyncio.Lock()

    def _needs_refresh(self) -> bool:
        if not os.path.exists(self._db_path):
            return True
        age = datetime.now().timestamp() - os.path.getmtime(self._db_path)
        return age > GTFS_MAX_AGE_SECS

    @staticmethod
    @contextlib.contextmanager
    def _iter_gtfs_csv(zf: zipfile.ZipFile, filename: str):
        """Abre un CSV del zip GTFS normalizando espacios en los nombres de columna."""
        with zf.open(filename) as f:
            reader = csv.DictReader(line.decode("utf-8-sig") for line in f)
            if reader.fieldnames:
                reader.fieldnames = [name.strip() for name in reader.fieldnames]
            yield reader

    def _is_db_usable(self) -> bool:
        """Valida que la cache SQLite tenga paradas y stop_sequence validos."""
        if not os.path.exists(self._db_path):
            return False
        try:
            with contextlib.closing(sqlite3.connect(self._db_path)) as conn:
                return self._validate_catalog(conn)
        except sqlite3.Error:
            return False

    @staticmethod
    def _validate_catalog(conn):
        # A stops-only or orphaned table is not a usable timetable.
        rows = conn.execute("""SELECT st.departure_time FROM stop_times st
            JOIN trips t ON t.trip_id=st.trip_id
            JOIN routes r ON r.route_id=t.route_id
            JOIN stops s ON s.stop_id=st.stop_id
            WHERE st.stop_sequence >= 0 AND
              (EXISTS (SELECT 1 FROM calendar c WHERE c.service_id=t.service_id)
              OR EXISTS (SELECT 1 FROM calendar_dates d WHERE d.service_id=t.service_id AND d.exception_type=1))""")
        for (dep,) in rows:
            try:
                RenfeGtfsManager._gtfs_time_to_secs(dep)
                return True
            except (ValueError,TypeError):
                continue
        return False

    def get_cache_status(self) -> dict[str, Any]:
        """Devuelve estado de la cache GTFS local para diagnostico."""
        exists = os.path.exists(self._db_path)
        status: dict[str, Any] = {
            "db_path": self._db_path,
            "downloaded": exists,
            "usable": False,
            "stops_count": 0,
            "db_size_bytes": 0,
            "last_download": None,
            "age_seconds": None,
        }

        if not exists:
            return status

        try:
            mtime = os.path.getmtime(self._db_path)
            status["last_download"] = datetime.fromtimestamp(mtime).isoformat()
            status["age_seconds"] = int(datetime.now().timestamp() - mtime)
            status["db_size_bytes"] = os.path.getsize(self._db_path)

            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            c.execute("SELECT COUNT(1) FROM stops")
            status["stops_count"] = int(c.fetchone()[0])
            conn.close()

            status["usable"] = self._is_db_usable()
        except Exception:
            _LOGGER.exception("Error leyendo estado de cache GTFS")

        return status

    async def force_refresh(self) -> None:
        """Fuerza refresco del GTFS estatico, ignorando edad de cache."""
        async with self._lock:
            _LOGGER.info("Forzando refresco manual de GTFS estatico...")
            zip_bytes = await self.hass.async_add_executor_job(self._download_sync)
            await self._async_build_db(zip_bytes)
            _LOGGER.info("Refresco manual GTFS completado: %s", self._db_path)

    async def ensure_gtfs(self) -> None:
        """Descarga y reconstruye la BD si esta caducada."""
        async with self._lock:
            needs_refresh, usable = await self.hass.async_add_executor_job(lambda: (self._needs_refresh(), self._is_db_usable()))
            if not needs_refresh and usable:
                return
            _LOGGER.info("Descargando GTFS estatico de Renfe...")
            try:
                zip_bytes = await self.hass.async_add_executor_job(self._download_sync)
                await self._async_build_db(zip_bytes)
            except Exception:
                if usable:
                    _LOGGER.warning("No se pudo actualizar GTFS; se conserva el catálogo local existente")
                    return
                raise
            _LOGGER.info("GTFS cargado en SQLite: %s", self._db_path)

    async def _async_build_db(self, zip_bytes):
        # Executor cancellation is cooperative only for the awaiting coroutine.
        # Keep the refresh lock until a started atomic replacement finishes.
        job = asyncio.ensure_future(self.hass.async_add_executor_job(self._build_db_sync, zip_bytes))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await job
            raise

    def _download_sync(self) -> bytes:
        return download_gtfs(GTFS_STATIC_URL)

    def _build_db_sync(self, zip_bytes: bytes) -> None:
        """Construye la BD SQLite a partir del zip GTFS."""
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        # A cancelled executor await does not cancel its thread. Unique temporary
        # files prevent concurrent rebuilds corrupting another writer's database.
        fd, tmp_path = tempfile.mkstemp(prefix="gtfs-", suffix=".tmp", dir=os.path.dirname(self._db_path))
        os.close(fd)
        conn = sqlite3.connect(tmp_path)
        try:
            c = conn.cursor()
            c.execute("PRAGMA journal_mode=DELETE")

            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                members = zf.infolist()
                if sum(member.file_size for member in members) > 512 * 1024 * 1024:
                    raise ValueError("GTFS expanded size exceeds limit")
                names = zf.namelist()

                c.execute("DROP TABLE IF EXISTS stops")
                c.execute(
                    """CREATE TABLE stops (
                    stop_id TEXT PRIMARY KEY,
                    stop_name TEXT,
                    stop_lat REAL,
                    stop_lon REAL
                )"""
                )
                with self._iter_gtfs_csv(zf, "stops.txt") as reader:
                    c.executemany(
                        "INSERT OR IGNORE INTO stops VALUES (?,?,?,?)",
                        [
                            (
                                (row.get("stop_id") or "").strip(),
                                (row.get("stop_name") or "").strip(),
                                float((row.get("stop_lat") or "0").strip() or 0),
                                float((row.get("stop_lon") or "0").strip() or 0),
                            )
                            for row in reader
                            if (row.get("stop_id") or "").strip()
                        ],
                    )

                c.execute("DROP TABLE IF EXISTS routes")
                c.execute(
                    """CREATE TABLE routes (
                    route_id TEXT PRIMARY KEY,
                    route_short_name TEXT
                )"""
                )
                with self._iter_gtfs_csv(zf, "routes.txt") as reader:
                    c.executemany(
                        "INSERT OR IGNORE INTO routes VALUES (?,?)",
                        [
                            (
                                (row.get("route_id") or "").strip(),
                                (row.get("route_short_name") or "").strip(),
                            )
                            for row in reader
                            if (row.get("route_id") or "").strip()
                        ],
                    )

                c.execute("DROP TABLE IF EXISTS trips")
                c.execute(
                    """CREATE TABLE trips (
                    trip_id TEXT PRIMARY KEY,
                    route_id TEXT,
                    service_id TEXT,
                    trip_headsign TEXT
                )"""
                )
                with self._iter_gtfs_csv(zf, "trips.txt") as reader:
                    c.executemany(
                        "INSERT OR IGNORE INTO trips VALUES (?,?,?,?)",
                        [
                            (
                                (row.get("trip_id") or "").strip(),
                                (row.get("route_id") or "").strip(),
                                (row.get("service_id") or "").strip(),
                                (row.get("trip_headsign") or "").strip(),
                            )
                            for row in reader
                            if (row.get("trip_id") or "").strip()
                        ],
                    )

                c.execute("DROP TABLE IF EXISTS stop_times")
                c.execute(
                    """CREATE TABLE stop_times (
                    trip_id TEXT,
                    departure_time TEXT,
                    stop_id TEXT,
                    stop_sequence INTEGER,
                    arrival_time TEXT,
                    pickup_type INTEGER,
                    drop_off_type INTEGER
                )"""
                )
                with self._iter_gtfs_csv(zf, "stop_times.txt") as reader:
                    _LOGGER.debug("stop_times.txt fields: %s", reader.fieldnames)
                    batch: list[tuple[str, str, str, int, str, int, int]] = []
                    for row in reader:
                        trip_id = (row.get("trip_id") or "").strip()
                        stop_id_val = (row.get("stop_id") or "").strip()
                        if not trip_id or not stop_id_val:
                            continue
                        dep = (row.get("departure_time") or row.get("arrival_time") or "").strip()
                        seq_raw = (row.get("stop_sequence") or row.get("stop_seq") or "").strip()
                        if not seq_raw.isascii() or not seq_raw.isdigit():
                            continue
                        batch.append(
                            (
                                trip_id,
                                dep,
                                stop_id_val,
                                int(seq_raw),
                                (row.get("arrival_time") or dep).strip(),
                                int(row.get("pickup_type") or 0),
                                int(row.get("drop_off_type") or 0),
                            )
                        )
                        if len(batch) >= GTFS_BATCH_SIZE:
                            c.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?,?,?)", batch)
                            batch.clear()
                    if batch:
                        c.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?,?,?)", batch)
                c.execute("CREATE INDEX IF NOT EXISTS idx_st_stop ON stop_times(stop_id)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_st_trip ON stop_times(trip_id)")
                c.execute("CREATE INDEX IF NOT EXISTS idx_st_trip_stop_seq ON stop_times(trip_id, stop_id, stop_sequence)")

                c.execute("DROP TABLE IF EXISTS calendar")
                c.execute(
                    """CREATE TABLE calendar (
                    service_id TEXT PRIMARY KEY,
                    monday INT,
                    tuesday INT,
                    wednesday INT,
                    thursday INT,
                    friday INT,
                    saturday INT,
                    sunday INT,
                    start_date TEXT,
                    end_date TEXT
                )"""
                )
                if "calendar.txt" in names:
                    with self._iter_gtfs_csv(zf, "calendar.txt") as reader:
                        c.executemany(
                            "INSERT OR IGNORE INTO calendar VALUES (?,?,?,?,?,?,?,?,?,?)",
                            [
                                (
                                    (row.get("service_id") or "").strip(),
                                    int((row.get("monday") or "0").strip() or 0),
                                    int((row.get("tuesday") or "0").strip() or 0),
                                    int((row.get("wednesday") or "0").strip() or 0),
                                    int((row.get("thursday") or "0").strip() or 0),
                                    int((row.get("friday") or "0").strip() or 0),
                                    int((row.get("saturday") or "0").strip() or 0),
                                    int((row.get("sunday") or "0").strip() or 0),
                                    (row.get("start_date") or "").strip(),
                                    (row.get("end_date") or "").strip(),
                                )
                                for row in reader
                                if (row.get("service_id") or "").strip()
                            ],
                        )

                c.execute("DROP TABLE IF EXISTS calendar_dates")
                c.execute(
                    """CREATE TABLE calendar_dates (
                    service_id TEXT,
                    date TEXT,
                    exception_type INT
                )"""
                )
                if "calendar_dates.txt" in names:
                    with self._iter_gtfs_csv(zf, "calendar_dates.txt") as reader:
                        c.executemany(
                            "INSERT INTO calendar_dates VALUES (?,?,?)",
                            [
                                (
                                    (row.get("service_id") or "").strip(),
                                    (row.get("date") or "").strip(),
                                    int((row.get("exception_type") or "0").strip() or 0),
                                )
                                for row in reader
                                if (row.get("service_id") or "").strip()
                            ],
                        )
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cd ON calendar_dates(service_id,date)"
                )

            if not self._validate_catalog(conn):
                raise ValueError("GTFS does not contain a usable timetable")
            conn.commit()
            conn.close()
            os.replace(tmp_path, self._db_path)
        finally:
            conn.close()
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    async def search_stops(self, query: str, limit: int | None = 60) -> list[dict[str, Any]]:
        """Busca paradas por nombre parcial o devuelve catalogo completo."""
        await self.ensure_gtfs()
        return await self.hass.async_add_executor_job(self._search_stops_sync, query, limit)

    def _search_stops_sync(self, query: str, limit: int | None = 60) -> list[dict[str, Any]]:
        all_rows = []
        if os.path.exists(self._db_path):
            try:
                conn = sqlite3.connect(self._db_path)
                c = conn.cursor()
                c.execute(
                    "SELECT stop_id, stop_name, stop_lat, stop_lon "
                    "FROM stops",
                )
                all_rows = c.fetchall()
                conn.close()
            except Exception as err:
                _LOGGER.warning("Error leyendo stops de SQLite: %s", err)

        if not all_rows:
            # Fallback a estaciones populares de Madrid si la BD aun no esta disponible
            query_raw = (query or "").strip().lower()
            if not query_raw:
                return list(MADRID_POPULAR_STATIONS)
            return [
                s for s in MADRID_POPULAR_STATIONS
                if query_raw in s["name"].lower() or query_raw in s["stop_id"].lower()
            ]

        query_raw = (query or "").strip()
        query_norm = _normalize_text(query_raw)
        query_raw_lower = query_raw.lower()

        if not query_raw:
            all_rows.sort(key=lambda row: ((row[1] or ""), (row[0] or "")))
            selected_rows = all_rows if limit is None else all_rows[:limit]
            return [
                {
                    "stop_id": row[0],
                    "name": row[1],
                    "lat": row[2],
                    "lon": row[3],
                }
                for row in selected_rows
            ]

        def rank(row: tuple[str, str, float, float]) -> int:
            stop_id = (row[0] or "")
            stop_name = (row[1] or "")
            stop_id_lower = stop_id.lower()
            stop_name_norm = _normalize_text(stop_name)
            if stop_id_lower == query_raw_lower:
                return 0
            if stop_name_norm == query_norm:
                return 1
            if stop_id_lower.startswith(query_raw_lower):
                return 2
            if stop_name_norm.startswith(query_norm):
                return 3
            return 4

        filtered = [
            row
            for row in all_rows
            if query_raw_lower in (row[0] or "").lower()
            or query_norm in _normalize_text(row[1] or "")
        ]
        filtered.sort(key=lambda row: (rank(row), (row[1] or ""), (row[0] or "")))

        selected_rows = filtered if limit is None else filtered[:limit]

        return [
            {
                "stop_id": row[0],
                "name": row[1],
                "lat": row[2],
                "lon": row[3],
            }
            for row in selected_rows
        ]

    def _get_stop_by_id_sync(self, stop_id: str) -> dict[str, Any] | None:
        """Busca una parada exacta por stop_id en GTFS."""
        try:
            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            c.execute(
                "SELECT stop_id, stop_name, stop_lat, stop_lon FROM stops WHERE stop_id = ?",
                (stop_id,),
            )
            row = c.fetchone()
            conn.close()
            if row:
                return {
                    "stop_id": row[0],
                    "name": row[1],
                    "lat": row[2],
                    "lon": row[3],
                }
        except Exception:
            pass
        return None

    def get_destinations_for_stop(self, stop_id: str) -> list[dict[str, str]]:
        """Obtiene paradas por las que pasan trenes desde una estación.
        
        Retorna lista de paradas (posibles destinos) incluyendo intermedias.
        IMPORTANTE: Estos pueden ser destinos finales O estaciones intermedias.
        El usuario elige a dónde quiere ir, no solo a dónde termina el tren.
        """
        if not os.path.exists(self._db_path):
            return []
        
        try:
            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            # Obtiene todas las paradas (excepto el origen) por las que pasan trenes desde stop_id
            c.execute(
                """
                SELECT DISTINCT s.stop_id, s.stop_name
                FROM stop_times st
                JOIN stop_times st2 ON st.trip_id = st2.trip_id
                JOIN stops s ON st2.stop_id = s.stop_id
                WHERE st.stop_id = ?
                  AND st2.stop_id != st.stop_id
                  AND (
                    st2.stop_sequence > st.stop_sequence
                  )
                ORDER BY s.stop_name
                """,
                (stop_id,),
            )
            rows = c.fetchall()
            conn.close()
            # Retorna lista de dicts con stop_id y nombre
            return [{"stop_id": row[0], "name": row[1]} for row in rows if row[0]]
        except Exception:
            _LOGGER.exception("Error obteniendo paradas destino para %s", stop_id)
            return []

    def get_stop_nuclei(self, stop_id: str) -> list[str]:
        """Detecta los prefijos de nucleo GTFS (ej. '10' Madrid, '51' Rodalies) de una parada."""
        if not stop_id or not os.path.exists(self._db_path):
            return [DEFAULT_NUCLEUS]

        try:
            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            c.execute(
                """
                SELECT DISTINCT substr(r.route_id, 1, 2) AS prefix
                FROM stop_times st
                JOIN trips t ON st.trip_id = t.trip_id
                JOIN routes r ON t.route_id = r.route_id
                WHERE st.stop_id = ?
                ORDER BY prefix
                """,
                (stop_id,),
            )
            nuclei = [row[0] for row in c.fetchall() if row and row[0]]
            conn.close()
            return nuclei or [DEFAULT_NUCLEUS]
        except Exception:
            _LOGGER.debug("No se pudo detectar nucleo para %s", stop_id, exc_info=True)
            return [DEFAULT_NUCLEUS]

    def get_lines_for_stop(self, stop_id: str) -> list[str]:
        """Devuelve las lineas disponibles para una parada (Madrid mantiene MADRID_LINES)."""
        if not stop_id or not os.path.exists(self._db_path):
            return list(MADRID_LINES)

        nuclei = self.get_stop_nuclei(stop_id)
        if nuclei == [DEFAULT_NUCLEUS]:
            return list(MADRID_LINES)

        try:
            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            c.execute(
                """
                SELECT DISTINCT r.route_short_name
                FROM stop_times st
                JOIN trips t ON st.trip_id = t.trip_id
                JOIN routes r ON t.route_id = r.route_id
                WHERE st.stop_id = ? AND r.route_short_name IS NOT NULL AND r.route_short_name != ''
                """,
                (stop_id,),
            )
            lines = [row[0].strip() for row in c.fetchall() if row and row[0].strip()]
            if not lines:
                placeholders = ",".join("?" for _ in nuclei)
                c.execute(
                    f"""
                    SELECT DISTINCT route_short_name
                    FROM routes
                    WHERE substr(route_id, 1, 2) IN ({placeholders})
                      AND route_short_name IS NOT NULL AND route_short_name != ''
                    """,
                    nuclei,
                )
                lines = [row[0].strip() for row in c.fetchall() if row and row[0].strip()]
            conn.close()
            if not lines:
                return list(MADRID_LINES)

            def _line_sort_key(name: str) -> tuple[str, int, str]:
                m = re.match(r"^([A-Za-z]+)(\d+)(.*)$", name)
                if m:
                    return (m.group(1).upper(), int(m.group(2)), m.group(3).upper())
                return (name.upper(), 9999, "")

            return sorted(set(lines), key=_line_sort_key)
        except Exception:
            _LOGGER.debug("Error obteniendo lineas para %s", stop_id, exc_info=True)
            return list(MADRID_LINES)

    async def get_next_trains(
        self,
        stop_id: str,
        line: str | None,
        n: int,
        trip_updates: dict[str, list[TripUpdate]],
        destination_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Calcula proximas salidas aplicando retrasos RT.
        
        Si destination_id se proporciona, filtra solo trenes que pasan por esa parada
        (puede ser intermedia o final).
        """
        await self.ensure_gtfs()
        return await self.hass.async_add_executor_job(
            self._get_next_trains_sync,
            stop_id,
            line,
            n,
            trip_updates,
            destination_id,
        )

    def _get_next_trains_sync(
        self,
        stop_id: str,
        line: str | None,
        n: int,
        trip_updates: dict[str, list[TripUpdate]],
        destination_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Obtiene proximos trenes con filtro opcional de parada destino.
        
        El destino puede ser una parada intermedia o final del trayecto.
        """
        tz = _TZ_MADRID
        now_mad = datetime.now(tz)
        today = now_mad.date()
        now_epoch = now_mad.timestamp()
        conn = sqlite3.connect(self._db_path)
        try:
            @lru_cache(maxsize=32)
            def active(day):
                return self._active_services(conn, day)

            @lru_cache(maxsize=32)
            def start_epoch(day):
                # GTFS schedule time is measured from local noon minus 12
                # elapsed hours. This is not wall-clock midnight on DST days.
                noon = datetime(day.year, day.month, day.day, 12, tzinfo=tz)
                return noon.timestamp() - 43200
            c = conn.cursor()

            clean_line = (line or "").strip().upper()
            line_filter = (
                "AND (UPPER(r.route_short_name) = ? OR UPPER(r.route_short_name) GLOB ?)"
                if clean_line
                else ""
            )

            columns = {row[1] for row in conn.execute("PRAGMA table_info(stop_times)")}
            boarding_filter = "AND COALESCE(st.pickup_type,0) != 1" if "pickup_type" in columns else ""
            dropoff_filter = "AND COALESCE(dest.drop_off_type,0) != 1" if "drop_off_type" in columns else ""
            # EXISTS avoids duplicating the boarding event when a circular
            # trip visits the destination more than once. Sequence is numeric.
            destination_filter = f"""
                AND EXISTS (SELECT 1 FROM stop_times AS dest
                WHERE dest.trip_id = st.trip_id AND dest.stop_id = ?
                AND dest.stop_sequence > st.stop_sequence {dropoff_filter})
            """ if destination_id else ""
            sql = f"""
                SELECT st.trip_id, st.departure_time, r.route_short_name,
                       t.trip_headsign, t.service_id, st.stop_sequence
                FROM stop_times st
                JOIN trips t ON st.trip_id = t.trip_id
                JOIN routes r ON t.route_id = r.route_id
                WHERE st.stop_id = ? {line_filter} {boarding_filter} {destination_filter}
            """
            params: list[Any] = [stop_id]
            if clean_line:
                params.extend([clean_line, f"{clean_line}[A-Z]*"])
            if destination_id:
                params.append(destination_id)
            rows = conn.execute(sql, params).fetchall()

            has_arrival = "arrival_time" in columns
            arrival_column = "arrival_time" if has_arrival else "NULL"

            @lru_cache(maxsize=1024)
            def trip_rows(trip_id):
                result = []
                for seq, sid, dep, arr in conn.execute(
                    f"SELECT stop_sequence,stop_id,departure_time,{arrival_column} FROM stop_times WHERE trip_id=? ORDER BY stop_sequence", (trip_id,)):
                    try:
                        dep_secs = self._gtfs_time_to_secs(dep)
                        try:
                            arr_secs = self._gtfs_time_to_secs(arr)
                        except (TypeError, ValueError, AttributeError):
                            arr_secs = None
                        result.append((seq, sid, dep_secs, arr_secs))
                    except (ValueError, TypeError):
                        continue
                return result

            trains = []
            seen = set()
            for trip_id, dep_time, route, headsign, svc_id, sequence in rows:
                try:
                    sched_secs = self._gtfs_time_to_secs(dep_time)
                except (ValueError, TypeError):
                    continue
                # Each service date owns its trip instance, including >=24h.
                # Select the service date around this scheduled elapsed offset,
                # plus adjacent dates to cover next departures and delays.
                center = today - timedelta(days=sched_secs // 86400)
                service_days = {center + timedelta(days=i) for i in (-1, 0, 1)}
                records = trip_updates.get(trip_id, [])
                dated = {r.service_date: r for r in records if r.service_date}
                undated = next((r for r in records if not r.service_date), None)
                for key in dated:
                    try:
                        service_days.add(date(int(key[:4]), int(key[4:6]), int(key[6:8])))
                    except ValueError:
                        continue
                days = sorted(day for day in service_days if svc_id in active(day))
                # Unscoped updates must not spill onto another day's occurrence.
                # Absolute timestamps identify the closest scheduled instance;
                # otherwise use the nearest scheduled boarding time.
                stop_rows = trip_rows(trip_id) if records else []
                anchor_day = None
                if undated and days:
                    resolved = resolve_updates(undated, stop_rows)
                    anchors = [(item.departure_time, secs) for seq, _, secs, _ in stop_rows
                               if (item := resolved.get(seq)) and item.departure_time is not None]
                    def distance(day):
                        base = start_epoch(day)
                        return min((abs(ts - (base + secs)) for ts, secs in anchors), default=abs(now_epoch - (base + sched_secs)))
                    anchor_day = min(days, key=distance)
                for day in days:
                    update = dated.get(day.strftime("%Y%m%d"))
                    if update is None and day == anchor_day:
                        update = undated
                    if update and update.relationship in {"CANCELED", "CANCELLED", "DELETED"}:
                        continue
                    base = start_epoch(day)
                    delay_secs, has_rt, skipped = prediction(update, stop_rows, sequence, base)
                    if sequence in skipped:
                        continue
                    if destination_id and skipped:
                        destinations = conn.execute(f"SELECT dest.stop_sequence FROM stop_times dest WHERE dest.trip_id=? AND dest.stop_id=? AND dest.stop_sequence>? {dropoff_filter}", (trip_id,destination_id,sequence))
                        if not any(seq not in skipped for (seq,) in destinations):
                            continue
                    scheduled_epoch = base + sched_secs
                    actual_epoch = scheduled_epoch + delay_secs
                    diff = actual_epoch - now_epoch
                    if not -60 <= diff <= 10800:
                        continue
                    identity = (trip_id, day, sequence)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    planned = datetime.fromtimestamp(scheduled_epoch, tz)
                    actual = datetime.fromtimestamp(actual_epoch, tz)
                    trains.append({
                        "_diff": diff, "trip_id": trip_id, "service_date": day.isoformat(),
                        "line": route, "headsign": headsign or "", "scheduled": planned.strftime("%H:%M"),
                        "delay_min": round(delay_secs / 60, 1), "has_realtime": has_rt,
                        "minutes": max(0.0, round(diff / 60, 1)), "departure": actual.strftime("%H:%M"),
                        "departure_time": actual.isoformat(),
                    })
            trains.sort(key=lambda item: item["_diff"])
            trains = trains[:n]
            for item in trains:
                item.pop("_diff", None)

            missing_headsign_trips = [t["trip_id"] for t in trains if not t["headsign"]]
            if missing_headsign_trips:
                placeholders = ",".join("?" for _ in missing_headsign_trips)
                c.execute(
                    f"""
                    SELECT st.trip_id, st.stop_sequence, st.departure_time, s.stop_name
                    FROM stop_times st
                    JOIN stops s ON st.stop_id = s.stop_id
                    WHERE st.trip_id IN ({placeholders})
                    """,
                    missing_headsign_trips,
                )
                best_dest: dict[str, tuple[int, int, str]] = {}
                for tid, seq, dep, sname in c.fetchall():
                    try:
                        dep_secs = self._gtfs_time_to_secs(dep) if dep else 0
                    except ValueError:
                        dep_secs = 0
                    cand = (int(seq or 0), dep_secs, sname or "")
                    if tid not in best_dest or cand[:2] > best_dest[tid][:2]:
                        best_dest[tid] = cand
                for t in trains:
                    if not t["headsign"] and t["trip_id"] in best_dest:
                        t["headsign"] = best_dest[t["trip_id"]][2]
        finally:
            conn.close()

        return trains

    @staticmethod
    def _gtfs_time_to_secs(raw_time: str) -> int:
        """Convierte HH:MM:SS GTFS a segundos desde medianoche."""
        if not isinstance(raw_time, str):
            raise ValueError("Invalid GTFS time")
        h, m, s = map(int, raw_time.split(":"))
        # Bounded by Python date arithmetic and reasonable transit service duration.
        if not (0 <= h < 168 and 0 <= m < 60 and 0 <= s < 60):
            raise ValueError("Invalid GTFS time")
        return h * 3600 + m * 60 + s

    @staticmethod
    def _active_services(conn: sqlite3.Connection, today: date) -> set[str]:
        """Calcula service_ids activos aplicando calendar y excepciones."""
        day_col = [
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        ][today.weekday()]
        date_str = today.strftime("%Y%m%d")
        c = conn.cursor()

        c.execute(
            f"SELECT service_id FROM calendar "
            f"WHERE {day_col}=1 "
            f"AND (start_date IS NULL OR start_date='' OR start_date<=?) "
            f"AND (end_date IS NULL OR end_date='' OR end_date>=?)",
            (date_str, date_str),
        )
        services = {row[0] for row in c.fetchall()}

        c.execute(
            "SELECT service_id, exception_type FROM calendar_dates WHERE date=?",
            (date_str,),
        )
        for svc_id, exc_type in c.fetchall():
            if exc_type == 1:
                services.add(svc_id)
            elif exc_type == 2:
                services.discard(svc_id)

        return services


class RenfeRTCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinador RT compartido: trip updates + posiciones de trenes."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=None,  # Shared across config entries; shut down on last unload.
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECS),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        try:
            trip_raw, pos_raw = await asyncio.gather(
                self._fetch_json(session, RT_UPDATES_URL),
                self._fetch_json(session, RT_POSITIONS_URL),
            )
            return {
                "trip_updates": self._parse_trip_updates(trip_raw),
                "positions": self._parse_positions(pos_raw),
                "fetched_at": datetime.now(_TZ_MADRID),
            }
        except Exception as err:
            raise UpdateFailed(f"Error obteniendo RT Renfe: {err or type(err).__name__}") from err

    @staticmethod
    async def _fetch_json(session, url: str) -> dict[str, Any]:
        import aiohttp

        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            # Reject non-feed JSON and cap response size before decoding.
            chunks = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > 16 * 1024 * 1024:
                    raise ValueError("GTFS-RT exceeds response limit")
            import json
            data = json.loads(chunks)
            if not isinstance(data, dict) or not ("entity" in data or "header" in data) or ("entity" in data and not isinstance(data["entity"], list)):
                raise ValueError("Invalid GTFS-RT JSON envelope")
            return data

    _parse_trip_updates = staticmethod(parse_trip_updates)

    @staticmethod
    def _parse_positions(data: dict[str, Any]) -> list[dict[str, Any]]:
        vehicles: list[dict[str, Any]] = []
        for entity in items(mapping(data).get("entity")):
            if not isinstance(entity, dict) or field(entity, "isDeleted", "is_deleted") is True:
                continue

            vehicle_data = entity.get("vehicle") or {}
            if not isinstance(vehicle_data, dict):
                continue

            position = vehicle_data.get("position") or {}
            trip = vehicle_data.get("trip") or {}
            vehicle_meta = vehicle_data.get("vehicle") or {}

            if not isinstance(position, dict):
                position = {}
            if not isinstance(trip, dict):
                trip = {}
            if not isinstance(vehicle_meta, dict):
                vehicle_meta = {}

            lat = position.get("latitude")
            lon = position.get("longitude")
            try:
                lat, lon = float(lat), float(lon)
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            try:
                speed = float(position.get("speed") or 0)
                if not math.isfinite(speed) or speed < 0:
                    speed = 0
            except (TypeError, ValueError, OverflowError):
                speed = 0

            vehicles.append(
                {
                    "trip_id": str(field(trip, "tripId", "trip_id") or ""),
                    "route_id": str(field(trip, "routeId", "route_id") or ""),
                    "label": vehicle_meta.get("label", ""),
                    "lat": lat,
                    "lon": lon,
                    "speed_kmh": round(speed * 3.6, 1),
                    "status": field(vehicle_data, "currentStatus", "current_status") or "",
                    "stop_id": field(vehicle_data, "stopId", "stop_id") or "",
                }
            )

        return vehicles
