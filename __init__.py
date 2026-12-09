"""The Tronity integration."""
from __future__ import annotations
import json
from cachetools import TTLCache
from typing import Any
import aiohttp
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import logging
import os


from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.config_entries as ha_config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DOMAIN,
    CONF_CLIENT_ID,
    CONF_VEHICLE_ID,
    CONF_CLIENT_SECRET,
    CONF_POLL_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
    CHARGE_ERROR_BACKOFF,
    MAX_POLL_INTERVAL,
    CONF_AUTH_URL,
    CONF_DATA_COORDINATOR,
    CONF_VEHICLES_URL,
    CONF_VEHICLE_CHARGE_URL,
    CONF_SMART_POLLING,
    CONF_MOVE_THRESHOLD,
    CONF_TRIP_END_TIMEOUT,
    CONF_STALE_AFTER,
    CONF_DIAGNOSTIC_LOG,
    CONF_VEHICLE_TIME,
    CONF_TRACKER,
    EVENT_TRIP_ENDED,
    DEFAULT_SMART_POLLING,
    DEFAULT_DIAGNOSTIC_LOG,
    DEFAULT_VEHICLE_TIME,
    MAX_BACKOFF,
    DIAGNOSTIC_LOG_DIR,
    DIAGNOSTIC_LOG_MAX_BYTES,
)
from .vehicle_state import (
    DEFAULT_MOVE_THRESHOLD_M,
    DEFAULT_STALE_AFTER,
    DEFAULT_TRIP_END_TIMEOUT,
    TrackerConfig,
    VehicleStateTracker,
    to_float,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
]

token_cache = TTLCache(maxsize=32, ttl=300)


class AuthFailedDuringFetch(UpdateFailed):
    """Raised when vehicle data fetch fails due to invalid authentication."""


class RateLimited(UpdateFailed):
    """Raised when TRONITY answers HTTP 429."""

    def __init__(self, message: str, retry_after: float | None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header (delta seconds or HTTP date)."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _entry_option(entry: ConfigEntry, key: str, default: Any) -> Any:
    """Read an option, falling back to entry data and then to the default."""
    options = getattr(entry, "options", None) or {}
    if key in options:
        return options[key]
    return entry.data.get(key, default)


def _number_option(entry: ConfigEntry, key: str, default: float, low: float, high: float) -> float:
    value = to_float(_entry_option(entry, key, default))
    if value is None:
        value = default
    return max(low, min(high, value))


def _write_diagnostic_line(path: str, line: str) -> None:
    """Append one JSON line, rotating the file once it grows too large."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.getsize(path) > DIAGNOSTIC_LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except FileNotFoundError:
        pass
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


async def _safe_json_response(response: aiohttp.ClientResponse, context: str) -> dict[str, Any]:
    """Read JSON safely even when upstream sends an incorrect content type."""
    try:
        payload = await response.json(content_type=None)
    except (aiohttp.ContentTypeError, json.JSONDecodeError) as err:
        _LOGGER.warning(
            "Tronity returned invalid JSON for %s (status=%s, content-type=%s)",
            context,
            response.status,
            response.headers.get("Content-Type"),
        )
        raise UpdateFailed(
            f"Invalid API response while reading {context}: HTTP {response.status}"
        ) from err

    if not isinstance(payload, dict):
        raise UpdateFailed(f"Invalid API response while reading {context}: expected object")

    return payload

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tronity from a config entry."""

    client_id = entry.data[CONF_CLIENT_ID]
    client_secret = entry.data[CONF_CLIENT_SECRET]
    vehicle_id = entry.data[CONF_VEHICLE_ID]
    auth_url = CONF_AUTH_URL
    vehicle_url = CONF_VEHICLES_URL

    cache_key = (entry.entry_id, client_id, client_secret)
    poll_interval_value = entry.options.get(
        CONF_POLL_INTERVAL,
        entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
    )
    try:
        poll_interval = int(poll_interval_value)
    except (TypeError, ValueError):
        poll_interval = DEFAULT_POLL_INTERVAL
    poll_interval = max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, poll_interval))
    base_interval = timedelta(seconds=poll_interval)
    smart_polling = bool(_entry_option(entry, CONF_SMART_POLLING, DEFAULT_SMART_POLLING))
    diagnostic_log = bool(_entry_option(entry, CONF_DIAGNOSTIC_LOG, DEFAULT_DIAGNOSTIC_LOG))
    tracker = VehicleStateTracker(
        TrackerConfig(
            move_threshold_m=_number_option(
                entry, CONF_MOVE_THRESHOLD, DEFAULT_MOVE_THRESHOLD_M, 20, 5000
            ),
            trip_end_timeout=_number_option(
                entry, CONF_TRIP_END_TIMEOUT, DEFAULT_TRIP_END_TIMEOUT, 60, 7200
            ),
            stale_after=_number_option(
                entry, CONF_STALE_AFTER, DEFAULT_STALE_AFTER, 120, 86400
            ),
        )
    )
    failures = 0
    trips_reported = 0
    vehicle_time_supported = bool(
        _entry_option(entry, CONF_VEHICLE_TIME, DEFAULT_VEHICLE_TIME)
    )
    last_vehicle_time_record = None
    vehicle_time_blocked_until: datetime | None = None
    diagnostic_path = None
    if diagnostic_log:
        config_dir = getattr(getattr(hass, "config", None), "config_dir", None) or "/config"
        diagnostic_path = os.path.join(
            config_dir, DIAGNOSTIC_LOG_DIR, f"{entry.entry_id}.jsonl"
        )

    async def get_bearer_token(client_id: str, client_secret: str) -> str:
        """Get bearer token for authentication."""

        if cache_key in token_cache:
            return token_cache[cache_key]

        try:
            session = async_get_clientsession(hass)
            async with session.post(
                auth_url,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "app",
                },
                timeout=10,
            ) as response:
                if response.status in (401, 403):
                    raise ConfigEntryAuthFailed(
                        "Authentication failed with provided credentials"
                    )
                if response.status == 429:
                    raise RateLimited(
                        "Rate limited by authentication API",
                        _retry_after_seconds(response.headers.get("Retry-After")),
                    )
                if response.status not in (200, 201):
                    raise UpdateFailed(f"Failed to authenticate: {response.status}")
                response_json = await _safe_json_response(response, "authentication")
                bearer_token = response_json.get("access_token")
                if not bearer_token:
                    raise ConfigEntryAuthFailed(
                        "Authentication failed: missing access token in response"
                    )
                token_cache[cache_key] = bearer_token
                return bearer_token
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise UpdateFailed("Error while communicating with authentication API") from exc

    async def async_fetch_data():
        """Fetch data from Tronity API."""
        async def fetch_last_record(token: str) -> dict[str, Any]:
            headers = {"Authorization": f"Bearer {token}"}
            session = async_get_clientsession(hass)
            async with session.get(
                vehicle_url + vehicle_id + "/last_record",
                headers=headers,
                timeout=20,
            ) as response:
                if response.status in (401, 403):
                    raise AuthFailedDuringFetch(
                        "Authentication failed while fetching vehicle data"
                    )
                if response.status == 429:
                    raise RateLimited(
                        "Rate limited while fetching vehicle data",
                        _retry_after_seconds(response.headers.get("Retry-After")),
                    )
                if response.status >= 400:
                    raise UpdateFailed(f"Failed to fetch vehicle data: {response.status}")

                data = await _safe_json_response(response, "vehicle last_record")
                _LOGGER.debug(
                    "Tronity update %s: keys=%s charging=%r plugged=%r odometer=%r "
                    "timestamp=%r lastUpdate=%r",
                    entry.title,
                    sorted(data),
                    data.get("charging"),
                    data.get("plugged"),
                    data.get("odometer"),
                    data.get("timestamp") or data.get("time") or data.get("createdAt"),
                    data.get("lastUpdate"),
                )
                return data

        try:
            async with asyncio.timeout(60):
                bearer_token = await get_bearer_token(client_id, client_secret)
                try:
                    return await fetch_last_record(bearer_token)
                except AuthFailedDuringFetch:
                    token_cache.pop(cache_key, None)
                    refreshed_token = await get_bearer_token(client_id, client_secret)
                    try:
                        return await fetch_last_record(refreshed_token)
                    except AuthFailedDuringFetch as exc:
                        raise ConfigEntryAuthFailed(
                            "Authentication failed with provided credentials"
                        ) from exc

        except asyncio.TimeoutError as exc:
            raise UpdateFailed("Timeout while communicating with API") from exc
        except aiohttp.ClientError as exc:
            raise UpdateFailed("Error while communicating with vehicle API") from exc

    async def async_log_diagnostics(data: dict[str, Any] | None, now: datetime, error: str | None) -> None:
        """Write one redacted line per refresh for road tests (no VIN, token or position)."""
        if diagnostic_path is None:
            return
        interval = tracker.last_interval
        record = {
            "fetched": now.isoformat(),
            "error": error,
            "new_record": tracker.new_record,
            "record_time": tracker.last_record_time.isoformat()
            if tracker.last_record_time
            else None,
            "data_age_s": round(tracker.data_age, 1) if tracker.data_age is not None else None,
            "state": tracker.state,
            "moving": tracker.moving,
            "interval_s": interval.seconds if interval else None,
            "odometer_delta_km": interval.odometer_delta_km if interval else None,
            "moved_m": interval.distance_m if interval else None,
            "avg_speed_kmh": interval.average_speed_kmh if interval else None,
            "cadence_s": tracker.cadence,
            "publish_lag_s": round(tracker.publish_lag),
            "vehicle_on": tracker.vehicle_on,
            "trips_ended": tracker.trips_ended,
            "vehicle_time": tracker.vehicle_time.isoformat()
            if tracker.vehicle_time
            else None,
            "vehicle_data_age_s": round(tracker.vehicle_data_age)
            if tracker.vehicle_data_age is not None
            else None,
            "next_poll_s": coordinator.update_interval.total_seconds()
            if coordinator.update_interval
            else None,
        }
        if data is not None:
            record["keys"] = sorted(data)
            for key in ("odometer", "range", "level", "charging", "plugged",
                        "chargerPower", "chargeRemainingTime", "status",
                        "timestamp", "lastUpdate"):
                record[key] = data.get(key)
            record["position"] = (
                "present" if data.get("latitude") is not None else "missing"
            )
        try:
            await hass.async_add_executor_job(
                _write_diagnostic_line, diagnostic_path, json.dumps(record, default=str)
            )
        except OSError as err:
            _LOGGER.warning("Tronity diagnostic log write failed: %s", err)

    async def async_fetch_vehicle_time(record_stamp: Any) -> None:
        """Read the car-side data time once per new TRONITY record.

        last_record.timestamp only tells when TRONITY last asked the car; the
        lastUpdate of the charge endpoint tells how old the car's own data is.
        Best effort: errors never fail the main update. The call is switched off
        for this session after 403/404, paused after 429 (Retry-After or one poll
        interval), and retried on the next poll after a timeout or 5xx.
        """
        nonlocal vehicle_time_supported, last_vehicle_time_record, vehicle_time_blocked_until
        if not vehicle_time_supported or record_stamp is None:
            return
        if record_stamp == last_vehicle_time_record:
            return
        now = datetime.now(timezone.utc)
        if vehicle_time_blocked_until is not None and now < vehicle_time_blocked_until:
            return
        try:
            token = await get_bearer_token(client_id, client_secret)
            session = async_get_clientsession(hass)
            async with session.get(
                CONF_VEHICLE_CHARGE_URL.format(vehicle_id=vehicle_id),
                headers={"Authorization": f"Bearer {token}"},
                timeout=20,
            ) as response:
                if response.status in (403, 404):
                    vehicle_time_supported = False
                    _LOGGER.info(
                        "Tronity charge endpoint not available (HTTP %s), "
                        "vehicle data time disabled",
                        response.status,
                    )
                    return
                if response.status == 429:
                    wait = _retry_after_seconds(response.headers.get("Retry-After"))
                    vehicle_time_blocked_until = now + timedelta(
                        seconds=max(poll_interval, min(wait or 0, MAX_POLL_INTERVAL))
                    )
                    _LOGGER.debug("Tronity charge endpoint rate limited")
                    return
                if response.status >= 500:
                    # Server trouble: do not add a request to every poll meanwhile.
                    vehicle_time_blocked_until = now + timedelta(
                        seconds=max(poll_interval, CHARGE_ERROR_BACKOFF)
                    )
                    return
                if response.status >= 400:
                    last_vehicle_time_record = record_stamp
                    return
                payload = await _safe_json_response(response, "vehicle charge")
            tracker.set_vehicle_time(payload.get("lastUpdate"))
            last_vehicle_time_record = record_stamp
        except Exception as err:  # noqa: BLE001 - optional data, never fatal
            _LOGGER.debug("Tronity vehicle data time not read: %s", err)

    def async_report_trip() -> None:
        """Fire EVENT_TRIP_ENDED once for every trip the tracker closed."""
        nonlocal trips_reported
        if tracker.trips_ended == trips_reported or tracker.last_trip is None:
            return
        trips_reported = tracker.trips_ended
        hass.bus.async_fire(
            EVENT_TRIP_ENDED,
            {
                "config_entry_id": entry.entry_id,
                "vehicle": entry.title,
                **tracker.last_trip,
            },
        )

    async def async_update_data():
        """Fetch data, update the state tracker and schedule the next poll."""
        nonlocal failures
        try:
            data = await async_fetch_data()
        except ConfigEntryAuthFailed:
            raise
        except UpdateFailed as err:
            failures += 1
            now = datetime.now(timezone.utc)
            # Exponential backoff 1x, 2x, 4x ... of the poll interval, capped at
            # MAX_BACKOFF; a Retry-After from a 429 always wins (up to one day).
            delay = max(poll_interval, min(MAX_BACKOFF, poll_interval * 2 ** min(failures - 1, 10)))
            if isinstance(err, RateLimited) and err.retry_after is not None:
                delay = max(delay, min(err.retry_after, MAX_POLL_INTERVAL))
            coordinator.update_interval = timedelta(seconds=delay)
            tracker.update(None, now)
            _LOGGER.debug(
                "Tronity update failed (%s, attempt %s), next try in %ss",
                err, failures, round(delay),
            )
            await async_log_diagnostics(None, now, str(err))
            raise

        failures = 0
        await async_fetch_vehicle_time(data.get("timestamp"))
        now = datetime.now(timezone.utc)
        tracker.update(data, now)
        async_report_trip()
        if smart_polling:
            delay = tracker.next_poll_delay(now, poll_interval)
            coordinator.update_interval = timedelta(seconds=delay)
        else:
            coordinator.update_interval = base_interval
        await async_log_diagnostics(data, now, None)
        return data

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=async_update_data,
        update_interval=base_interval,
    )

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        CONF_DATA_COORDINATOR: coordinator,
        CONF_TRACKER: tracker,
    }

    await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hasattr(ha_config_entries, "OptionsFlowWithReload"):
        # HA before 2025.8: reload ourselves so changed options apply at once.
        entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after its options changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


class TronityEntity(CoordinatorEntity):
    """Defines a base Tronity entity."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator)
        self.vehicle_id = entry.data[CONF_VEHICLE_ID]
        self.display_name = entry.title

    @property
    def data(self):
        """Shortcut to access coordinator data for the entity."""
        return self.coordinator.data

    @property
    def device_info(self) -> DeviceInfo:
        """Return metadata for Home Assistant device registry grouping."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.vehicle_id)},
            name=self.display_name,
            manufacturer="Tronity",
            model="Connected Vehicle",
        )
