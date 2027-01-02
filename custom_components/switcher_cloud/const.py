"""Constants for the Switcher Cloud integration."""
from homeassistant.const import Platform

DOMAIN = "switcher_cloud"
CONF_HTTP_REPORTS = "allow_http_reports"
CONF_TARIFF = "default_tariff_ils_per_kwh"

PLATFORMS: list[Platform] = [
    Platform.SWITCH,
    Platform.WATER_HEATER,
    Platform.SENSOR,
    Platform.COVER,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.CLIMATE,
    Platform.UPDATE,
    Platform.BUTTON,
]

CONF_ACCOUNT = "account"
CONF_PASSWORD = "password"

DEFAULT_SCAN_INTERVAL = 60  # seconds; vendor app polls every 5 s, we are gentler
CONF_DEVICE_EVENTS = "receive_device_events"
CONF_FIRMWARE_ALERTS = "firmware_alerts"
