"""Constants for the Frame Art Shuffler integration."""

DOMAIN = "frame_art_shuffler"
DEFAULT_PORT = 8002
DEFAULT_TIMEOUT = 30

DEFAULT_METADATA_RELATIVE_PATH = "www/frame_art/metadata.json"
TOKEN_DIR_NAME = "frame_art_shuffler/tokens"
LOG_STORAGE_RELATIVE_PATH = "frame_art/logs"
LOG_EVENTS_FILENAME = "events.json"
LOG_SUMMARY_FILENAME = "summary.json"
LOG_TAG_NONE = "<none>"

CONF_METADATA_PATH = "metadata_path"
CONF_TOKEN_DIR = "token_dir"
CONF_SHORT_NAME = "short_name"
CONF_TAGS = "tags"
CONF_EXCLUDE_TAGS = "exclude_tags"
CONF_SHUFFLE_FREQUENCY = "shuffle_frequency_minutes"
CONF_NEXT_SHUFFLE_TIME = "next_shuffle_time"
CONF_ENABLE_AUTO_SHUFFLE = "enable_auto_shuffle"
CONF_TV_ID = "tv_id"
CONF_MOTION_SENSOR = "motion_sensor"  # Deprecated: use CONF_MOTION_SENSORS
CONF_MOTION_SENSORS = "motion_sensors"
CONF_LIGHT_SENSOR = "light_sensor"
CONF_MIN_LUX = "min_lux"
CONF_MAX_LUX = "max_lux"
CONF_MIN_BRIGHTNESS = "min_brightness"
CONF_MAX_BRIGHTNESS = "max_brightness"
CONF_ENABLE_DYNAMIC_BRIGHTNESS = "enable_dynamic_brightness"
CONF_ENABLE_MOTION_CONTROL = "enable_motion_control"
CONF_MOTION_OFF_DELAY = "motion_off_delay"
CONF_LOGGING_ENABLED = "logging_enabled"
CONF_LOG_RETENTION_MONTHS = "log_retention_months"
CONF_LOG_FLUSH_MINUTES = "log_flush_interval_minutes"

# Tagsets
CONF_TAGSETS = "tagsets"
CONF_SELECTED_TAGSET = "selected_tagset"
CONF_OVERRIDE_TAGSET = "override_tagset"
CONF_ACTIVE_OVERRIDE_ID = "active_override_id"
CONF_ACTIVE_OVERRIDE_REFERENCE = "active_override_reference"
CONF_SCHEDULED_OVERRIDES = "scheduled_overrides"
CONF_OVERRIDE_EXPIRY_TIME = "override_expiry_time"

DEFAULT_LOGGING_ENABLED = True
DEFAULT_LOG_RETENTION_MONTHS = 6
DEFAULT_LOG_FLUSH_MINUTES = 5

# Library sync (multi-home: mirror library from GitHub; see
# ha-frame-art-manager/docs/MULTI_HOME_PLAN.md §4)
CONF_LIBRARY_SYNC_TOKEN = "library_sync_token"
CONF_LIBRARY_SYNC_REPO = "library_sync_repo"
CONF_LIBRARY_SYNC_BRANCH = "library_sync_branch"
CONF_LIBRARY_SYNC_INTERVAL = "library_sync_interval_minutes"
DEFAULT_LIBRARY_SYNC_REPO = "billyfw/frame_art"
DEFAULT_LIBRARY_SYNC_BRANCH = "main"
DEFAULT_LIBRARY_SYNC_INTERVAL = 15
LOG_PENDING_FILENAME = "pending.json"
EVENT_LIBRARY_SYNCED = f"{DOMAIN}_library_synced"
SERVICE_SYNC_LIBRARY = "sync_library"

SIGNAL_SHUFFLE = f"{DOMAIN}_shuffle"
SIGNAL_AUTO_SHUFFLE_NEXT = f"{DOMAIN}_auto_shuffle_next"

# Display targets (0.4.0): a target in entry.data["tvs"] is a Frame TV or a wall tablet.
# See targets.py and docs/TABLET_TARGETS.md.
CONF_KIND = "kind"
KIND_TV = "tv"
KIND_TABLET = "tablet"
CONF_SHOWING_ENTITY = "showing_entity"
DEFAULT_TABLET_SHUFFLE_MINUTES = 5

# Library location (0.4.0). New entries keep the library outside www, because HA serves www at
# /local/ without login; tablets get pictures through each target's image entity instead.
CONF_LIBRARY_DIR = "library_dir"
DEFAULT_LIBRARY_DIR = "/media/frame_art"
DERIVATIVE_DIR_NAME = ".derivatives"

# Power control (0.5.0): how the shuffler switches a TV's screen off and on. An explicit per-TV setting chosen in
# the options flow, never inferred from the model or from a token on disk (docs/POWER_CONTROL.md).
# - remote_keys: holds the remote's power key over the WebSocket (Art Mode screen sleep on the Frames that honor
#   it) and wakes with Wake-on-LAN. The default, and every TV set up before 0.5.0.
# - ip_control: Samsung IP Control (JSON-RPC over HTTPS, port 1516): a real standby and power-on. For Frames that
#   ignore the power-key hold (2024 on: the hold flips them between Art Mode and TV mode instead).
CONF_POWER_CONTROL = "power_control"
POWER_CONTROL_REMOTE_KEYS = "remote_keys"
POWER_CONTROL_IP_CONTROL = "ip_control"
POWER_CONTROLS = (POWER_CONTROL_REMOTE_KEYS, POWER_CONTROL_IP_CONTROL)
DEFAULT_POWER_CONTROL = POWER_CONTROL_REMOTE_KEYS
