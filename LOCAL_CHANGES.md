# Local changes to the TRONITY integration (manifest version kept at 0.2.0)

Base: upstream https://github.com/tronity/homeassistant commit a5205ed (0.2.0).
Branch: `feature/vehicle-state-detection` in this repository.

## What was added

- `vehicle_state.py`: state machine that derives the vehicle state from consecutive
  TRONITY records (odometer and position changes). No Home Assistant imports, unit tested.
- New entities (entity IDs follow the existing pattern, e.g. `sensor.id_4_tronity_id_4_vehicle_state`):
  - `sensor ... vehicle_state` (enum: parked, ready, moving, temporary_stop, stationary, unknown, stale)
  - `sensor ... average_speed` (km/h, average over the last record interval)
  - `sensor ... last_record_timestamp` (TRONITY record time)
  - `sensor ... vehicle_last_update` (time of the car's own data, from `/v1/vehicles/{id}/charge`)
  - `sensor ... last_api_update`, `sensor ... data_age` (diagnostic)
  - `binary_sensor ... moving`, `binary_sensor ... data_fresh` (diagnostic)
  - `speed`, `power`, `gear`, `consumption`, `driving`, `ignition`, `ready` are created only
    when the API delivers the field. For the VW ID.4 it does not, so they are not created.
- Polling timed to the TRONITY record cadence (about 180 s), HTTP 429 with Retry-After,
  exponential backoff on errors.
- Options: smart polling, movement threshold, trip end timeout, stale threshold,
  diagnostic JSONL log (`/config/tronity_diag/<entry_id>.jsonl`, no VIN, token or position).
- Options flow fixed for HA 2025.12+ (no `config_entry` assignment, reload after save).

## Findings about the API (VW ID.4, December 2026)

- `GET /tronity/vehicles/{id}/last_record` returns odometer, range, level, charging, plugged,
  chargerPower, chargeRemainingTime, latitude, longitude, status (null), timestamp, lastUpdate.
  No speed, driving, power, ignition, ready, gear or consumption.
- `timestamp` advances about every 180 s, also while the car is parked: it is the time
  TRONITY last polled the car, not the time of the car's data.
- `lastUpdate` of `GET /v1/vehicles/{id}/charge` (and `/v1/vehicles/{id}/bulk`) is the car's own data time.
- While driving, odometer and position change every 180 s.
- `/records`, `/trips`, `/idles`, `/sleeps` return 404; `/v1/.../location` and `/v1/.../odometer` return 403.

## Rollback

On the Home Assistant host:

    cd /config/custom_components && rm -rf tronity && tar xf /config/backups_custom/tronity-0.2.0-20261207.tar

then restart Home Assistant. Entities added by this version stay in the entity registry as
unavailable and can be removed in Settings > Entities.

## Protection against HACS updates

A HACS (Marketplace) update of TRONITY overwrites `custom_components/tronity`. Re-apply with
`git diff a5205ed > tronity-local.patch` from this repository and `git apply` on top of the new
upstream version, or redeploy this branch.
