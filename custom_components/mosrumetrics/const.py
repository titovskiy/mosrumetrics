"""Константы интеграции mosrumetrics."""

DOMAIN = "mosrumetrics"

CONF_COOKIES = "session_cookies"
CONF_PLACE = "user_place_id"
CONF_MES_ACCOUNT = "mes_account"
CONF_MES_METER = "mes_meter"
CONF_METERS = "meters"

CONF_BINDINGS = "bindings"
CONF_CHANNELS = "channels"
CONF_TELEGRAM = "telegram_entity"
CONF_MOBILE = "mobile_entities"
CONF_DAY = "notify_day"
CONF_TIME = "notify_time"
CONF_FRACTIONAL = "fractional"
CONF_AUTO = "auto_submit"
CONF_INTERVAL = "update_interval"
CONF_MAX_WATER = "max_water_delta"
CONF_MAX_POWER = "max_electricity_delta"

DEFAULT_DAY = 20
DEFAULT_TIME = "10:00:00"
DEFAULT_MAX_WATER = 50
DEFAULT_MAX_POWER = 2000

WATER = "water"
ELECTRICITY = "electricity"

PREVIEW_TTL = 24 * 3600
STALE_SENSOR = 48 * 3600
UPDATE_MINUTES = 45
ED_REFRESH_SECONDS = 40 * 60

CALLBACK_PREFIX = "/mosrumetrics"
MOBILE_PREFIX = "MOSRUMETRICS_"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_MOBILE = "mobile"
COMMAND = "/mosru"
