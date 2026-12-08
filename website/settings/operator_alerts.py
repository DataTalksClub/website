"""Operator alert credentials are supplied only by the deployment environment."""

import os

OPERATOR_ALERT_TELEGRAM_BOT_TOKEN = os.getenv("OPERATOR_ALERT_TELEGRAM_BOT_TOKEN", "")
OPERATOR_ALERT_TELEGRAM_CHAT_ID = os.getenv("OPERATOR_ALERT_TELEGRAM_CHAT_ID", "")

# The ops channel: the shared ops bot mailbox that also receives Relay's ops
# alerts (never the owner's personal address).  Newsletter-sync alerts
# (``accounts.services.newsletter_sync_health``) go only here.
OPS_ALERT_EMAIL = os.getenv("OPS_ALERT_EMAIL", "dev@dtcdev.click").strip()

# Relay sender id of ``DTC Alerts <alerts@dtcdev.click>`` on the site's Relay
# client (``dtc-website``).  The dev mailbox refuses the client's default
# ``hello@datatalks.club`` From, so every ops alert names this dedicated sender;
# customer mail keeps the client default.  An empty override falls back here.
OPS_ALERT_RELAY_SENDER_ID = os.getenv("OPS_ALERT_RELAY_SENDER_ID", "").strip() or "ops-alerts"

# The daily newsletter reconciliation pushes the gaps it finds (owner
# go-ahead t4288u, 2026-12-07).  "0" makes it report counts and push nothing.
NEWSLETTER_RECONCILE_APPLY = os.getenv("NEWSLETTER_RECONCILE_APPLY", "1").strip() != "0"
