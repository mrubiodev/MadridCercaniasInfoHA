"""Normalize GTFS Realtime JSON without conflating service-date instances."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


def integer(value: Any) -> int | None:
    """Protobuf JSON encodes int64 fields as strings; reject booleans/NaN."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().lstrip('-').isdigit():
        try:
            number = int(value)
        except ValueError:
            return None
    else:
        return None
    return number if -(2**63) <= number < 2**63 else None


def mapping(value):
    return value if isinstance(value, dict) else {}


def items(value):
    return value if isinstance(value, list) else []


def field(obj, camel, snake):
    return obj.get(camel, obj.get(snake))


def relationship(value, names):
    if isinstance(value, str) and not value.isdigit():
        return value.upper()
    return names.get(integer(value), "SCHEDULED")


@dataclass(frozen=True)
class StopUpdate:
    stop_id: str
    sequence: int | None
    relationship: str
    departure_time: int | None
    departure_delay: int | None
    arrival_time: int | None
    arrival_delay: int | None


@dataclass(frozen=True)
class TripUpdate:
    service_date: str | None
    relationship: str
    delay: int | None
    stops: tuple[StopUpdate, ...]


def parse_trip_updates(data: dict[str, Any]) -> dict[str, list[TripUpdate]]:
    result: dict[str, list[TripUpdate]] = {}
    for raw_entity in items(mapping(data).get("entity")):
        entity = mapping(raw_entity)
        if field(entity, "isDeleted", "is_deleted") is True:
            continue
        update = mapping(field(entity, "tripUpdate", "trip_update"))
        trip = mapping(update.get("trip"))
        trip_id = str(field(trip, "tripId", "trip_id") or "").strip()
        if not trip_id:
            continue
        date = field(trip, "startDate", "start_date")
        if date is not None and (not isinstance(date, str) or len(date) != 8 or not date.isdigit()):
            continue
        rel = relationship(field(trip, "scheduleRelationship", "schedule_relationship"), {0:"SCHEDULED",1:"ADDED",2:"UNSCHEDULED",3:"CANCELED",5:"REPLACEMENT",6:"DUPLICATED",7:"DELETED",8:"NEW"})
        if rel not in {"SCHEDULED", "CANCELED", "CANCELLED", "DELETED"}:
            # No static stop rows for new/frequency-based trip instances.
            continue
        stops = []
        for raw_stop in items(field(update, "stopTimeUpdate", "stop_time_update")):
            stop = mapping(raw_stop)
            sid = str(field(stop, "stopId", "stop_id") or "").strip()
            seq = integer(field(stop, "stopSequence", "stop_sequence"))
            if not sid and seq is None:
                continue
            dep = mapping(stop.get("departure")); arr = mapping(stop.get("arrival"))
            stops.append(StopUpdate(sid, seq, relationship(field(stop,"scheduleRelationship","schedule_relationship"), {0:"SCHEDULED",1:"SKIPPED",2:"NO_DATA",3:"UNSCHEDULED"}), integer(dep.get("time")), integer(dep.get("delay")), integer(arr.get("time")), integer(arr.get("delay"))))
        result.setdefault(trip_id, []).append(TripUpdate(date, rel, integer(update.get("delay")), tuple(stops)))
    return result


def resolve_updates(update: TripUpdate, rows: list[tuple[int, str, int, int | None]]) -> dict[int, StopUpdate]:
    """Match sequence first; never guess a repeated stop_id without sequence."""
    result = {}
    for item in update.stops:
        matches = [seq for seq,sid,_,_ in rows if (seq == item.sequence if item.sequence is not None else sid == item.stop_id)]
        if len(matches) == 1:
            result[matches[0]] = item
    return result


def prediction(update: TripUpdate | None, rows: list[tuple[int, str, int, int | None]], sequence: int, base: float) -> tuple[int, bool, set[int]]:
    """Return delay seconds, known RT flag, skipped stop sequences."""
    if update is None:
        return 0, False, set()
    resolved = resolve_updates(update, rows)
    skipped = {seq for seq,item in resolved.items() if item.relationship == "SKIPPED"}
    delay = update.delay
    for seq, _, sched, arrival in rows:
        if seq > sequence:
            break
        item = resolved.get(seq)
        if item is None or item.relationship == "SKIPPED":
            continue
        if item.relationship == "NO_DATA":
            delay = None
            continue
        if item.departure_time is not None:
            delay = round(item.departure_time - (base + sched))
        elif item.departure_delay is not None:
            delay = item.departure_delay
        elif item.arrival_time is not None and arrival is not None:
            delay = round(item.arrival_time - (base + arrival))
        elif item.arrival_delay is not None:
            delay = item.arrival_delay
        else:
            delay = None
    return delay or 0, delay is not None, skipped
