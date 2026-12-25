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
# Right after the login the lock answers the status request with the last value of every data
# point, last unlock included: an untimed unlock record in this window is not a new unlock.
STATUS_WINDOW: Final = 5.0
# An unlock record newer than this is live and shows the lock unlocked; an older one was stored.
LIVE_RECORD_WINDOW: Final = 30.0

# Connection: one more login after a lock that connects but does not answer.
LOGIN_RETRY_DELAY: Final = 1.0
# Background recovery of a lock that stopped answering while it still advertises.
RECOVERY_DELAYS: Final = (15, 30, 60, 120, 300)
RECOVERY_ON_RETURN: Final = 5
# This many logins in a row without an answer to the key: the local key probably changed.
UNANSWERED_KEY_LIMIT: Final = 5
# Background attempts make a single connection attempt so they never hold the adapter for long.
RECOVERY_CONNECT_ATTEMPTS: Final = 1
# A failed command is sent again when the lock answers, if it is not older than this.
PENDING_MAX_AGE: Final = 3600

# A wrong finger or code is a moment, not a state: the alarm goes back to none after this delay.
ALARM_CLEAR_DELAY: Final = 60
ALARM_NONE: Final = "none"
# The lock raises low battery around 30 %: a battery at this level or more was replaced.
BATTERY_REPLACED: Final = 50

LAST_UNLOCK_HOME_ASSISTANT: Final = "home_assistant"
