from datetime import timedelta

DOMAIN = "mosvodokanal"

CONF_SOURCES = "sources"  # {contract: {meter serial: entity_id}}

UPDATE_INTERVAL = timedelta(hours=6)
RETRY_INTERVAL = timedelta(minutes=15)

SERVICE_SEND = "send_readings"
ATTR_DRY_RUN = "dry_run"
ATTR_NOTIFY = "notify"
ATTR_READINGS = "readings"
ATTR_ENTRY_ID = "config_entry_id"
ATTR_CONTRACT = "contract"

WATER_NAMES = {"hot": "hot water", "cold": "cold water"}
