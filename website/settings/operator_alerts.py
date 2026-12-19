"""Operator alert settings are supplied only by the deployment environment."""

import os

# The ops channel: the shared ops bot mailbox that also receives Relay's ops
# alerts (never the owner's personal address).  Newsletter-sync alerts
# (``accounts.services.newsletter_sync_health``) and operational failure
# notices (``core.operator_alerts``) go only here.
OPS_ALERT_EMAIL = os.getenv("OPS_ALERT_EMAIL", "dev@dtcdev.click").strip()

# Relay sender id of ``DTC Alerts <alerts@dtcdev.click>`` on the site's Relay
# client (``dtc-website``).  The dev mailbox refuses the client's default
# ``hello@datatalks.club`` From, so every ops alert names this dedicated sender;
# customer mail keeps the client default.  An empty override falls back here.
OPS_ALERT_RELAY_SENDER_ID = os.getenv("OPS_ALERT_RELAY_SENDER_ID", "").strip() or "ops-alerts"

# Hourly large-payload mail canary (``core.mail_canary``).  Off everywhere
# unless the deployment turns it on; ``website.settings.production`` defaults
# it on.  An empty recipient means the ops mailbox above; the address only
# ever comes from here, never from a database row.
MAIL_CANARY_ENABLED = os.getenv("MAIL_CANARY_ENABLED", "").strip().lower() in {"1", "true", "yes"}
MAIL_CANARY_RECIPIENT = os.getenv("MAIL_CANARY_RECIPIENT", "").strip()
