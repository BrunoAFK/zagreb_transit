"""Realtime GTFS-RT handling for Zagreb Transit."""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from aiohttp import ClientSession

from .const import REALTIME_DELAY_MAX_STALE_SECONDS, REALTIME_GTFS_URL

_LOGGER = logging.getLogger(__name__)

try:
    from google.transit import gtfs_realtime_pb2  # type: ignore
except Exception:  # noqa: BLE001
    gtfs_realtime_pb2 = None


class RealtimeClient:
    """Fetch and parse GTFS-RT trip updates and vehicle positions."""

    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self._last_success_utc: datetime | None = None
        self.last_result: dict = {
            "status": "stale",
            "last_timestamp": None,
            "trip_delays": {},
            "error": None,
        }
        # Vehicle positions from the last good feed: [{id, trip_id, route_id, lat, lon, bearing, ts}]
        self.vehicles: list[dict] = []
        self.vehicles_timestamp: str | None = None
        # trip_id -> (next stop_id, arrival unix time): ZET sends one stop_time_update per trip, the next stop
        self.trip_next: dict[str, tuple[str, int | None]] = {}
        # Set by the coordinator: maps a live trip_id onto the static feed in use (identity if None)
        self.resolve_trip = None

    async def refresh(self) -> dict:
        """Refresh realtime data and return normalized structure."""
        if gtfs_realtime_pb2 is None:
            self.last_result = {
                "status": "error",
                "last_timestamp": None,
                "trip_delays": {},
                "error": "gtfs_realtime_pb2_unavailable",
            }
            return self.last_result

        try:
            async with self.session.get(REALTIME_GTFS_URL, timeout=30) as response:
                response.raise_for_status()
                payload = await response.read()

            message = gtfs_realtime_pb2.FeedMessage()
            message.ParseFromString(payload)

            trip_delays: dict[str, int] = {}
            last_ts = None
            route_of: dict[str, str] = {}

            vehicles: list[dict] = []
            trip_next: dict[str, tuple[str, int | None]] = {}
            for entity in message.entity:
                if entity.HasField("vehicle"):
                    vehicle = _parse_vehicle(entity.vehicle)
                    if vehicle:
                        vehicles.append(vehicle)
                if not entity.HasField("trip_update"):
                    continue
                trip = entity.trip_update.trip
                trip_id = trip.trip_id
                if not trip_id:
                    continue
                if trip.route_id:
                    route_of[trip_id] = trip.route_id

                delay = 0
                updates = entity.trip_update.stop_time_update
                for update in updates:
                    if update.stop_id:
                        when = None
                        if update.HasField("arrival") and update.arrival.HasField("time"):
                            when = int(update.arrival.time)
                        elif update.HasField("departure") and update.departure.HasField("time"):
                            when = int(update.departure.time)
                        trip_next[trip_id] = (update.stop_id, when)
                        break
                for update in updates:
                    if update.HasField("departure") and update.departure.HasField("delay"):
                        delay = int(update.departure.delay)
                        break
                    if update.HasField("arrival") and update.arrival.HasField("delay"):
                        delay = int(update.arrival.delay)
                        break

                if entity.trip_update.HasField("timestamp"):
                    ts = int(entity.trip_update.timestamp)
                    last_ts = max(last_ts or ts, ts)

                trip_delays[trip_id] = delay

            if self.resolve_trip:
                # map live trip_ids onto the static feed in use (identity when they match)
                for vehicle in vehicles:
                    if vehicle["trip_id"] and vehicle["route_id"]:
                        route_of.setdefault(vehicle["trip_id"], vehicle["route_id"])
                live_ids = set(trip_delays) | set(trip_next) | {v["trip_id"] for v in vehicles if v["trip_id"]}
                mapping = {}
                for live in live_ids:
                    nxt = trip_next.get(live) or (None, None)
                    mapping[live] = self.resolve_trip(live, route_of.get(live, ""), nxt[0], nxt[1])
                trip_delays = {mapping[k]: v for k, v in trip_delays.items()}
                trip_next = {mapping[k]: v for k, v in trip_next.items()}
                for vehicle in vehicles:
                    if vehicle["trip_id"]:
                        vehicle["trip_id"] = mapping[vehicle["trip_id"]]

            last_iso = (
                datetime.fromtimestamp(last_ts, tz=timezone.utc).isoformat()
                if last_ts
                else None
            )
            self.last_result = {
                "status": "ok",
                "last_timestamp": last_iso,
                "trip_delays": trip_delays,
                "error": None,
            }
            self._last_success_utc = datetime.now(timezone.utc)
            self.vehicles = vehicles
            self.trip_next = trip_next
            header_ts = int(message.header.timestamp) if message.header.HasField("timestamp") else None
            self.vehicles_timestamp = (
                datetime.fromtimestamp(header_ts, tz=timezone.utc).isoformat() if header_ts else last_iso
            )
            return self.last_result

        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Realtime refresh failed: %s", err)
            keep_trip_delays = self.last_result.get("trip_delays", {})
            if self._last_success_utc is None:
                keep_trip_delays = {}
            else:
                stale_for = (datetime.now(timezone.utc) - self._last_success_utc).total_seconds()
                if stale_for > REALTIME_DELAY_MAX_STALE_SECONDS:
                    keep_trip_delays = {}
            self.last_result = {
                "status": "error",
                "last_timestamp": self.last_result.get("last_timestamp"),
                "trip_delays": keep_trip_delays,
                "error": str(err),
            }
            return self.last_result


def _parse_vehicle(vp) -> dict | None:
    """Normalize one GTFS-RT VehiclePosition; None when it has no usable position."""
    if not vp.HasField("position"):
        return None
    lat = float(vp.position.latitude)
    lon = float(vp.position.longitude)
    if not lat or not lon:
        return None
    vehicle_id = vp.vehicle.id if vp.HasField("vehicle") else ""
    trip_id = vp.trip.trip_id if vp.HasField("trip") else ""
    if not vehicle_id and not trip_id:
        return None
    return {
        "id": vehicle_id or trip_id,
        "trip_id": trip_id,
        "route_id": vp.trip.route_id if vp.HasField("trip") else "",
        "lat": lat,
        "lon": lon,
        "bearing": float(vp.position.bearing) if vp.position.HasField("bearing") else None,
        "ts": int(vp.timestamp) if vp.HasField("timestamp") else None,
    }
