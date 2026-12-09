"""Constants for the Tronity integration."""

DOMAIN = "tronity"
CONF_CLIENT_ID = "client_id"
CONF_CLIENT_SECRET = "client_secret"
CONF_VEHICLE_ID = "vehicle_id"
CONF_BEARER_TOKEN = "bearer_token"
CONF_DISPLAY_NAME = "display_name"
CONF_VEHICLE_DATA = "vehicle_data"
CONF_DATA_COORDINATOR = "coordinator"
CONF_POLL_INTERVAL = "poll_interval"

DEFAULT_POLL_INTERVAL = 60
MIN_POLL_INTERVAL = 60
MAX_POLL_INTERVAL = 86400
# Seconds the optional charge endpoint is left alone after a server error.
CHARGE_ERROR_BACKOFF = 300

CONF_AUTH_URL = "https://api.tronity.tech/authentication"
CONF_VEHICLES_URL = "https://api.tronity.tech/tronity/vehicles/"
# Its lastUpdate is the time of the data the car itself reported (VW, Dec 2026).
CONF_VEHICLE_CHARGE_URL = "https://api.tronity.tech/v1/vehicles/{vehicle_id}/charge"

# Vehicle state detection and polling (local extension).
CONF_SMART_POLLING = "smart_polling"
CONF_MOVE_THRESHOLD = "move_threshold_m"
CONF_TRIP_END_TIMEOUT = "trip_end_timeout"
CONF_STALE_AFTER = "stale_after"
CONF_DIAGNOSTIC_LOG = "diagnostic_log"
CONF_VEHICLE_TIME = "vehicle_time"
CONF_TRACKER = "tracker"
# Fired when the tracker closes a trip; data is the trip summary (no positions).
EVENT_TRIP_ENDED = "tronity_trip_ended"

DEFAULT_SMART_POLLING = True
DEFAULT_DIAGNOSTIC_LOG = False
# One extra request per new record, so off unless the user turns it on.
DEFAULT_VEHICLE_TIME = False
MAX_BACKOFF = 900
DIAGNOSTIC_LOG_DIR = "tronity_diag"
DIAGNOSTIC_LOG_MAX_BYTES = 20 * 1024 * 1024
