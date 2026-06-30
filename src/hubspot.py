"""
hubspot.py
-----------------------------------------------------------------
HubSpot CRM client — fetches Contacts for the daily lead sync.

Reads HUBSPOT_TOKEN from the environment LAZILY (at call time, not import
time) so a missing token can't crash the whole app on import — fetch_contacts
just logs and returns nothing until the token is set.

Used by apollo_agent.sync_hubspot_contacts(), which pulls up to 500 contacts per
day, page by page (day 1: 1-500, day 2: 501-1000, ...), via HubSpot's opaque
`after` paging token on the LIST endpoint (no 10,000-result cap, unlike search).

Dependencies: requests, python-dotenv (already in requirements.txt)
"""

import os

import requests
from dotenv import load_dotenv
import paths

load_dotenv(paths.ENV_FILE)

BASE_URL = "https://api.hubapi.com"

# Contact properties we pull. Many are often null in HubSpot (that's expected —
# the draft generator handles blanks, e.g. a missing name -> generic greeting).
CONTACT_PROPERTIES = [
    "firstname", "lastname", "email", "phone", "company",
    "jobtitle", "industry", "city", "state", "country",
]


def _token() -> str:
    return (os.getenv("HUBSPOT_TOKEN", "") or "").strip()


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
    }


def _norm(props: dict, key: str) -> str:
    """HubSpot returns missing fields as null — coerce to a clean string. Also
    treats literal 'null'/'none'/'n/a' text values as empty so we never email
    'Dear NULL,'."""
    v = props.get(key)
    s = (str(v).strip() if v is not None else "")
    return "" if s.lower() in ("null", "none", "n/a", "na") else s


# HubSpot's CRM list endpoint returns at most 100 records per request, so to pull
# a larger daily target (e.g. 500) we page internally in chunks of this size.
PAGE_SIZE = 100


def _fetch_page(limit, after):
    """One list request: up to `limit` (<=100) contacts after the opaque cursor
    `after` (None/"" = first page).

    Uses the LIST endpoint (GET /crm/v3/objects/contacts), NOT search: search is
    capped at 10,000 total results, but the list endpoint pages through EVERY
    contact via its `paging.next.after` token (works for 50k+ contacts).

    Returns (contacts, next_after_token, ok). `ok` is False on any token /
    network / API / parse ERROR (so a transient failure can be told apart from a
    genuinely empty page); True otherwise. Never raises."""
    if not _token():
        print("HubSpot: HUBSPOT_TOKEN not set — skipping fetch.")
        return [], after, False

    url = f"{BASE_URL}/crm/v3/objects/contacts"
    params = {
        "limit": int(limit),
        "properties": ",".join(CONTACT_PROPERTIES),
        "archived": "false",
    }
    if after not in (None, "", 0):
        params["after"] = str(after)

    try:
        resp = requests.get(url, headers=_headers(), params=params, timeout=30)
    except Exception as e:
        print(f"HubSpot request failed: {e}")
        return [], after, False

    if resp.status_code != 200:
        print(f"Error fetching HubSpot contacts: {resp.status_code} - {resp.text[:300]}")
        return [], after, False

    # Parse + map inside a guard: a non-JSON 200 body (e.g. an HTML error/maintenance
    # page) or an unexpected shape must not propagate to the caller.
    try:
        data = resp.json()
        contacts = []
        for c in data.get("results", []):
            p = c.get("properties", {}) or {}
            first = _norm(p, "firstname")
            last = _norm(p, "lastname")
            contacts.append({
                "id":         c.get("id"),
                "first_name": first,
                "last_name":  last,
                "name":       (first + " " + last).strip(),   # "" when both null
                "email":      _norm(p, "email"),
                "phone":      _norm(p, "phone"),
                "company":    _norm(p, "company"),
                "title":      _norm(p, "jobtitle"),
                "industry":   _norm(p, "industry"),
                "city":       _norm(p, "city"),
                "country":    _norm(p, "country") or _norm(p, "state"),
            })
        next_after = (data.get("paging", {}) or {}).get("next", {}).get("after")
        return contacts, next_after, True
    except Exception as e:
        print(f"HubSpot: could not parse contacts response: {e}")
        return [], after, False


def fetch_contacts(limit: int = 10, after=None):
    """Fetch up to `limit` contacts from HubSpot, paginated.

    `after` is HubSpot's opaque paging cursor — pass the saved token to continue
    where the previous day stopped (None/"" starts from the beginning). The list
    endpoint returns contacts in a stable order so pages never overlap.

    Because a single request is capped at 100 records, this pages INTERNALLY in
    chunks of PAGE_SIZE — chaining HubSpot's `next.after` token — until `limit`
    records are collected (or HubSpot runs out of contacts). Returns
    (contacts, next_after); next_after is the token for the day-after-next page,
    or None once every contact has been paged through. On a transient fetch ERROR
    that yields nothing, returns (None, after) so the caller can distinguish a
    real failure from "genuinely caught up" (which returns ([], after)). Never raises.
    """
    target = max(0, int(limit or 0))
    if target == 0:
        return [], after
    if not _token():
        print("HubSpot: HUBSPOT_TOKEN not set — skipping fetch.")
        return [], after

    collected = []
    cursor = after
    last_next = None
    had_error = False
    while len(collected) < target:
        page_limit = min(PAGE_SIZE, target - len(collected))
        rows, nxt, ok = _fetch_page(page_limit, cursor)
        if not ok:
            had_error = True
            break                       # network/API/parse error -> stop, signal below
        if not rows:
            break                       # genuinely empty / end of data
        collected.extend(rows)
        last_next = nxt
        cursor = nxt                    # chain HubSpot's token to the next page
        if nxt is None:                 # HubSpot reports no further page
            break
        if len(rows) < page_limit:      # short page -> end of data
            break
    if not collected:
        # None signals a real error (so the caller won't treat it as "caught up");
        # [] means a genuinely empty result.
        return (None, after) if had_error else ([], after)
    return collected, last_next


if __name__ == "__main__":
    # Manual test: pull the first 10 contacts and print them.
    rows, nxt = fetch_contacts(limit=10)
    rows = rows or []
    print(f"Fetched {len(rows)} contact(s); next cursor = {nxt}")
    for i, c in enumerate(rows, 1):
        print(f"  #{i} {c['email'] or '(no email)'} | name={c['name']!r} | company={c['company']!r}")
