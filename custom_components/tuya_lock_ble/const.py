"""Constants for Tuya Lock Bluetooth."""

from typing import Final

DOMAIN: Final = "tuya_lock_ble"
MANUFACTURER: Final = "Tuya"

CONF_DEVICE_ID: Final = "device_id"
CONF_UUID: Final = "uuid"
CONF_LOCAL_KEY: Final = "local_key"
CONF_PRODUCT_ID: Final = "product_id"
CONF_MODEL: Final = "model"
CONF_USER_CODE: Final = "user_code"

CONF_KEEP_CONNECTED: Final = "keep_connected"
CONF_RELOCK_DELAY: Final = "relock_delay"
DEFAULT_KEEP_CONNECTED: Final = False
DEFAULT_RELOCK_DELAY: Final = 3

# Same public client as the Home Assistant Tuya integration (QR code login).
TUYA_CLIENT_ID: Final = "HA_3y9q4ak7g4ephrvke"
TUYA_SCHEMA: Final = "haauthorize"

RESPONSE_TIMEOUT: Final = 8.0
REMOTE_TIMEOUT: Final = 10.0
IDLE_DISCONNECT: Final = 20.0
PASSAGE_SETTLE_TIMEOUT: Final = 6.0
PASSAGE_SETTLE_DELAY: Final = 1.0
PASSAGE_GUARD: Final = 30
PASSAGE_MAX_RETRIES: Final = 2
REFRESH_INTERVAL: Final = 6 * 3600
# The lock adds its own unlock record (fingerprint or remote) right after a remote unlock.
REMOTE_ECHO_WINDOW: Final = 10.0

LAST_UNLOCK_HOME_ASSISTANT: Final = "home_assistant"
