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
import unicodedata
import zipfile
from datetime import date, datetime, timedelta
from typing import Any

from zoneinfo import ZoneInfo
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .secure_download import download_gtfs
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
            conn = sqlite3.connect(self._db_path)
            c = conn.cursor()
            c.execute("SELECT COUNT(1) FROM stops")
            count = int(c.fetchone()[0])
            if count <= 0:
                conn.close()
                return False
            c.execute("SELECT 1 FROM stop_times WHERE stop_sequence > 0 LIMIT 1")
            has_seq = c.fetchone() is not None
            conn.close()
            return has_seq
        except Exception:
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

            status["usable"] = status["stops_count"] > 0
        except Exception:
            _LOGGER.exception("Error leyendo estado de cache GTFS")

        return status

    async def force_refresh(self) -> None:
        """Fuerza refresco del GTFS estatico, ignorando edad de cache."""
        async with self._lock:
            _LOGGER.info("Forzando refresco manual de GTFS estatico...")
            zip_bytes = await self.hass.async_add_executor_job(self._download_sync)
            await self.hass.async_add_executor_job(self._build_db_sync, zip_bytes)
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
                await self.hass.async_add_executor_job(self._build_db_sync, zip_bytes)
            except Exception:
                if usable:
                    _LOGGER.warning("No se pudo actualizar GTFS; se conserva el catálogo local existente")
                    return
                raise
            _LOGGER.info("GTFS cargado en SQLite: %s", self._db_path)

    def _download_sync(self) -> bytes:
        return download_gtfs(GTFS_STATIC_URL)

    def _build_db_sync(self, zip_bytes: bytes) -> None:
        """Construye la BD SQLite a partir del zip GTFS."""
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        tmp_path = self._db_path + ".tmp"
        # Eliminar tmp anterior si quedó bloqueado (Windows)
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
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
                    stop_sequence INTEGER
                )"""
                )
                with self._iter_gtfs_csv(zf, "stop_times.txt") as reader:
                    _LOGGER.debug("stop_times.txt fields: %s", reader.fieldnames)
                    batch: list[tuple[str, str, str, int]] = []
                    for row in reader:
                        trip_id = (row.get("trip_id") or "").strip()
                        stop_id_val = (row.get("stop_id") or "").strip()
                        if not trip_id or not stop_id_val:
                            continue
                        dep = (row.get("departure_time") or row.get("arrival_time") or "").strip()
                        seq_raw = (row.get("stop_sequence") or row.get("stop_seq") or "0").strip()
                        batch.append(
                            (
                                trip_id,
                                dep,
                                stop_id_val,
                                int(seq_raw) if seq_raw.isdigit() else 0,
                            )
                        )
                        if len(batch) >= GTFS_BATCH_SIZE:
                            c.executemany("INSERT INTO stop_times VALUES (?,?,?,?)", batch)
                            batch.clear()
                    if batch:
                        c.executemany("INSERT INTO stop_times VALUES (?,?,?,?)", batch)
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

            c.execute("SELECT 1 FROM stops LIMIT 1")
            if c.fetchone() is None:
                raise ValueError("GTFS does not contain stations")
            c.execute("SELECT 1 FROM stop_times WHERE stop_sequence > 0 LIMIT 1")
            if c.fetchone() is None:
                raise ValueError("GTFS does not contain valid stop times")
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_path, self._db_path)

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
                    OR (st2.stop_sequence = st.stop_sequence AND st2.departure_time > st.departure_time)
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
        trip_updates: dict[str, dict[str, int]],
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
        trip_updates: dict[str, dict[str, int]],
        destination_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Obtiene proximos trenes con filtro opcional de parada destino.
        
        El destino puede ser una parada intermedia o final del trayecto.
        """
        tz = _TZ_MADRID
        now_mad = datetime.now(tz)
        today = now_mad.date()
        now_secs = now_mad.hour * 3600 + now_mad.minute * 60 + now_mad.second

        conn = sqlite3.connect(self._db_path)
        try:
            today_services = self._active_services(conn, today)
            tomorrow = today + timedelta(days=1)
            tomorrow_services = self._active_services(conn, tomorrow) if now_mad.hour >= 21 else set()
            yesterday = today - timedelta(days=1)
            yesterday_services = self._active_services(conn, yesterday) if now_mad.hour < 4 else set()
            c = conn.cursor()

            clean_line = (line or "").strip().upper()
            line_filter = (
                "AND (UPPER(r.route_short_name) = ? OR UPPER(r.route_short_name) GLOB ?)"
                if clean_line
                else ""
            )

            # Optimización: Filtrar destino en la misma consulta SQL (JOIN) en vez de N+1 queries
            if destination_id:
                sql = f"""
                SELECT st.trip_id, st.departure_time,
                       r.route_short_name, t.trip_headsign, t.service_id
                FROM stop_times st
                JOIN trips t ON st.trip_id = t.trip_id
                JOIN routes r ON t.route_id = r.route_id
                JOIN stop_times st_dest ON st.trip_id = st_dest.trip_id
                     AND st_dest.stop_id = ?
                     AND (
                       st_dest.stop_sequence > st.stop_sequence
                       OR (st_dest.stop_sequence = st.stop_sequence AND st_dest.departure_time > st.departure_time)
                     )
                WHERE st.stop_id = ? {line_filter}
                ORDER BY st.departure_time
                """
                params: list[Any] = [destination_id, stop_id]
                if clean_line:
                    params.extend([clean_line, f"{clean_line}[A-Z]*"])
            else:
                sql = f"""
                SELECT st.trip_id, st.departure_time,
                       r.route_short_name, t.trip_headsign, t.service_id
                FROM stop_times st
                JOIN trips t ON st.trip_id = t.trip_id
                JOIN routes r ON t.route_id = r.route_id
                WHERE st.stop_id = ? {line_filter}
                ORDER BY st.departure_time
                """
                params = [stop_id]
                if clean_line:
                    params.extend([clean_line, f"{clean_line}[A-Z]*"])

            c.execute(sql, params)
            rows = c.fetchall()

            trains: list[dict[str, Any]] = []
            for trip_id, dep_time, route, headsign, svc_id in rows:
                if not dep_time:
                    continue

                sched_secs = self._gtfs_time_to_secs(dep_time)
                trip_delays = trip_updates.get(trip_id, {})
                delay_secs = trip_delays.get(stop_id, trip_delays.get("__trip_delay__", 0))
                real_secs = sched_secs + delay_secs
                # A daily service ID can be active on all three days. Consider
                # each applicable timetable date instead of short-circuiting on today.
                offsets = []
                if svc_id in today_services:
                    offsets.append(0)
                if now_mad.hour >= 21 and sched_secs < 14400 and svc_id in tomorrow_services:
                    offsets.append(86400)
                if now_mad.hour < 4 and sched_secs >= 86400 and svc_id in yesterday_services:
                    offsets.append(-86400)
                diffs = [real_secs - now_secs + offset for offset in offsets]
                valid = [diff for diff in diffs if -60 <= diff <= 10800]
                if not valid:
                    continue
                diff = min(valid)

                trains.append(
                    {
                        "_diff": diff,
                        "trip_id": trip_id,
                        "line": route,
                        "headsign": headsign or "",
                        "scheduled": dep_time[:5],
                        "delay_min": round(delay_secs / 60, 1),
                        "minutes": max(0.0, round(diff / 60, 1)),
                        "departure": (
                            now_mad + timedelta(seconds=max(0, diff))
                        ).strftime("%H:%M"),
                    }
                )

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
        h, m, s = raw_time.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)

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
            return await resp.json(content_type=None)

    @staticmethod
    def _parse_trip_updates(data: dict[str, Any]) -> dict[str, dict[str, int]]:
        delays: dict[str, dict[str, int]] = {}
        for entity in data.get("entity") or []:
            if not isinstance(entity, dict):
                continue

            trip_update = entity.get("tripUpdate") or entity.get("trip_update") or {}
            if not isinstance(trip_update, dict):
                continue

            trip = trip_update.get("trip") or {}
            if not isinstance(trip, dict):
                continue

            trip_id = str(trip.get("tripId") or trip.get("trip_id") or "").strip()
            if not trip_id:
                continue

            stop_delays: dict[str, int] = {}
            trip_level_delay = trip_update.get("delay")
            if isinstance(trip_level_delay, (int, float)):
                stop_delays["__trip_delay__"] = int(trip_level_delay)

            for stop_update in trip_update.get("stopTimeUpdate") or trip_update.get("stop_time_update") or []:
                if not isinstance(stop_update, dict):
                    continue

                stop_id = str(stop_update.get("stopId") or stop_update.get("stop_id") or "").strip()
                dep_or_arr = stop_update.get("departure") or stop_update.get("arrival") or {}
                if not isinstance(dep_or_arr, dict):
                    dep_or_arr = {}
                if stop_id:
                    delay_val = dep_or_arr.get("delay")
                    if isinstance(delay_val, (int, float)):
                        stop_delays[stop_id] = int(delay_val)
                    elif "__trip_delay__" in stop_delays:
                        stop_delays[stop_id] = stop_delays["__trip_delay__"]

            if stop_delays:
                delays[trip_id] = stop_delays

        return delays

    @staticmethod
    def _parse_positions(data: dict[str, Any]) -> list[dict[str, Any]]:
        vehicles: list[dict[str, Any]] = []
        for entity in data.get("entity") or []:
            if not isinstance(entity, dict):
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
            if lat is None or lon is None:
                continue

            vehicles.append(
                {
                    "trip_id": trip.get("tripId", ""),
                    "route_id": trip.get("routeId", ""),
                    "label": vehicle_meta.get("label", ""),
                    "lat": lat,
                    "lon": lon,
                    "speed_kmh": round((position.get("speed") or 0) * 3.6, 1),
                    "status": vehicle_data.get("currentStatus", ""),
                    "stop_id": vehicle_data.get("stopId", ""),
                }
            )

        return vehicles
