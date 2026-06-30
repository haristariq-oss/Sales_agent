import os
import json
import logging
import random
import re
import time
import threading
import openai
from datetime import datetime, timedelta, timezone
from apify_client import ApifyClient
from config import OPENAI_API_KEY

# Follow-up cadence config. A contact gets at most MAX_TOTAL_EMAILS emails
# (1 initial campaign + MAX_TOTAL_EMAILS-1 follow-ups). Each follow-up is
# scheduled FOLLOWUP_MIN_DAYS..FOLLOWUP_MAX_DAYS days after the previous send.
# Both default to 3, so the gap is a fixed 3 days (no randomisation) unless
# overridden via env. The scheduler thread (approval_ui.py) ticks every
# FOLLOWUP_TICK_SECONDS and only acts on contacts whose next_followup_at is due.
FOLLOWUP_MIN_DAYS  = int(os.getenv("FOLLOWUP_MIN_DAYS", "3"))
FOLLOWUP_MAX_DAYS  = int(os.getenv("FOLLOWUP_MAX_DAYS", "3"))
MAX_TOTAL_EMAILS   = int(os.getenv("FOLLOWUP_MAX_TOTAL", "5"))
FOLLOWUP_TS_FMT    = "%Y-%m-%d %H:%M:%S"

# Set OpenAI API key
openai.api_key = OPENAI_API_KEY

# Anchor all data/state files to THIS file's directory so they're found no matter
# what working directory the app is launched from (e.g. Azure's startup.sh) —
# otherwise a wrong cwd reads an empty CRM and resets the HubSpot cursor.
import paths
import tracking
JSON_FILE = paths.data("Email_contacts.json")
MARKETING_JSON_FILE = paths.data("marketing_contacts.json")

# Reentrant lock guarding ALL read-modify-write sequences on Email_contacts.json.
# Multiple threads (main poll loop, follow-up scheduler, HubSpot sync, and the
# web server's per-request worker threads) mutate this single JSON file; without
# this they can clobber each other's writes. RLock so a function already holding
# it can safely call load_contacts()/save_contacts() (which also acquire it).
# Exported as CRM_LOCK so approval_ui's HTTP handlers share the SAME lock.
_CRM_LOCK = threading.RLock()
CRM_LOCK = _CRM_LOCK
# Separate lock for the LinkedIn/marketing CRM (marketing_contacts.json) so its
# read-modify-write sequences are safe + writes atomic, same as the email CRM.
_MARKETING_LOCK = threading.RLock()

# Paid Apollo-alternative actor on Apify. Returns validated work emails,
# personal emails, LinkedIn URLs, company info — all with structured fields
# (no truncated "..." like Google snippets). Override via APIFY_LEADS_ACTOR.
APIFY_ACTOR = os.getenv("APIFY_LEADS_ACTOR", "code_crafter/leads-finder")

log_formatter = logging.Formatter("%(asctime)s  %(levelname)s  [Apollo CRM] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

file_handler = logging.FileHandler(paths.logs("apollo_crm.log"), encoding="utf-8")
file_handler.setFormatter(log_formatter)
file_handler.setLevel(logging.INFO)

console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
console_handler.setLevel(logging.INFO)

log = logging.getLogger("apollo_crm")
log.setLevel(logging.INFO)
log.propagate = False
log.addHandler(file_handler)
log.addHandler(console_handler)


TARGET_TITLES = [
    "fleet manager",
    "owner operator",
    "safety manager",
    "compliance manager",
    "operations manager",
    "dispatcher",
    "transportation manager",
    "director of safety",
]

_USA_VARIANTS = {"united states", "us", "usa", "united states of america"}

def _is_usa(country: str) -> bool:
    return (country or "").strip().lower() in _USA_VARIANTS

def get_apify_api_token():
    """Retrieve Apify API token from env."""
    return os.getenv("APIFY_API_TOKEN", "")

def get_apollo_api_key():
    """Backwards-compatible alias used by the UI's `has_key` check.
    Now returns the Apify token (the active data source)."""
    return get_apify_api_token()


def _first(item: dict, *keys: str) -> str:
    """First non-empty string value among the given top-level keys."""
    for k in keys:
        v = item.get(k)
        if v is None:
            continue
        if isinstance(v, dict):
            continue
        s = str(v).strip()
        if s and s.lower() not in ("none", "null", "n/a"):
            return s
    return ""


def _nested(item: dict, parent: str, *keys: str) -> str:
    obj = item.get(parent)
    if not isinstance(obj, dict):
        return ""
    return _first(obj, *keys)


def _normalise_apify_record(item: dict) -> dict:
    """Map a leads-finder dataset record to our CRM contact schema.
    Robust to field-name variations across actor versions."""

    name = _first(item, "name", "full_name", "fullName", "contact_name")
    if not name:
        first = _first(item, "first_name", "firstName")
        last  = _first(item, "last_name", "lastName")
        name  = f"{first} {last}".strip()

    title = _first(item,
                   "title", "job_title", "jobTitle",
                   "contact_title", "headline", "position")

    email = _first(item,
                   "email", "work_email", "workEmail",
                   "business_email", "businessEmail",
                   "personal_email", "personalEmail",
                   "contact_email")

    company = _first(item,
                     "company", "company_name", "companyName",
                     "organization", "organization_name", "organizationName",
                     "employer")
    if not company:
        company = _nested(item, "organization", "name", "company_name")
    if not company:
        company = _nested(item, "company", "name")

    industry = _first(item, "industry", "company_industry", "companyIndustry")
    if not industry:
        industry = _nested(item, "organization", "industry") \
                   or _nested(item, "company", "industry")
    if not industry:
        industry = "Transportation/Trucking/Railroad"

    city = _first(item, "city", "contact_city", "location_city",
                  "person_city", "present_city")
    if not city:
        city = _nested(item, "location", "city") or _nested(item, "address", "city")

    country = _first(item, "country", "contact_country", "location_country", "person_country")
    if not country:
        country = _nested(item, "location", "country") or _nested(item, "address", "country")
    if not country:
        country = "United States"

    linkedin = _first(item,
                      "linkedin", "linkedin_url", "linkedinUrl",
                      "linkedinProfile", "linkedin_profile",
                      "contact_linkedin_url")
    if not linkedin:
        linkedin = _nested(item, "social", "linkedin")

    return {
        "name":     name,
        "title":    title,
        "email":    (email or "").strip(),
        "company":  company,
        "industry": industry or "Transportation/Trucking/Railroad",
        "city":     city,
        "country":  country or "United States",
        "linkedin": linkedin,
    }


def _run_apify_leads(fetch_count: int, keywords: list[str], roles: list[str]) -> list[dict]:
    """Call the leads-finder Apify actor once with the given filters.
    Returns the raw dataset items (callers normalise + filter)."""
    token = get_apify_api_token()
    if not token:
        log.error("APIFY_API_TOKEN is missing — cannot fetch leads")
        return []

    client = ApifyClient(token)

    run_input = {
        "fetch_count":        fetch_count,
        "file_name":          "USA Trucking Fleet Contacts",
        "contact_job_title":  roles,
        "contact_location":   ["united states"],
        # NOTE: these MUST be exact values from the leads-finder actor's allowed
        # industry list (LinkedIn-style taxonomy). A value not in that list (e.g.
        # a bare "transportation") makes Apify reject the whole input -> 0 leads.
        "company_industry":   [
            "transportation/trucking/railroad",
            "logistics & supply chain",
            "package/freight delivery",
            "warehousing",
        ],
        "company_keywords":   keywords,
        "email_status":       ["validated"],
    }

    log.info(f"Calling Apify actor {APIFY_ACTOR} — fetch_count={fetch_count}, "
             f"{len(keywords)} keyword(s), {len(roles)} role(s)")

    try:
        run = client.actor(APIFY_ACTOR).call(run_input=run_input)
    except Exception as e:
        log.error(f"Apify actor call failed: {e}")
        return []

    dataset_id = run.get("defaultDatasetId")
    if not dataset_id:
        log.error("Apify run did not return a dataset id")
        return []

    log.info(f"Apify actor finished. Reading dataset {dataset_id} …")
    items = list(client.dataset(dataset_id).iterate_items())
    log.info(f"Dataset contains {len(items)} raw lead records")
    return items

def load_contacts() -> list[dict]:
    """Load contacts from the CRM JSON file (thread-safe)."""
    with _CRM_LOCK:
        if os.path.exists(JSON_FILE):
            try:
                with open(JSON_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                log.error(f"Error loading {JSON_FILE}: {e}")
        return []

def save_contacts(contacts: list[dict]) -> bool:
    """Save contacts ATOMICALLY (write temp file, then os.replace) under the CRM
    lock. The atomic rename means a crash/kill mid-write can never truncate or
    corrupt the live file — readers always see either the old or the new version,
    never a half-written one. Returns True on success, False if the write failed
    (so callers can avoid clearing state they haven't actually persisted)."""
    with _CRM_LOCK:
        try:
            tmp = f"{JSON_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(contacts, f, indent=2, ensure_ascii=False)
            os.replace(tmp, JSON_FILE)   # atomic on Windows + POSIX
            log.info(f"Saved {len(contacts)} contacts to {JSON_FILE}")
            return True
        except Exception as e:
            log.error(f"Error saving to {JSON_FILE}: {e}")
            return False


CAMPAIGN_SENT_FILE = paths.data("campaign_sent_emails.log")

def _load_campaign_sent() -> set:
    """Emails that already received the initial campaign — an idempotency guard so
    a crash or a failed status-save can never re-send the same campaign email
    (campaign sends otherwise lack the idempotency key that replies have)."""
    try:
        if os.path.exists(CAMPAIGN_SENT_FILE):
            with open(CAMPAIGN_SENT_FILE, encoding="utf-8") as f:
                return {ln.strip().lower() for ln in f if ln.strip()}
    except Exception as e:
        log.error(f"Error loading {CAMPAIGN_SENT_FILE}: {e}")
    return set()

def _record_campaign_sent(email: str) -> None:
    """Append-only record that `email` got the campaign (O(1), crash-safe — the
    line is on disk the instant the send succeeds, before the batched CRM save)."""
    e = (email or "").strip().lower()
    if not e:
        return
    try:
        with _CRM_LOCK:
            with open(CAMPAIGN_SENT_FILE, "a", encoding="utf-8") as f:
                f.write(e + "\n")
    except Exception as ex:
        log.error(f"Error recording campaign-sent {email}: {ex}")


def _unrecord_campaign_sent(email: str) -> None:
    """Remove `email` from the campaign-sent idempotency log so it can be
    campaigned again (e.g. when an operator clicks "Restore Lead"). Rewrites the
    log deduped + atomically under the lock. Without this, a restored lead would
    be silently dropped from "Send Campaign to All"."""
    e = (email or "").strip().lower()
    if not e:
        return
    with _CRM_LOCK:
        try:
            if not os.path.exists(CAMPAIGN_SENT_FILE):
                return
            kept, seen = [], set()
            with open(CAMPAIGN_SENT_FILE, encoding="utf-8") as f:
                for ln in f:
                    v = ln.strip().lower()
                    if not v or v == e or v in seen:
                        continue
                    seen.add(v)
                    kept.append(v)
            tmp = f"{CAMPAIGN_SENT_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(x + "\n" for x in kept))
            os.replace(tmp, CAMPAIGN_SENT_FILE)
        except Exception as ex:
            log.error(f"Error unrecording campaign-sent {email}: {ex}")


def load_marketing_contacts() -> list[dict]:
    """Load Marketing-Agent-specific contacts from a separate JSON file."""
    with _MARKETING_LOCK:
        if os.path.exists(MARKETING_JSON_FILE):
            try:
                with open(MARKETING_JSON_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                log.error(f"Error loading {MARKETING_JSON_FILE}: {e}")
        return []


def save_marketing_contacts(contacts: list[dict]) -> bool:
    """Save Marketing-Agent contacts ATOMICALLY (temp file + os.replace) under the
    marketing lock, so a crash mid-write can't corrupt the file. Returns success."""
    with _MARKETING_LOCK:
        try:
            tmp = f"{MARKETING_JSON_FILE}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(contacts, f, indent=2, ensure_ascii=False)
            os.replace(tmp, MARKETING_JSON_FILE)
            log.info(f"Saved {len(contacts)} marketing contacts to {MARKETING_JSON_FILE}")
            return True
        except Exception as e:
            log.error(f"Error saving to {MARKETING_JSON_FILE}: {e}")
            return False


def get_sent_campaign_emails() -> dict[str, dict]:
    """Return mapping of {lowercased_email: contact} for every Apollo CRM contact
    whose status is 'Sent' or 'Replied'. The Pipeline uses this to recognise
    inbound mail as a campaign reply (Sent → first reply, Replied → follow-up)."""
    contacts = load_contacts()
    return {
        c["email"].lower(): c
        for c in contacts
        if c.get("status") in ("Sent", "Replied") and c.get("email")
    }


def _normalize_linkedin_url(url: str) -> str:
    """LinkedIn profile URLs come in a few flavours (with/without trailing slash,
    http vs https, www vs no-www). Normalise to a single canonical form so the
    DM Pipeline filter matches reliably."""
    s = (url or "").strip().lower().rstrip("/")
    s = s.replace("http://", "https://")
    s = s.replace("https://linkedin.com/", "https://www.linkedin.com/")
    return s


def get_sent_dm_recipients() -> dict[str, dict]:
    """Mirror of get_sent_campaign_emails() but for LinkedIn. Returns
    {normalized_linkedin_url: contact} for every marketing_contacts.json entry
    we've DM'd ('Sent' or 'Replied' status).  Used by the LinkedIn Pipeline
    filter to recognise incoming DMs as campaign replies."""
    contacts = load_marketing_contacts()
    out = {}
    for c in contacts:
        url = c.get("linkedin")
        if not url:
            continue
        if c.get("status") not in ("Sent", "Replied"):
            continue
        out[_normalize_linkedin_url(url)] = c
    return out


def _name_key(name: str) -> str:
    """Normalise a person name for fuzzy matching: lowercase, strip degree
    suffixes like ', PharmD' or ', MBA', collapse whitespace.  LinkedIn often
    shows the same person as 'Jane Smith' vs 'Jane Smith, PharmD' vs
    'Jane Smith, MBA' — we treat all three as the same person."""
    s = (name or "").lower().strip()
    # Drop everything after the first comma (degrees, certifications, titles)
    if "," in s:
        s = s.split(",", 1)[0].strip()
    # Collapse whitespace
    s = " ".join(s.split())
    return s


def match_marketing_contact(profile_url: str = "", name: str = "") -> dict | None:
    """Find a contact in marketing_contacts.json matching the given LinkedIn
    profile URL OR display name. Used by the LinkedIn Pipeline because the
    URL LinkedIn shows in messaging is the URN form (e.g. /in/ACoAA...)
    while our stored URL is the vanity form (/in/muhammad-haris-2a805b24b/).
    The URLs don't string-match, so we fall back to name matching when needed.

    Returns the first matched contact (must have status in Sent/Replied) or
    None. Caller is responsible for any further filtering."""
    contacts = load_marketing_contacts()
    url_needle = _normalize_linkedin_url(profile_url) if profile_url else ""
    name_needle = _name_key(name)

    for c in contacts:
        if c.get("status") not in ("Sent", "Replied"):
            continue
        if url_needle and _normalize_linkedin_url(c.get("linkedin") or "") == url_needle:
            return c

    # No URL match — fall back to name (case + degree-suffix insensitive)
    if name_needle:
        for c in contacts:
            if c.get("status") not in ("Sent", "Replied"):
                continue
            if _name_key(c.get("name") or "") == name_needle:
                return c

    return None


def mark_marketing_contact_replied(linkedin_url: str) -> dict | None:
    """When an inbound LinkedIn DM matches a sent-campaign contact, flip their
    status to 'Replied'. Returns the matched contact so the caller can pull
    the original DM (stored in c['draft']) for the approval card. Idempotent."""
    with _MARKETING_LOCK:
        contacts = load_marketing_contacts()
        needle = _normalize_linkedin_url(linkedin_url)
        matched = None
        for c in contacts:
            if _normalize_linkedin_url(c.get("linkedin") or "") != needle:
                continue
            if c.get("status") not in ("Sent", "Replied"):
                continue
            matched = c
            c["status"] = "Replied"
            c["replied_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            break
        if matched:
            save_marketing_contacts(contacts)
            log.info(f"Marketing contact {linkedin_url} marked as Replied")
    return matched


def mark_contact_replied(email: str) -> dict | None:
    """When an inbound email matches a sent-campaign contact, flip their status
    to 'Replied' so the Apollo CRM tab shows who's responded. Returns the
    matched contact (post-update) so the caller can pull the original campaign
    subject/body for context. Idempotent: a contact already in 'Replied' is
    just touched with a fresh timestamp."""
    with _CRM_LOCK:
        contacts = load_contacts()
        needle = (email or "").lower()
        matched = None
        for c in contacts:
            if c.get("email", "").lower() != needle:
                continue
            if c.get("status") not in ("Sent", "Replied"):
                continue
            matched = c
            c["status"] = "Replied"
            c["replied_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            break
        if matched:
            save_contacts(contacts)
            log.info(f"Contact {email} marked as Replied")
    return matched

def fetch_apollo_leads(fetch_count: int = 100, keyword: str = "trucking", roles: list[str] = None) -> str:
    """
    Fetch leads via the Apify leads-finder actor and merge into Email_contacts.json.
    (Name kept for backwards-compatibility with the UI; data source is Apify, not Apollo.)

    DISABLED by default — the active lead source is now HubSpot (see
    sync_hubspot_contacts). Set APIFY_ENABLED=true to switch back to Apify.
    """
    from config import APIFY_ENABLED
    if not APIFY_ENABLED:
        return ("Apify lead fetching is disabled — the lead source is now HubSpot "
                "(auto-syncs daily). Set APIFY_ENABLED=true to re-enable Apify.")
    if not get_apify_api_token():
        return "APIFY_API_TOKEN is missing. Please add it to your .env file or configuration."

    try:
        fetch_count = int(fetch_count)
    except (TypeError, ValueError):
        fetch_count = 100
    if fetch_count < 1:
        fetch_count = 1

    if not keyword:
        keyword = "trucking"
    if not roles:
        roles = TARGET_TITLES

    if isinstance(keyword, list):
        keywords = [str(k).strip() for k in keyword if str(k).strip()]
    else:
        keywords = [k.strip() for k in str(keyword).split(",") if k.strip()]
    if not keywords:
        keywords = ["trucking"]

    raw = _run_apify_leads(fetch_count=fetch_count, keywords=keywords, roles=roles)
    if not raw:
        return "No leads returned by Apify for these filters."

    # Normalise → require email → USA filter
    enriched_contacts = []
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for item in raw:
        row = _normalise_apify_record(item)
        if not row["email"]:
            continue
        # Drop "..." truncated company names just in case.
        company = row["company"] or ""
        if company.endswith("...") or company.startswith("..."):
            continue
        enriched_contacts.append({
            "id":         row["email"],
            "name":       row["name"],
            "title":      row["title"],
            "email":      row["email"],
            "company":    row["company"],
            "industry":   row["industry"],
            "city":       row["city"],
            "country":    row["country"],
            "linkedin":   row["linkedin"],
            "fetched_at": ts,
            "status":     "Lead Fetched",
            "subject":    None,
            "draft":      None,
        })

    before_filter = len(enriched_contacts)
    enriched_contacts = [c for c in enriched_contacts if _is_usa(c.get("country", ""))]
    log.info(f"USA filter: kept {len(enriched_contacts)}/{before_filter} enriched contacts")

    # Merge into existing Email_contacts.json, preserving any draft/sent state.
    # Under the CRM lock so this read-modify-save can't clobber a concurrent
    # writer (follow-up scheduler / web handler / HubSpot sync).
    added_count = 0
    updated_count = 0
    with _CRM_LOCK:
        existing = load_contacts()
        existing_by_email = {c["email"]: c for c in existing}

        for c in enriched_contacts:
            email = c["email"]
            if email in existing_by_email:
                existing_c = existing_by_email[email]
                existing_c.update({
                    "name":     c["name"],
                    "title":    c["title"],
                    "company":  c["company"],
                    "industry": c["industry"],
                    "city":     c["city"],
                    "country":  c["country"],
                    "linkedin": c["linkedin"],
                })
                updated_count += 1
            else:
                existing.append(c)
                added_count += 1

        save_contacts(existing)
    log.info(f"Fetch complete — added {added_count} new, updated {updated_count} existing.")
    return (f"Fetched {added_count + updated_count} leads ({added_count} new, "
            f"{updated_count} updated). Review the preview and click Send to dispatch campaigns.")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_ts(dt: datetime) -> str:
    return dt.strftime(FOLLOWUP_TS_FMT)


def _parse_ts(s: str) -> datetime | None:
    """Parse a stored timestamp back into a UTC-aware datetime. Returns None on
    empty/invalid input so callers can fall back to a sensible default."""
    if not s:
        return None
    try:
        dt = datetime.strptime(s, FOLLOWUP_TS_FMT)
        return dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _compute_next_followup_at(base: datetime | None = None) -> str:
    """Return a timestamp 3–5 days (configurable) after `base` (default now).
    Randomised within the window so the cadence doesn't look automated."""
    base = base or _now_utc()
    lo, hi = FOLLOWUP_MIN_DAYS, FOLLOWUP_MAX_DAYS
    if lo > hi:
        lo, hi = hi, lo
    delta_seconds = random.randint(lo * 86400, max(hi * 86400, lo * 86400))
    return _fmt_ts(base + timedelta(seconds=delta_seconds))


def _init_followup_state(contact: dict, sent_subject: str, sent_body: str) -> None:
    """Mark a contact as having received its first campaign email and schedule
    the next follow-up. Mutates the dict in place. Caller is responsible for
    persisting (save_contacts)."""
    now = _now_utc()
    contact["status"]           = "Sent"
    contact["subject"]          = sent_subject
    contact["draft"]            = sent_body
    contact["followup_count"]   = 1
    contact["last_sent_at"]     = _fmt_ts(now)
    contact["next_followup_at"] = _compute_next_followup_at(now)


_FOLLOWUP_SYSTEM_PROMPT = """You are a polished B2B sales rep at DriverBook (an
AI-powered fleet management, DOT compliance, and driver-safety platform for
commercial trucking fleets) writing a short, courteous follow-up email after a
prior outreach went without a reply. The recipient has NOT responded to the
previous email(s).

Rules — non-negotiable:
1. Output STRICT JSON with exactly two keys: "subject" and "body". No markdown
   fences, no commentary.
2. Keep the subject natural; you may use the same subject as the original or a
   gentle variation. The caller will prepend "Re:" if needed — do not add it.
3. Body: 60–120 words. Warm, professional, low-pressure. Briefly reference the
   prior outreach (e.g. "circling back on my note from last week") and restate
   the value in one sentence, then end with a soft call-to-action (a quick
   chat / brief reply).
4. Tone scales with attempt number:
   - Attempt 2: gentle bump, assume inbox was busy.
   - Attempt 3: still friendly, offer to share a one-pager or specific case.
   - Attempt 4: shorter, acknowledge they may not be the right person and ask
     who is.
   - Attempt 5: brief "final note" — polite close, leave the door open, no
     guilt. Do not be pushy.
5. NEVER use bracketed placeholders. NEVER invent metrics, customer names, or
   guarantees. Always sign off with "DriverBook Team" (no title line, no brackets).
6. Address the recipient by first name when available.
"""


def generate_followup_draft(email: str, followup_number: int) -> dict:
    """Generate the Nth follow-up email for a contact. followup_number is the
    1-indexed position in the follow-up sequence (2 = first follow-up after the
    original campaign, …, 5 = final follow-up). Returns {"subject", "body"} on
    success or {"error": ...}."""
    contacts = load_contacts()
    contact = next((c for c in contacts if c["email"] == email), None)
    if not contact:
        return {"error": f"Lead {email} not found"}

    original_subject = contact.get("subject") or "Following up"
    original_body    = contact.get("draft") or ""
    first_name       = (contact.get("name") or "").split(" ")[0] or "there"

    user_prompt = f"""
This is follow-up attempt #{followup_number} of {MAX_TOTAL_EMAILS} total emails
in the sequence (attempt #1 was the original outreach).

Recipient profile:
  Name:     {contact.get('name', '')}
  First:    {first_name}
  Title:    {contact.get('title', '')}
  Company:  {_safe_company(contact.get('company'))}
  Industry: {contact.get('industry', '')}
  Location: {contact.get('city', '')}, {contact.get('country', '')}

Original email we sent (no reply received):
  Subject: {original_subject}
  Body:
{original_body.strip()}

Draft follow-up attempt #{followup_number} now. Output strict JSON
{{"subject": "...", "body": "..."}}.
"""

    try:
        response = openai.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": _FOLLOWUP_SYSTEM_PROMPT},
                {"role": "user",   "content": user_prompt},
            ],
            temperature=0.6,
            max_tokens=500,
        )
        content = response.choices[0].message.content.strip()
        if content.lower().startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        data = json.loads(content.strip())
        subject = (data.get("subject") or original_subject).strip()
        body    = (data.get("body") or "").strip()
        if not body:
            return {"error": "Empty follow-up body from model"}
        return {"subject": subject, "body": body}
    except Exception as e:
        log.error(f"Follow-up draft error for {email} (#{followup_number}): {e}")
        return {"error": str(e)}


def _is_followup_due(contact: dict, now: datetime) -> bool:
    """A contact is eligible for a follow-up send right now iff:
       - status == 'Sent' (not Replied / Discarded / Lead Fetched)
       - has a valid email
       - followup_count < MAX_TOTAL_EMAILS  (cap the sequence)
       - next_followup_at parses and is <= now
    """
    if contact.get("status") != "Sent":
        return False
    if not contact.get("email"):
        return False
    count = int(contact.get("followup_count") or 0)
    if count <= 0:
        # Legacy contact from before follow-ups existed. Treat as having
        # received the original email and schedule the first follow-up from
        # its sent_at (or, failing that, now).
        return False
    if count >= MAX_TOTAL_EMAILS:
        return False
    due = _parse_ts(contact.get("next_followup_at"))
    if not due:
        return False
    return due <= now


def _backfill_legacy_followup_state(contacts: list[dict]) -> bool:
    """Older 'Sent' rows pre-date the follow-up fields. Initialise them so the
    scheduler can pick them up. Returns True if anything changed (caller saves)."""
    changed = False
    for c in contacts:
        if c.get("status") != "Sent":
            continue
        if int(c.get("followup_count") or 0) > 0:
            continue
        # Base the next follow-up on whenever the original was sent (if we
        # know) so we don't accidentally re-hit someone we just emailed.
        base = _parse_ts(c.get("sent_at")) or _parse_ts(c.get("last_sent_at")) or _now_utc()
        c["followup_count"]   = 1
        c["last_sent_at"]     = c.get("last_sent_at") or _fmt_ts(base)
        c["next_followup_at"] = _compute_next_followup_at(base)
        changed = True
    return changed


def process_due_followups(on_log=None) -> dict:
    """One scheduler tick. Scans Email_contacts.json, sends a follow-up to
    every contact whose next_followup_at is due, then re-schedules (or stops
    at MAX_TOTAL_EMAILS). Idempotent and safe to call repeatedly.

    Returns a small summary dict for logging/observability."""
    from gmail import Gmail

    def emit(msg, level="info"):
        log.info(msg)
        if on_log:
            on_log({"msg": msg, "level": level})

    contacts = load_contacts()
    if _backfill_legacy_followup_state(contacts):
        save_contacts(contacts)
        # Reload to pick up the persisted state cleanly.
        contacts = load_contacts()

    now = _now_utc()
    due = [c for c in contacts if _is_followup_due(c, now)]
    if not due:
        return {"checked": len(contacts), "due": 0, "sent": 0, "failed": 0}

    emit(f"Follow-up scheduler: {len(due)} contact(s) due.")
    try:
        graph_client = Gmail()
    except Exception as e:
        emit(f"Follow-up scheduler: failed to init Gmail: {e}", "error")
        return {"checked": len(contacts), "due": len(due), "sent": 0, "failed": len(due), "error": str(e)}

    sent_count = 0
    fail_count = 0

    for contact in due:
        email = contact["email"]
        # 'followup_count' currently counts emails already sent. The NEXT send
        # will be attempt N+1 in the sequence (where attempt 1 = original).
        next_attempt = int(contact.get("followup_count") or 1) + 1

        emit(f"  → drafting follow-up #{next_attempt} for {email}")
        draft = generate_followup_draft(email, next_attempt)
        if "error" in draft:
            emit(f"  ✗ draft failed for {email}: {draft['error']}", "error")
            fail_count += 1
            continue

        # Thread visually with the original subject — Outlook clients group
        # by normalised subject so "Re: <orig>" lands in the same thread.
        orig_subject = contact.get("subject") or draft["subject"]
        subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
        body    = draft["body"]

        try:
            ok = tracking.tracked_send(
                graph_client, email, subject, body,
                contact_id=email, name=contact.get("name"), kind="followup",
            )
        except Exception as e:
            emit(f"  ✗ send raised for {email}: {e}", "error")
            ok = False

        # Re-load + bookkeeping under the CRM lock so concurrent writers (the
        # poll loop / sync / web handlers) can't clobber this update. The email
        # send above happens OUTSIDE the lock so we never hold it during network
        # I/O. If status flipped to Replied meanwhile, abort this bookkeeping.
        with _CRM_LOCK:
            fresh = load_contacts()
            ref = next((c for c in fresh if c["email"] == email), None)
            if not ref:
                continue
            if ref.get("status") == "Replied":
                emit(f"  · {email} replied mid-send, skipping bookkeeping.", "info")
                continue

            if ok:
                sent_count += 1
                now2 = _now_utc()
                ref["followup_count"] = next_attempt
                ref["last_sent_at"]   = _fmt_ts(now2)
                if next_attempt >= MAX_TOTAL_EMAILS:
                    ref["next_followup_at"] = None   # sequence complete
                    emit(f"  ✓ sent final follow-up (#{next_attempt}) to {email}; sequence complete.", "ok")
                else:
                    ref["next_followup_at"] = _compute_next_followup_at(now2)
                    emit(
                        f"  ✓ sent follow-up #{next_attempt} to {email}; "
                        f"next at {ref['next_followup_at']}.",
                        "ok",
                    )
                # Append a small audit trail so the CRM tab can show history later.
                history = ref.get("followup_history") or []
                history.append({
                    "attempt":  next_attempt,
                    "sent_at":  _fmt_ts(now2),
                    "subject":  subject,
                })
                ref["followup_history"] = history
                save_contacts(fresh)
            else:
                fail_count += 1
                # Push the retry out by one min-window so we don't hammer a
                # transient Graph failure every tick.
                ref["next_followup_at"] = _compute_next_followup_at(_now_utc())
                save_contacts(fresh)
                emit(f"  ✗ Gmail send failed for {email}; will retry on next cycle.", "error")

    return {"checked": len(contacts), "due": len(due), "sent": sent_count, "failed": fail_count}


def _clean_field(s) -> str:
    """Strip a value and treat null-like text ('null'/'none'/'NULL'…) as empty,
    so we never merge 'Dear NULL,' into an email."""
    s = (str(s).strip() if s is not None else "")
    return "" if s.lower() in ("null", "none", "n/a", "na") else s


# Company values that must NEVER appear in an outbound email — they would reveal
# the lead source (or read as a placeholder). Treated as "no company" so the
# merge / AI falls back to a neutral phrase like "your company".
_BLOCKED_COMPANY_VALUES = {"hubspot", "hub spot", "apollo", "apollo.io", "apify"}

def _safe_company(value) -> str:
    """Clean a company value for OUTBOUND use, blanking lead-source names so the
    email never mentions where the lead came from (e.g. a HubSpot sample contact
    whose company is literally 'HubSpot')."""
    c = _clean_field(value)
    low = c.lower()
    if low in _BLOCKED_COMPANY_VALUES or "hubspot" in low or "hub spot" in low:
        return ""
    return c


def _merge_template(text: str, contact: dict) -> str:
    """Fill the per-recipient merge tokens in a campaign template. Uses the
    contact's real name/company when present, or a neutral fallback so the
    sentence still reads correctly (never a literal token or 'NULL').

    Robust to token variants: matching is case-insensitive and tolerant of
    spaces/hyphens/synonyms (so {First_Name}, {first name}, {company_name} all
    work). Any leftover unknown token (e.g. {last_name} the AI invented) is
    removed — with one adjacent space — so a raw {token} can never reach a
    recipient. Correctly-formatted templates are unaffected.
    """
    full = _clean_field(contact.get("name"))
    parts = full.split()
    first = parts[0] if parts else ""
    last = parts[-1] if len(parts) > 1 else ""
    company = _safe_company(contact.get("company"))

    TOKEN = r"\{[^{}\n]{1,40}\}"

    def _fill(m):
        key = re.sub(r"[\s\-]+", "_", m.group(1).strip().lower())
        if key in ("first_name", "firstname", "fname"):
            return first or "there"
        if key in ("name", "full_name", "fullname"):
            return full or "there"
        if key in ("last_name", "lastname", "lname"):
            return last
        if key in ("company", "company_name", "companyname", "organization", "organisation"):
            return company or "your company"
        return m.group(0)  # unknown — leave it for the cleanup pass to drop

    out = re.sub(r"\{([^{}\n]{1,40})\}", _fill, str(text or ""))
    # Drop any leftover (unrecognised) token, plus a single adjacent space, so
    # no raw {token} is ever sent. Known tokens were already filled above.
    out = re.sub(r" ?" + TOKEN, "", out)
    # A recognised token can resolve to "" (e.g. {last_name} for a one-word name),
    # leaving a stray space — "Dear Cher ,". Collapse runs of spaces/tabs and drop
    # a space before punctuation. Uses [ \t] (NOT \s) so newlines/paragraph breaks
    # are preserved exactly.
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+([,.!?;:])", r"\1", out)
    return out


CAMPAIGN_TEMPLATE_RULES = """
Write ONE reusable cold-outreach email TEMPLATE that will be sent to many
different recipients. The body must be IDENTICAL for everyone except for two
merge tokens that get filled in per recipient:
  {first_name}  -> the recipient's first name
  {company}     -> the recipient's company

Rules:
1. Use the EXACT tokens {first_name} and {company} where personalization belongs.
   Open the email with a greeting using {first_name} (e.g. "Hi {first_name},").
2. Do NOT use any square-bracket placeholders like [Name] or [Company]. Only the
   two curly-brace tokens above are allowed.
3. Everything other than those tokens stays the same for every recipient.
4. Return STRICT JSON with exactly two keys: "subject" and "body". No markdown.
5. Sign off as "DriverBook Team".
"""


def generate_campaign_template() -> dict:
    """Generate ONE reusable campaign template (subject + body with
    {first_name}/{company} merge tokens) for the editable Campaign Preview.
    Returns {"subject","body"} on success or {"error": ...}."""
    system_prompt = f"{get_apollo_system_prompt()}\n{CAMPAIGN_TEMPLATE_RULES}"
    user_prompt = ('Write the reusable DriverBook outreach template now. Use the '
                   '{first_name} and {company} tokens. Output STRICT JSON '
                   '{"subject": "...", "body": "..."}.')
    try:
        response = openai.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
            max_tokens=800,
        )
        content = response.choices[0].message.content.strip()
        if content.lower().startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        data = json.loads(content.strip())
        subject = (data.get("subject") or "Streamline your fleet operations with DriverBook").strip()
        body = (data.get("body") or "").strip()
        if not body:
            return {"error": "Empty template body from model"}
        return {"subject": subject, "body": body}
    except Exception as e:
        log.error(f"Error generating campaign template: {e}")
        return {"error": f"Failed to generate template: {str(e)}"}


def count_unsent_leads() -> int:
    """How many leads would receive the campaign (not Sent/Replied/Discarded)."""
    return sum(
        1 for c in load_contacts()
        if c.get("status") not in ("Sent", "Discarded", "Replied") and c.get("email")
    )


def send_campaign_to_all(on_log=None, subject_template=None, body_template=None) -> dict:
    """Send ONE campaign message to every unsent lead.

    If subject_template/body_template are provided (the edited Campaign Preview),
    the SAME content is sent to everyone with only the {first_name}/{company}
    merge tokens filled per recipient. Otherwise falls back to a per-contact
    AI-generated draft (legacy path). Streams progress via on_log.
    """
    from gmail import Gmail

    def emit(msg, level="info"):
        log.info(msg)
        if on_log:
            on_log({"msg": msg, "level": level})

    use_template = bool((subject_template or "").strip() and (body_template or "").strip())

    from config import CAMPAIGN_MAX_PER_RUN, CAMPAIGN_SEND_DELAY_SECONDS

    contacts = load_contacts()
    # Idempotency guard: emails already campaigned (recorded the instant each send
    # succeeded) are skipped even if their CRM status didn't persist — so a crash
    # or a failed status-save can never re-send the same campaign email.
    already_sent = _load_campaign_sent()
    # Never re-cold-email someone who already replied (would re-spam them and
    # reset their CRM/follow-up state). "Sent" and "Discarded" are skipped too.
    targets = [
        c for c in contacts
        if c.get("status") not in ("Sent", "Discarded", "Replied")
        and c.get("email")
        and (c.get("email") or "").strip().lower() not in already_sent
    ]
    eligible = len(targets)

    if eligible == 0:
        emit("No leads to send — all contacts are already sent, replied, or discarded.", "info")
        return {"total": 0, "sent": 0, "failed": 0, "deferred": 0, "eligible": 0}

    # Daily-cap guard: never blast more than CAMPAIGN_MAX_PER_RUN emails in one
    # run, so we stay under Gmail's daily send quota and avoid spam throttling.
    # Any overflow is left untouched and goes out on the next run/click.
    deferred = max(0, eligible - CAMPAIGN_MAX_PER_RUN)
    targets = targets[:CAMPAIGN_MAX_PER_RUN]
    total = len(targets)

    if deferred:
        emit(f"Starting campaign send for {total} lead(s) — capped at "
             f"{CAMPAIGN_MAX_PER_RUN}/run; {deferred} will be sent on the next run.")
    else:
        emit(f"Starting campaign send for {total} lead(s)…")

    try:
        graph_client = Gmail()
    except Exception as e:
        emit(f"Failed to initialise Gmail: {e}", "error")
        return {"error": str(e)}

    sent_count = 0
    fail_count = 0

    # Persist the "Sent" + follow-up bookkeeping in BATCHES rather than reloading
    # and rewriting the whole CRM file once per recipient (which is O(n²) at a
    # large CRM size). Each flush re-loads fresh and skips anyone who replied
    # mid-campaign, preserving the no-reclobber safety.
    SEND_BATCH = 20
    pending = {}   # email -> (subject, body) awaiting persistence

    def _flush_sent():
        if not pending:
            return
        with _CRM_LOCK:
            fresh = load_contacts()
            by_email = {c.get("email"): c for c in fresh}
            for em, (subj, bod) in pending.items():
                ref = by_email.get(em)
                if ref and ref.get("status") != "Replied":
                    _init_followup_state(ref, subj, bod)
            ok = save_contacts(fresh)
        # Only clear the queue if the status actually persisted; otherwise keep it
        # and the next flush retries (no silently-lost "Sent" bookkeeping). The
        # campaign_sent log already prevents any duplicate SEND regardless.
        if ok:
            pending.clear()

    for i, lead in enumerate(targets):
        email = lead["email"]

        # Throttle between sends (skip before the first) to avoid bursting the
        # Gmail API and tripping rate limits. 0 disables the delay.
        if i > 0 and CAMPAIGN_SEND_DELAY_SECONDS > 0:
            time.sleep(CAMPAIGN_SEND_DELAY_SECONDS)

        if use_template:
            # Same content for everyone; only the name/company tokens differ.
            subject = _merge_template(subject_template, lead)
            body = _merge_template(body_template, lead)
        else:
            # Legacy: a uniquely AI-generated draft per contact.
            subject = (lead.get("subject") or "").strip()
            body = (lead.get("draft") or "").strip()
            if not (subject and body):
                emit(f"[{i+1}/{total}] Generating draft for {email}…")
                res = generate_campaign_draft(email)
                if "error" in res:
                    emit(f"[{i+1}/{total}] Draft failed for {email}: {res['error']}", "error")
                    fail_count += 1
                    continue
                subject = res.get("subject")
                body = res.get("body") or res.get("draft")

        if not subject or not body:
            emit(f"[{i+1}/{total}] Empty draft for {email}", "error")
            fail_count += 1
            continue

        emit(f'[{i+1}/{total}] Sending to {email} — "{subject[:55]}"…')
        try:
            success = tracking.tracked_send(
                graph_client, email, subject, body,
                contact_id=email, name=lead.get("name"), kind="campaign",
            )
            if success:
                # Record the idempotency key IMMEDIATELY (before the batched CRM
                # save) so a crash/save-failure can never re-send this contact.
                _record_campaign_sent(email)
                # Queue the bookkeeping; flushed to disk in batches below.
                pending[email] = (subject, body)
                emit(f"[{i+1}/{total}] Sent OK → {email}", "ok")
                sent_count += 1
                if len(pending) >= SEND_BATCH:
                    _flush_sent()
            else:
                emit(f"[{i+1}/{total}] Gmail returned failure for {email}", "error")
                fail_count += 1
        except Exception as e:
            emit(f"[{i+1}/{total}] Exception for {email}: {e}", "error")
            fail_count += 1

    _flush_sent()   # persist the final partial batch

    tail = f", Deferred: {deferred} (will send next run)" if deferred else ""
    emit(f"Campaign complete — Sent: {sent_count}, Failed: {fail_count}{tail}", "ok")
    return {"total": total, "sent": sent_count, "failed": fail_count,
            "deferred": deferred, "eligible": eligible}


def fetch_linkedin_contacts(fetch_count: int = 10, keyword: str = "trucking", roles: list[str] = None) -> list[dict]:
    """
    Fetch leads via Apify for the Marketing Agent and save to marketing_contacts.json
    (kept separate from the Apollo CRM Email_contacts.json).
    Returns contacts that have a LinkedIn profile URL.
    """
    if not get_apify_api_token():
        log.error("APIFY_API_TOKEN missing — cannot fetch LinkedIn contacts")
        return []

    try:
        fetch_count = int(fetch_count)
    except (TypeError, ValueError):
        fetch_count = 10
    if fetch_count < 1:
        fetch_count = 1

    if not keyword:
        keyword = "trucking"
    if not roles:
        roles = TARGET_TITLES

    if isinstance(keyword, list):
        keywords = [str(k).strip() for k in keyword if str(k).strip()]
    else:
        keywords = [k.strip() for k in str(keyword).split(",") if k.strip()]
    if not keywords:
        keywords = ["trucking"]

    raw = _run_apify_leads(fetch_count=fetch_count, keywords=keywords, roles=roles)
    if not raw:
        log.warning("Apify returned no leads for LinkedIn fetch")
        return []

    enriched = []
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for item in raw:
        row = _normalise_apify_record(item)
        if not row["linkedin"]:
            continue
        enriched.append({
            "id":         row["email"] or row["linkedin"],
            "name":       row["name"],
            "title":      row["title"],
            "email":      row["email"],
            "company":    row["company"],
            "industry":   row["industry"],
            "city":       row["city"],
            "country":    row["country"],
            "linkedin":   row["linkedin"],
            "fetched_at": ts,
            "status":     "Lead Fetched",
            "subject":    None,
            "draft":      None,
        })

    before_filter = len(enriched)
    enriched = [c for c in enriched if _is_usa(c.get("country", ""))]
    log.info(f"USA filter: kept {len(enriched)}/{before_filter} LinkedIn contacts")

    existing = load_marketing_contacts()
    existing_ids = {c.get("id") for c in existing if c.get("id")}
    added = 0
    for c in enriched:
        if c["id"] not in existing_ids:
            existing.append(c)
            added += 1
    save_marketing_contacts(existing)
    log.info(f"fetch_linkedin_contacts: {added} new contacts added to {MARKETING_JSON_FILE}, "
             f"{len(enriched)} fetched with LinkedIn this run")
    return enriched

DEFAULT_SYSTEM_PROMPT = """You are a premium B2B Sales and Marketing Director at DriverBook.
Your goal is to write a highly personalized, compelling, and warm cold outreach email to commercial trucking and fleet businesses, pitching DriverBook's AI-powered fleet management, DOT compliance, and driver-safety platform.

Highlight DriverBook's core strengths: 360° AI dashcams, automatic DOT and Hours-of-Service (HOS) compliance logging that removes manual paperwork, real-time GPS tracking with fuel and idle monitoring, instant violation detection, predictive maintenance diagnostics, and a 24/7 driver companion app. Frame the value around seamless compliance, real-time fleet visibility, and smarter, safer operations.
Use the sender name "DriverBook Team"."""

SYSTEM_PROMPT_RULES = """
You MUST return the output in a strict JSON format with exactly two keys: "subject" and "body". Do not wrap it in markdown code blocks. Example:
{
  "subject": "Cutting DOT compliance paperwork for your fleet",
  "body": "Dear John,\\n\\n..."
}

CRITICAL RULES:
1. The subject line must be highly professional, click-worthy, and natural.
2. Address the recipient directly using their name.
3. Reference their title, industry, and location if available, to make the email feel natural and highly researched, rather than an automated blast.
4. Keep it warm, elegant, concise, and focused on B2B partnership value.
5. NEVER use brackets, placeholders, or template tags like [Your Name], [Your Position], [Insert Name], [Your Company], or [Date]. The email must be 100% ready to send.
6. End with a polite, low-pressure call-to-action asking for a brief introductory chat or meeting.
7. Always sign off with a professional signature. If no custom sender name or signature details are specified, sign off with "DriverBook Team" as the sender. Never output generic bracketed placeholders like "[Your Name]" or "[Your Position]" under any circumstances.
"""

PROMPT_FILE = paths.config("apollo_system_prompt.txt")

def get_apollo_system_prompt() -> str:
    """Retrieve Apollo system prompt, fallback to default."""
    if os.path.exists(PROMPT_FILE):
        try:
            with open(PROMPT_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    # Self-healing check: if old file contains the technical rules, strip them out
                    if "You MUST return" in content:
                        content = content.split("You MUST return")[0].strip()
                        # Overwrite the file with the clean core description
                        with open(PROMPT_FILE, "w", encoding="utf-8") as fw:
                            fw.write(content)
                    return content
        except Exception as e:
            log.error(f"Error loading {PROMPT_FILE}: {e}")
    return DEFAULT_SYSTEM_PROMPT

def set_apollo_system_prompt(text: str):
    """Save custom Apollo system prompt."""
    try:
        with open(PROMPT_FILE, "w", encoding="utf-8") as f:
            f.write(text.strip())
        log.info(f"Saved custom Apollo system prompt to {PROMPT_FILE}")
    except Exception as e:
        log.error(f"Error saving to {PROMPT_FILE}: {e}")

def generate_campaign_draft(email: str) -> dict:
    """
    Generate a highly personalized trucking/fleet campaign email using OpenAI.
    """
    contacts = load_contacts()
    contact = next((c for c in contacts if c["email"] == email), None)
    if not contact:
        return {"error": f"Lead with email {email} not found in CRM database."}

    # Prompt building: Combine user's core message description with default structural rules
    system_prompt = f"{get_apollo_system_prompt()}\n\n{SYSTEM_PROMPT_RULES}"

    # HubSpot contacts are often just an email with everything else null, so
    # build the prompt from only the fields we actually have. If the name is
    # unknown, tell the model to use a neutral greeting (never a placeholder).
    name     = (contact.get("name") or "").strip()
    title    = (contact.get("title") or "").strip()
    company  = _safe_company(contact.get("company"))
    industry = (contact.get("industry") or "").strip()
    city     = (contact.get("city") or "").strip()
    country  = (contact.get("country") or "").strip()
    linkedin = (contact.get("linkedin") or "").strip()
    location = ", ".join([p for p in (city, country) if p])

    if name:
        greeting_note = f"The recipient's name is known — address them by first name (\"{name.split()[0]}\")."
    else:
        greeting_note = ("The recipient's name is UNKNOWN — open with a neutral, professional "
                         "greeting such as \"Hello,\" or \"Hi there,\". Do NOT invent a name "
                         "and do NOT use any placeholder.")

    user_prompt = f"""
Please generate the campaign for this trucking/fleet prospect.
{greeting_note}

Use ONLY the details provided below — ignore any field marked (unknown) and never invent facts:
Name: {name or '(unknown)'}
Title: {title or '(unknown)'}
Company: {company or '(unknown)'}
Industry: {industry or '(unknown)'}
Location: {location or '(unknown)'}
LinkedIn: {linkedin or '(unknown)'}
"""

    try:
        response = openai.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.7,
            max_tokens=800
        )
        
        content = response.choices[0].message.content.strip()
        
        # Parse JSON content safely
        if content.lower().startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        data = json.loads(content)
        subject = data.get("subject", "Partnership opportunity with DriverBook")
        body = data.get("body", "")
        
        # Update CRM state
        contact["subject"] = subject
        contact["draft"] = body
        contact["status"] = "Draft Generated"
        save_contacts(contacts)
        
        return {
            "status": "success",
            "subject": subject,
            "draft": body,
            "contact": contact
        }
    except Exception as e:
        log.error(f"Error generating AI draft for {email}: {e}")
        return {"error": f"Failed to generate campaign: {str(e)}"}


# ───────────────────────────────────────────────────────────────────────────
# HubSpot daily lead sync (active lead source; replaces the Apify fetch)
#
# Pulls HUBSPOT_DAILY_COUNT contacts per calendar day, page by page (day 1:
# 1-500, day 2: 501-1000, ...), via a saved paging token. New contacts (deduped by
# email/HubSpot id against Email_contacts.json) are imported as 'Lead Fetched'
# and a DriverBook draft is generated for each (-> 'Draft Generated'). It does
# NOT send — you send manually from the Email Agent tab. Existing/sent/replied
# contacts are never re-imported or re-mailed.
# ───────────────────────────────────────────────────────────────────────────

HUBSPOT_STATE_FILE = paths.data("hubspot_sync_state.json")


def _load_hubspot_state() -> dict:
    if os.path.exists(HUBSPOT_STATE_FILE):
        try:
            with open(HUBSPOT_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception as e:
            log.error(f"Could not load {HUBSPOT_STATE_FILE}: {e}")
    return {}


def _save_hubspot_state(state: dict) -> None:
    try:
        with open(HUBSPOT_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log.error(f"Could not save {HUBSPOT_STATE_FILE}: {e}")


def sync_hubspot_contacts(force: bool = False, on_log=None) -> dict:
    """One HubSpot sync pass. Runs at most once per calendar day unless force=True.

    Steps: fetch the next page of contacts (saved paging token) -> import the
    NEW ones (dedup by email/HubSpot id) as 'Lead Fetched' -> generate a draft
    for each (-> 'Draft Generated'). No emails are sent. Idempotent and safe to
    call repeatedly. Returns a summary dict."""
    import hubspot
    from config import HUBSPOT_DAILY_COUNT

    def emit(msg, level="info"):
        log.info(msg)
        if on_log:
            on_log({"msg": msg, "level": level})

    from config import HUBSPOT_SYNC_INTERVAL_SECONDS
    state = _load_hubspot_state()

    def _finish(status, imported, message):
        """Persist the last-sync outcome (so the dashboard can show it) and
        return a summary the UI can turn into a toast."""
        at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        state["last_result"] = {"status": status, "imported": imported, "message": message, "at": at}
        _save_hubspot_state(state)
        return {"status": status, "imported": imported, "message": message}

    if not force:
        last_run = _parse_ts(state.get("last_run_at"))
        if last_run and (_now_utc() - last_run).total_seconds() < HUBSPOT_SYNC_INTERVAL_SECONDS:
            return {"status": "skipped", "imported": 0, "skipped": "synced recently",
                    "message": "Already synced recently."}

    if not hubspot._token():
        # Don't stamp last_run_at — let it retry as soon as a token is added.
        return _finish("error", 0, "HubSpot token is not set — add HUBSPOT_TOKEN to your .env.")

    after = state.get("after")
    contacts, next_after = hubspot.fetch_contacts(limit=HUBSPOT_DAILY_COUNT, after=after)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if contacts is None:
        # Transient fetch error (rate limit / network / API). Do NOT stamp
        # last_run_at — leaving the gate open so the scheduler retries soon
        # instead of treating a blip as "all caught up" and waiting ~24h.
        emit("HubSpot sync: fetch failed (transient) — will retry shortly.", "error")
        return _finish("error", 0, "Couldn't reach HubSpot just now — will retry shortly.")
    if not contacts:
        emit("HubSpot sync: no new contacts (you're all caught up).")
        # Stamp the run time so the interval gate holds; keep the cursor so a
        # later run picks up newly-added contacts from where we left off.
        state["last_run_at"] = ts
        return _finish("no_new_data", 0, "No new data available in HubSpot — you're all caught up.")

    # Import under the CRM lock so the dedup read + append + save is atomic vs.
    # concurrent writers (follow-up scheduler, poll loop, web handlers). The slow
    # HubSpot fetch above already happened OUTSIDE the lock.
    with _CRM_LOCK:
        existing = load_contacts()
        existing_emails = {(c.get("email") or "").lower() for c in existing if c.get("email")}
        existing_hs_ids = {str(c.get("hubspot_id")) for c in existing if c.get("hubspot_id")}

        new_emails = []
        for hc in contacts:
            email = (hc.get("email") or "").strip()
            if not email:
                continue  # can't run an email campaign without an address
            if email.lower() in existing_emails or str(hc.get("id")) in existing_hs_ids:
                continue  # dedup — never re-import / never resend
            existing.append({
                "id":         email,            # CRM keyed by email (matches the rest of the flow)
                "hubspot_id": hc.get("id"),
                "name":       hc.get("name") or "",
                "title":      hc.get("title") or "",
                "email":      email,
                "company":    hc.get("company") or "",
                "industry":   hc.get("industry") or "",
                "city":       hc.get("city") or "",
                "country":    hc.get("country") or "",
                "linkedin":   "",
                "fetched_at": ts,
                "status":     "Lead Fetched",
                "subject":    None,
                "draft":      None,
                "source":     "hubspot",
            })
            existing_emails.add(email.lower())
            new_emails.append(email)

        save_contacts(existing)

    # Advance the page cursor + stamp the day so tomorrow continues at the next page.
    # HubSpot's list endpoint returns an opaque 'after' token for the next page.
    # When we've paged through everything HubSpot returns next_after=None — DON'T
    # overwrite the cursor with None (that would restart from page 1 and re-walk
    # all 57k daily). Instead keep the cursor parked at the tail: the next run
    # re-checks that last position cheaply and advances automatically once new
    # contacts appear beyond it.
    if next_after is not None:
        state["after"] = next_after
    state["last_run_at"] = ts

    # No per-contact drafts: the campaign uses ONE editable template that is
    # merged per recipient at send time. Sync just imports the recipient list.
    n = len(new_emails)
    if n > 0:
        emit(f"HubSpot sync done — imported {n} new contact(s).", "ok")
        return _finish("ok", n, f"Imported {n} new lead(s) from HubSpot.")
    # Fetched a page, but everyone was already in the CRM (dedup) — nothing new.
    emit("HubSpot sync: no new contacts (all already in the CRM).")
    return _finish("no_new_data", 0, "No new data available in HubSpot — you're all caught up.")


def compute_analytics() -> dict:
    """Real KPIs for the Stats screen, derived from the CRM (Email_contacts.json)
    + follow-up history. No fake metrics — only what we actually log."""
    from collections import Counter

    contacts = load_contacts()
    status = Counter((c.get("status") or "Lead Fetched") for c in contacts)
    sent_campaigns = status.get("Sent", 0) + status.get("Replied", 0)   # got the initial email
    replied        = status.get("Replied", 0)
    discarded      = status.get("Discarded", 0)
    not_sent       = status.get("Lead Fetched", 0) + status.get("Draft Generated", 0)
    reply_rate     = round(replied / sent_campaigns * 100, 1) if sent_campaigns else 0.0
    def _history(c):
        h = c.get("followup_history")
        return h if isinstance(h, list) else []   # tolerate corrupted/non-list data

    followups_sent = sum(len(_history(c)) for c in contacts)

    # Per-day emails sent (initial + follow-ups) over the last 14 days, from logs.
    counts = {}
    def _bump(ts):
        d = (str(ts) if ts else "")[:10]
        if len(d) == 10:           # only count well-formed YYYY-MM-DD timestamps
            counts[d] = counts.get(d, 0) + 1
    for c in contacts:
        if c.get("status") in ("Sent", "Replied"):
            _bump(c.get("sent_at") or c.get("last_sent_at"))
        for h in _history(c):
            if isinstance(h, dict):
                _bump(h.get("sent_at"))

    today = _now_utc().date()
    per_day = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        per_day.append({"date": d.strftime("%m-%d"), "count": counts.get(d.strftime("%Y-%m-%d"), 0)})

    return {
        "total_leads":    len(contacts),
        "sent_campaigns": sent_campaigns,
        "replied":        replied,
        "discarded":      discarded,
        "not_sent":       not_sent,
        "reply_rate":     reply_rate,
        "followups_sent": followups_sent,
        "by_status":      dict(status),
        "per_day":        per_day,
    }
