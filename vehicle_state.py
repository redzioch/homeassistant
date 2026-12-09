"""Vehicle state detection for the Tronity integration.

Pure Python on purpose: no Home Assistant imports, so it can be unit tested
on its own.

What the TRONITY ``last_record`` endpoint really delivers (checked for a VW
ID.4 in December 2026): odometer, range, level, charging, plugged,
chargerPower, chargeRemainingTime, latitude, longitude, status (always null so
far), timestamp and lastUpdate. There is no speed, driving, power, ignition,
ready or gear field, and a new record appears roughly every 180 seconds,
while parked and while driving.

So the state machine works on what changes between two consecutive records:
the odometer (whole kilometres) and the GPS position. It can tell a moving car
from a standing one at the resolution of one record interval, but it cannot see
a short stop at a red light.

VW reports only the parking position: while the car is switched on (and while
driving) latitude and longitude are null, and they come back when the car is
parked and switched off. Once the tracker has seen this pattern (position
present at some time, and missing in a record that shows driving), it uses the
presence of the position as an on/off signal: position back means parked,
position missing without movement means the car is on (``ready``, or
``temporary_stop`` during a trip).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
from statistics import median
from typing import Any

STATE_PARKED = "parked"
STATE_READY = "ready"
STATE_MOVING = "moving"
STATE_TEMPORARY_STOP = "temporary_stop"
STATE_STATIONARY = "stationary"
# Not "unknown": that is Home Assistant's own state for a missing value, and an
# automation could not tell "no data" from "data, but the state cannot be told".
STATE_UNDETERMINED = "undetermined"
STATE_STALE = "stale"

VEHICLE_STATES = [
    STATE_PARKED,
    STATE_READY,
    STATE_MOVING,
    STATE_TEMPORARY_STOP,
    STATE_STATIONARY,
    STATE_UNDETERMINED,
    STATE_STALE,
]

DEFAULT_MOVE_THRESHOLD_M = 150
DEFAULT_TRIP_END_TIMEOUT = 600
DEFAULT_STALE_AFTER = 900

# Bounds for the observed TRONITY record cadence (seconds).
MIN_CADENCE = 30
MAX_CADENCE = 1800
CADENCE_SAMPLES = 12
# Seconds between a record's timestamp and its appearance in the API.
DEFAULT_PUBLISH_LAG = 10
MAX_PUBLISH_LAG = 300
# Faster odometer changes between two records are bad readings, not driving.
MAX_PLAUSIBLE_SPEED_KMH = 250
# Fields of a trip summary (sensor attributes and event data).
TRIP_KEYS = (
    "start",
    "end",
    "distance_km",
    "duration_minutes",
    "driving_minutes",
    "stops",
    "average_speed_kmh",
    "start_odometer_km",
    "end_odometer_km",
    "start_level_percent",
    "end_level_percent",
    "level_used_percent",
    "level_per_100km_percent",
    "range_used_km",
)
# A car "on" without moving this long falls back to the plain movement logic
# (guards against a position that stays missing for another reason).
MAX_ON_WITHOUT_MOVEMENT = 7200


def parse_time(value: Any) -> datetime | None:
    """Parse an API time value (epoch ms, epoch s or ISO 8601) to aware UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            pass
        else:
            return parse_time(number)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def to_float(value: Any) -> float | None:
    """Return a finite float, or None for missing, null, bool or junk values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def to_bool(value: Any) -> bool | None:
    """Normalise API booleans; None when the value is missing or unclear."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    return None


def _odometer_plausible(delta_km: float, seconds: float) -> bool:
    """False for an odometer change no car can make between two records."""
    if delta_km < 0:
        return False
    hours = max(seconds, 1) / 3600
    return delta_km / hours <= MAX_PLAUSIBLE_SPEED_KMH


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


@dataclass
class TrackerConfig:
    """Thresholds for the state machine."""

    move_threshold_m: float = DEFAULT_MOVE_THRESHOLD_M
    trip_end_timeout: float = DEFAULT_TRIP_END_TIMEOUT
    stale_after: float = DEFAULT_STALE_AFTER


@dataclass
class Snapshot:
    """The fields of one record that the state machine uses."""

    record_time: datetime | None
    odometer: float | None
    latitude: float | None
    longitude: float | None
    plugged: bool | None
    level: float | None = None
    range_km: float | None = None

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> "Snapshot":
        record_time = None
        for key in ("timestamp", "time", "lastUpdate", "createdAt", "updatedAt"):
            record_time = parse_time(data.get(key))
            if record_time is not None:
                break
        latitude = to_float(data.get("latitude"))
        longitude = to_float(data.get("longitude"))
        if latitude is None or longitude is None:
            latitude = longitude = None
        elif not (-90 <= latitude <= 90 and -180 <= longitude <= 180) or (
            latitude == 0 and longitude == 0
        ):
            latitude = longitude = None
        odometer = to_float(data.get("odometer"))
        if odometer is not None and odometer <= 0:
            # A zero or negative odometer is a missing reading, not a position.
            odometer = None
        return cls(
            record_time=record_time,
            odometer=odometer,
            latitude=latitude,
            longitude=longitude,
            plugged=to_bool(data.get("plugged")),
            level=to_float(data.get("level")),
            range_km=to_float(data.get("range")),
        )

    @property
    def has_position(self) -> bool:
        return self.latitude is not None and self.longitude is not None


@dataclass
class Interval:
    """Movement between two consecutive records."""

    seconds: float
    odometer_delta_km: float | None
    distance_m: float | None
    moved: bool | None
    average_speed_kmh: float | None


@dataclass
class VehicleStateTracker:
    """Derive a vehicle state from consecutive TRONITY records."""

    config: TrackerConfig = field(default_factory=TrackerConfig)

    snapshot: Snapshot | None = None
    last_api_update: datetime | None = None
    last_record_time: datetime | None = None
    last_interval: Interval | None = None
    moving: bool | None = None
    last_movement_time: datetime | None = None
    still_since: datetime | None = None
    trip_start_time: datetime | None = None
    trip_start_odometer: float | None = None
    trip_start_level: float | None = None
    trip_start_range: float | None = None
    # Seconds of the record intervals in which the car moved, and the number of
    # times the trip went on after at least one interval standing still.
    trip_driving_seconds: float = 0.0
    trip_stops: int = 0
    # Summary of the last finished trip, and how many trips ended in this run
    # (the integration fires an event when the count goes up).
    last_trip: dict[str, Any] | None = None
    trips_ended: int = 0
    _trip_paused: bool = False
    # None until the first usable record: Home Assistant shows it as unknown.
    state: str | None = None
    data_age: float | None = None
    vehicle_time: datetime | None = None
    vehicle_data_age: float | None = None
    new_record: bool = False
    record_keys: list[str] = field(default_factory=list)
    # Learned: this vehicle hides its position while switched on (VW does).
    position_hides_when_on: bool = False
    position_missing_since: datetime | None = None
    _seen_position: bool = False
    _cadence_deltas: list[float] = field(default_factory=list)
    _publish_lags: list[float] = field(default_factory=list)

    @property
    def cadence(self) -> float | None:
        """Median seconds between new records, once two intervals were seen."""
        if len(self._cadence_deltas) < 2:
            return None
        return min(MAX_CADENCE, max(MIN_CADENCE, median(self._cadence_deltas)))

    @property
    def publish_lag(self) -> float:
        """Estimated seconds from a record's timestamp until the API serves it.

        Based on how old each new record was when first seen; that is an upper
        bound, so 15 seconds are taken off.
        """
        if len(self._publish_lags) < 2:
            return DEFAULT_PUBLISH_LAG
        return min(MAX_PUBLISH_LAG, max(DEFAULT_PUBLISH_LAG, median(self._publish_lags) - 15))

    @property
    def vehicle_on(self) -> bool | None:
        """Car switched on, from the position signal; None until learned."""
        if not self.position_hides_when_on or self.snapshot is None:
            return None
        return not self.snapshot.has_position

    @property
    def trip_active(self) -> bool:
        return self.trip_start_time is not None

    @property
    def data_fresh(self) -> bool | None:
        if self.data_age is None:
            return None
        return self.data_age <= self.config.stale_after

    def set_vehicle_time(self, value: Any) -> None:
        """Store the time of the data the car itself reported, when known."""
        parsed = parse_time(value)
        if parsed is not None:
            self.vehicle_time = parsed

    def restore(self, attributes: dict[str, Any] | None) -> bool:
        """Resume a trip from the attributes saved before a restart.

        Only used when this run has not seen any movement yet and the saved last
        movement is recent enough for the trip to still be open. Returns True when
        the state changed.
        """
        if not attributes or self.last_record_time is None:
            return False
        learned_changed = False
        if attributes.get("position_hides_when_on") is True and not self.position_hides_when_on:
            self.position_hides_when_on = True
            self._seen_position = True
            learned_changed = True
        if self.last_movement_time is not None or self.moving:
            return self._reevaluate() if learned_changed else False
        last_movement = parse_time(attributes.get("last_movement"))
        trip_start = parse_time(attributes.get("trip_start"))
        if (
            last_movement is None
            or trip_start is None
            or last_movement > self.last_record_time
            or (self.last_record_time - last_movement).total_seconds()
            > self.config.trip_end_timeout
        ):
            return self._reevaluate() if learned_changed else False
        self.last_movement_time = last_movement
        self.trip_start_time = trip_start
        self.trip_start_odometer = to_float(attributes.get("trip_start_odometer_km"))
        self.trip_start_level = to_float(attributes.get("trip_start_level_percent"))
        self.trip_start_range = to_float(attributes.get("trip_start_range_km"))
        self.trip_driving_seconds = to_float(attributes.get("trip_driving_seconds")) or 0.0
        stops = to_float(attributes.get("trip_stops"))
        self.trip_stops = int(stops) if stops is not None else 0
        # A trip saved while standing still counts its next movement as a stop.
        self._trip_paused = attributes.get("moving") is not True
        # The car has stood still since its last recorded movement at the latest.
        if self.still_since is None or last_movement < self.still_since:
            self.still_since = last_movement
        return self._reevaluate()

    def restore_last_trip(self, attributes: dict[str, Any] | None) -> bool:
        """Bring back the last trip summary saved before a restart."""
        if self.last_trip is not None or not attributes:
            return False
        if parse_time(attributes.get("start")) is None or parse_time(attributes.get("end")) is None:
            return False
        self.last_trip = {key: attributes.get(key) for key in TRIP_KEYS}
        return True

    def _reevaluate(self) -> bool:
        old = self.state
        self.state = self._evaluate()
        return self.state != old

    def update(self, data: dict[str, Any] | None, now: datetime) -> str | None:
        """Feed one API response (or None after a failed fetch)."""
        if data is not None:
            self.last_api_update = now
            self.record_keys = sorted(data)
            self._ingest(Snapshot.from_record(data))
        else:
            self.new_record = False
        self._refresh_age(now)
        if self.new_record and self.data_age is not None:
            self._publish_lags.append(self.data_age)
            del self._publish_lags[:-CADENCE_SAMPLES]
        self.state = self._evaluate()
        return self.state

    def _ingest(self, snap: Snapshot) -> None:
        previous = self.snapshot
        record_time = snap.record_time
        self.new_record = record_time is not None and (
            self.last_record_time is None or record_time > self.last_record_time
        )
        if not self.new_record:
            # Same record as before (or no usable time): keep the movement verdict,
            # but take plugged from the latest response.
            if previous is not None and snap.plugged is not None:
                previous.plugged = snap.plugged
            if self.snapshot is None and record_time is None:
                self.snapshot = snap
            return

        if self.last_record_time is not None:
            delta = (record_time - self.last_record_time).total_seconds()
            self._cadence_deltas.append(delta)
            del self._cadence_deltas[:-CADENCE_SAMPLES]

        if previous is not None and previous.record_time is not None:
            self.last_interval = self._interval(previous, snap)
            self.moving = self.last_interval.moved
            if previous.odometer is not None and (
                snap.odometer is None
                or not _odometer_plausible(
                    snap.odometer - previous.odometer, self.last_interval.seconds
                )
            ):
                # Keep the last good reading as the reference, so one bad or
                # missing value cannot turn the next good one into a jump.
                snap.odometer = previous.odometer
        else:
            self.last_interval = None
            self.moving = None

        if snap.has_position:
            self._seen_position = True
            self.position_missing_since = None
        elif self.position_missing_since is None:
            self.position_missing_since = record_time
        if (
            not self.position_hides_when_on
            and self.moving
            and self._seen_position
            and not snap.has_position
        ):
            # Driving with the position withdrawn: the position is a parking position.
            self.position_hides_when_on = True

        if self.moving:
            if self.trip_start_time is None:
                start = previous or snap
                self.trip_start_time = start.record_time or record_time
                self.trip_start_odometer = start.odometer
                self.trip_start_level = start.level
                self.trip_start_range = start.range_km
                self.trip_driving_seconds = 0.0
                self.trip_stops = 0
                self._trip_paused = False
            elif self._trip_paused:
                self.trip_stops += 1
                self._trip_paused = False
            if self.last_interval is not None:
                self.trip_driving_seconds += self.last_interval.seconds
        elif self.trip_start_time is not None:
            self._trip_paused = True

        if self.moving and self.position_hides_when_on and snap.has_position:
            # Moved during the interval but parked and switched off by now.
            self.last_movement_time = record_time
            self.moving = False
            self.still_since = record_time
            self._end_trip(snap)

        if self.moving:
            self.last_movement_time = record_time
            self.still_since = None
        elif self.moving is False:
            if self.still_since is None:
                # The car stood still for the whole interval that just ended.
                self.still_since = previous.record_time if previous else record_time
        else:
            # First record, or nothing to compare: assume the car stands since now.
            if self.still_since is None:
                self.still_since = record_time

        self.snapshot = snap
        self.last_record_time = record_time

    def _interval(self, previous: Snapshot, current: Snapshot) -> Interval:
        seconds = (current.record_time - previous.record_time).total_seconds()
        odometer_delta = None
        if previous.odometer is not None and current.odometer is not None:
            odometer_delta = current.odometer - previous.odometer
            if not _odometer_plausible(odometer_delta, seconds):
                # Backwards or faster than a car drives: a bad reading, not movement.
                odometer_delta = None
        distance = None
        if previous.has_position and current.has_position:
            distance = haversine_m(
                previous.latitude, previous.longitude, current.latitude, current.longitude
            )

        if odometer_delta is None and distance is None:
            moved = None
        else:
            # The odometer counts whole kilometres, so +1 can mean 50 m of rolling
            # across a kilometre mark. +1 only counts as movement while a trip is
            # already moving, or while the car was switched on for the whole
            # interval (position hidden, VW); +2 or more always does (over 1 km
            # travelled).
            car_was_on = self.position_hides_when_on and not previous.has_position
            odometer_moved = odometer_delta is not None and (
                odometer_delta >= 2
                or (odometer_delta >= 1 and (self.moving is True or car_was_on))
            )
            position_moved = (
                distance is not None and distance >= self.config.move_threshold_m
            )
            moved = bool(odometer_moved or position_moved)

        speed = None
        if seconds > 0 and moved is not None:
            if not moved:
                speed = 0.0
            elif distance is not None and distance >= self.config.move_threshold_m:
                speed = distance / seconds * 3.6
            elif odometer_delta is not None:
                speed = odometer_delta * 3600 / seconds
        return Interval(
            seconds=seconds,
            odometer_delta_km=odometer_delta,
            distance_m=round(distance) if distance is not None else None,
            moved=moved,
            average_speed_kmh=round(speed, 1) if speed is not None else None,
        )

    def _refresh_age(self, now: datetime) -> None:
        if self.last_record_time is None:
            self.data_age = None
        else:
            self.data_age = max(0.0, (now - self.last_record_time).total_seconds())
        if self.vehicle_time is None:
            self.vehicle_data_age = None
        else:
            self.vehicle_data_age = max(0.0, (now - self.vehicle_time).total_seconds())

    def _end_trip(self, snap: Snapshot | None = None) -> None:
        if self.trip_start_time is not None:
            self.last_trip = self._trip_summary(snap or self.snapshot)
            self.trips_ended += 1
        self.trip_start_time = None
        self.trip_start_odometer = None
        self.trip_start_level = None
        self.trip_start_range = None
        self.trip_driving_seconds = 0.0
        self.trip_stops = 0
        self._trip_paused = False

    def _trip_summary(self, snap: Snapshot | None) -> dict[str, Any]:
        """Summary of the trip that is ending (no positions).

        The end is the last record that showed movement (or, for a car that hides
        its position while on, the record in which it was back parked), so the
        times are accurate to one record interval (about 3 minutes for VW).
        """
        start = self.trip_start_time
        end = self.last_movement_time or self.last_record_time or start
        if end < start:
            end = start
        distance = level_used = range_used = None
        if snap is not None:
            if snap.odometer is not None and self.trip_start_odometer is not None:
                distance = max(0.0, snap.odometer - self.trip_start_odometer)
            if snap.level is not None and self.trip_start_level is not None:
                level_used = self.trip_start_level - snap.level
            if snap.range_km is not None and self.trip_start_range is not None:
                range_used = self.trip_start_range - snap.range_km
        driving = self.trip_driving_seconds
        average_speed = None
        if distance is not None and driving > 0:
            average_speed = round(distance * 3600 / driving, 1)
        level_per_100 = None
        if level_used is not None and distance:
            level_per_100 = round(level_used * 100 / distance, 1)
        return {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "distance_km": distance,
            "duration_minutes": round((end - start).total_seconds() / 60, 1),
            "driving_minutes": round(driving / 60, 1),
            "stops": self.trip_stops,
            "average_speed_kmh": average_speed,
            "start_odometer_km": self.trip_start_odometer,
            "end_odometer_km": snap.odometer if snap is not None else None,
            "start_level_percent": self.trip_start_level,
            "end_level_percent": snap.level if snap is not None else None,
            "level_used_percent": level_used,
            "level_per_100km_percent": level_per_100,
            "range_used_km": range_used,
        }

    def _evaluate(self) -> str | None:
        snap = self.snapshot
        if snap is None or self.last_record_time is None:
            return None
        state = self._evaluate_record()
        if self.data_age is not None and self.data_age > self.config.stale_after:
            # Some brands stop sending records while the car sleeps: a car last seen
            # parked stays parked; any other old state is reported as stale.
            return STATE_PARKED if state == STATE_PARKED else STATE_STALE
        return state

    def _evaluate_record(self) -> str:
        snap = self.snapshot
        if self.moving:
            return STATE_MOVING
        if snap.plugged:
            self._end_trip()
            return STATE_PARKED
        if self.position_hides_when_on:
            if snap.has_position:
                self._end_trip()
                return STATE_PARKED
            on_since = self.position_missing_since
            if self.last_movement_time is not None and (
                on_since is None or self.last_movement_time > on_since
            ):
                on_since = self.last_movement_time
            if on_since is not None and (
                (self.last_record_time - on_since).total_seconds() <= MAX_ON_WITHOUT_MOVEMENT
            ):
                return STATE_TEMPORARY_STOP if self.trip_active else STATE_READY
        if self.still_since is None:
            return STATE_UNDETERMINED
        still_for = (self.last_record_time - self.still_since).total_seconds()
        if still_for > self.config.trip_end_timeout:
            self._end_trip()
            return STATE_PARKED
        if self.moving is None:
            # Nothing to compare yet (first record after start).
            return STATE_UNDETERMINED
        if self.trip_active:
            return STATE_TEMPORARY_STOP
        return STATE_STATIONARY

    def next_poll_delay(
        self,
        now: datetime,
        base_interval: float,
        min_delay: float = 15,
    ) -> float:
        """Seconds until the next poll, timed for when TRONITY should have a new record.

        Records appear in the API ``publish_lag`` seconds after their timestamp and
        about every ``cadence`` seconds. With ``base_interval`` shorter than the
        cadence it skips the polls that cannot return anything new: it waits until
        the next record should be served (at most one cadence plus the lag), then
        retries every ``base_interval`` seconds. Polls are never closer together than
        ``base_interval``, so there are never more requests than with fixed polling. With a longer ``base_interval`` it never polls more
        often than ``base_interval`` and waits at most one cadence longer.
        """
        cadence = self.cadence
        if cadence is None or self.last_record_time is None:
            return base_interval
        lag = self.publish_lag
        if base_interval >= cadence:
            # The user asked for polls no more often than base_interval: wait at
            # least that long, then land just after the next expected record.
            earliest = now + timedelta(seconds=base_interval)
            behind = (earliest - self.last_record_time).total_seconds() - lag
            records = max(1, math.ceil(behind / cadence))
            expected = self.last_record_time + timedelta(seconds=records * cadence + lag)
            delay = (expected - now).total_seconds()
            return max(base_interval, min(delay, base_interval + cadence))
        floor = max(min_delay, base_interval)
        expected = self.last_record_time + timedelta(seconds=cadence + lag)
        delay = (expected - now).total_seconds()
        # Not before the next record is expected, and never sooner than the
        # interval the user set; an overdue record is retried at that interval.
        return max(floor, min(delay, cadence + lag))

    def attributes(self) -> dict[str, Any]:
        """Extra state attributes for the vehicle state sensor (no positions)."""
        interval = self.last_interval
        trip_distance = None
        if (
            self.trip_start_odometer is not None
            and self.snapshot is not None
            and self.snapshot.odometer is not None
        ):
            trip_distance = self.snapshot.odometer - self.trip_start_odometer
        return {
            "source": "derived from odometer and position changes between TRONITY records",
            "moving": self.moving,
            "trip_active": self.trip_active,
            "trip_start": self.trip_start_time.isoformat() if self.trip_start_time else None,
            "trip_start_odometer_km": self.trip_start_odometer,
            "trip_distance_km": trip_distance,
            "trip_start_level_percent": self.trip_start_level,
            "trip_start_range_km": self.trip_start_range,
            "trip_driving_seconds": round(self.trip_driving_seconds),
            "trip_stops": self.trip_stops,
            "last_movement": self.last_movement_time.isoformat()
            if self.last_movement_time
            else None,
            "still_since": self.still_since.isoformat() if self.still_since else None,
            "interval_seconds": interval.seconds if interval else None,
            "interval_odometer_delta_km": interval.odometer_delta_km if interval else None,
            "interval_distance_m": interval.distance_m if interval else None,
            "record_cadence_seconds": self.cadence,
            "publish_lag_seconds": round(self.publish_lag),
            "vehicle_on": self.vehicle_on,
            "position_hides_when_on": self.position_hides_when_on,
            "data_age_seconds": round(self.data_age) if self.data_age is not None else None,
            "vehicle_data_time": self.vehicle_time.isoformat() if self.vehicle_time else None,
            "vehicle_data_age_seconds": round(self.vehicle_data_age)
            if self.vehicle_data_age is not None
            else None,
        }
