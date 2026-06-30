import os
from dotenv import load_dotenv
import paths

# Load .env from config/ so env vars (tokens) are found no matter what working
# directory the app is launched from (e.g. Azure's startup command).
load_dotenv(paths.ENV_FILE)


def _int_env(name, default):
    """Read an integer env var, falling back to `default` if it's unset or not a
    valid integer — so a typo in an env value can't crash the app at startup."""
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        print(f"[config] {name}={raw!r} is not a valid integer; using default {default}.")
        return default


CLIENT_ID = os.getenv("CLIENT_ID")
TENANT_ID = os.getenv("TENANT_ID", "common").strip() or "common"
AUTHORITY = f"https://login.microsoftonline.com/{TENANT_ID}"
GRAPH_SCOPES = [
    "https://graph.microsoft.com/Mail.ReadWrite",
    "https://graph.microsoft.com/Mail.Send",
    "https://graph.microsoft.com/Files.ReadWrite"
]

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
APOLLO_API_KEY = os.getenv("APOLLO_API_KEY", "")
POLL_INTERVAL = _int_env("POLL_INTERVAL", 30)
MARKETING_FOLDER_PATH = os.getenv("MARKETING_FOLDER_PATH", "Marketing")
LINKEDIN_PROFILE_URL = os.getenv(
    "LINKEDIN_PROFILE_URL",
    "https://www.linkedin.com/in/muhammad-haris-2a805b24b/"
)

# Master switch for ALL LinkedIn behaviour: inbox scraping/polling, DM sending
# (campaign + reply), the attachment-triggered DM, and the LinkedIn UI tabs.
# Disabled by default so the project runs email-only. Nothing is deleted — set
# LINKEDIN_ENABLED=true (env) to turn the whole LinkedIn flow back on.
LINKEDIN_ENABLED = os.getenv("LINKEDIN_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

# ── Lead source ───────────────────────────────────────────────────────────
# The email-campaign lead source is now HubSpot (auto-syncs 500 contacts/day).
# Apify is kept in the code but disabled by default — set APIFY_ENABLED=true to
# switch back to the old Apify "Find & Enrich Leads" path.
HUBSPOT_TOKEN        = os.getenv("HUBSPOT_TOKEN", "")
HUBSPOT_SYNC_ENABLED = os.getenv("HUBSPOT_SYNC_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
HUBSPOT_DAILY_COUNT  = _int_env("HUBSPOT_DAILY_COUNT", 500)
APIFY_ENABLED        = os.getenv("APIFY_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

# ── Campaign send safety ──────────────────────────────────────────────────
# "Send Campaign to All" never sends more than this many emails in one run, so a
# single click can't blast the whole backlog past Gmail's daily quota (~500/day
# consumer, ~2000/day Workspace). Overflow is left untouched and goes out on the
# next run. A small delay between sends avoids bursting the Gmail API.
CAMPAIGN_MAX_PER_RUN       = _int_env("CAMPAIGN_MAX_PER_RUN", 500)
try:
    CAMPAIGN_SEND_DELAY_SECONDS = float(os.getenv("CAMPAIGN_SEND_DELAY_SECONDS", "1.0"))
except (TypeError, ValueError):
    CAMPAIGN_SEND_DELAY_SECONDS = 1.0

# How often the HubSpot sync may run (both the scheduler tick and the gate).
# 86400s = once per day. (Override with HUBSPOT_SYNC_INTERVAL_SECONDS env, e.g.
# 300 for 5-minute manual testing.)
HUBSPOT_SYNC_INTERVAL_SECONDS = _int_env("HUBSPOT_SYNC_INTERVAL_SECONDS", 86400)

# ── Email open tracking (HMAC tracking pixel) ───────────────────────────────
# Master switch. When false, outbound emails are sent exactly as before (plain
# text only, no pixel) and the Opens KPIs simply read zero.
EMAIL_TRACKING_ENABLED = os.getenv("EMAIL_TRACKING_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
# Public base URL the recipient's mail client uses to load the pixel, e.g.
# https://abc123.ngrok-free.app or your Azure host. If empty, falls back to the
# localhost dashboard bind — only opens from the SAME machine will register.
TRACKING_BASE_URL = os.getenv("TRACKING_BASE_URL", "").strip()
# Optional HMAC secret for signing pixel URLs. If empty, a random secret is
# generated once and persisted to data/tracking_secret (stable across restarts).
TRACKING_SECRET = os.getenv("TRACKING_SECRET", "").strip()

