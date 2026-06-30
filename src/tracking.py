"""
tracking.py
-----------------------------------------------------------------
Email open-tracking via an HMAC-signed 1x1 tracking pixel.

Outbound emails (campaign, follow-up, per-lead send) embed an invisible
1x1 GIF whose URL carries a tracking id + HMAC signature. When the
recipient's mail client loads the image, `GET /track/open.gif` records the
open. State lives in `data/email_opens.json` (no DB), written atomically
under a lock — matching the rest of the app's storage discipline.

Design notes
------------
- This module imports only the stdlib + `paths` (and `config` lazily inside
  functions), so it creates NO import cycle with apollo_agent / approval_ui.
- It DEGRADES GRACEFULLY: when tracking is disabled
  (EMAIL_TRACKING_ENABLED=false) or a send fails, no pixel is embedded and
  no record is written — so the existing plain-text-only send path is
  byte-for-byte unchanged.
- The tracking record is persisted ONLY after Gmail confirms the send, so a
  failed send never leaves an orphan "sent" record.
"""

from __future__ import annotations

import hashlib
import hmac
import html as _html
import json
import os
import secrets
import threading
import uuid
from datetime import datetime, timezone

import paths

# A 43-byte fully-transparent 1x1 GIF, returned for every pixel hit so the
# recipient's client never renders a broken image.
TRANSPARENT_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)

# Guards every read-modify-write of the opens store (multiple web-worker
# threads can record opens / read stats concurrently).
_LOCK = threading.RLock()
_SECRET_CACHE: bytes | None = None


# ---------------------------------------------------------------------------
# Settings (read at call time so tests / runtime overrides take effect)
# ---------------------------------------------------------------------------

def enabled() -> bool:
    """Master switch. Default ON. When off, sends are plain-text only (no pixel)."""
    import config
    return bool(getattr(config, "EMAIL_TRACKING_ENABLED", True))


def base_url() -> str:
    """Public base URL the recipient's mail client uses to load the pixel.

    Set TRACKING_BASE_URL to a publicly reachable https URL (e.g. an ngrok
    tunnel or your Azure host) for real-recipient opens to register. If empty,
    falls back to the localhost dashboard bind — in which case only opens from
    the same machine will register.
    """
    import config
    url = (getattr(config, "TRACKING_BASE_URL", "") or "").strip()
    if not url:
        host = os.getenv("APPROVAL_HOST", "") or "127.0.0.1"
        if host == "0.0.0.0":          # bind-all is not a dialable address
            host = "127.0.0.1"
        port = os.getenv("APPROVAL_PORT") or os.getenv("PORT") or "8787"
        url = f"http://{host}:{port}"
    return url.rstrip("/")


def _secret() -> bytes:
    """HMAC secret for signing pixel URLs.

    Uses TRACKING_SECRET if set; otherwise generates a random secret once and
    persists it to data/tracking_secret so signatures stay valid across
    restarts.
    """
    global _SECRET_CACHE
    if _SECRET_CACHE:
        return _SECRET_CACHE
    import config
    raw = (getattr(config, "TRACKING_SECRET", "") or "").strip()
    if not raw:
        secret_file = paths.data("tracking_secret")
        try:
            if os.path.exists(secret_file):
                with open(secret_file, "r", encoding="utf-8") as f:
                    raw = f.read().strip()
        except OSError:
            raw = ""
        if not raw:
            raw = secrets.token_hex(32)
            try:
                _atomic_write(secret_file, raw)
            except OSError:
                pass
    _SECRET_CACHE = raw.encode("utf-8")
    return _SECRET_CACHE


# ---------------------------------------------------------------------------
# Storage helpers (atomic write + tolerant load, mirroring the CRM pattern)
# ---------------------------------------------------------------------------

def _store_path() -> str:
    return paths.data("email_opens.json")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _load() -> dict:
    try:
        with open(_store_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> bool:
    try:
        _atomic_write(_store_path(), json.dumps(data, indent=2))
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Signing / verification
# ---------------------------------------------------------------------------

def _sign(tid: str) -> str:
    return hmac.new(_secret(), (tid or "").encode("utf-8"), hashlib.sha256).hexdigest()


def verify(tid: str, sig: str) -> bool:
    """Constant-time HMAC check that a (tid, sig) pair was issued by us."""
    if not tid or not sig:
        return False
    try:
        return hmac.compare_digest(_sign(tid), str(sig))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Pixel construction
# ---------------------------------------------------------------------------

def _build_record(contact_id: str | None, email: str, name: str | None,
                  subject: str, kind: str) -> dict:
    tid = uuid.uuid4().hex
    return {
        "tid": tid,
        "sig": _sign(tid),
        "contact_id": contact_id or email or "",
        "email": email or "",
        "name": name or "",
        "subject": subject or "",
        "kind": kind or "campaign",
        "sent_at": _now_iso(),
        "open_count": 0,
        "first_opened_at": None,
        "last_opened_at": None,
    }


def _pixel_html(tid: str, sig: str) -> str:
    url = f"{base_url()}/track/open.gif?t={tid}&s={sig}"
    return (
        f'<img src="{_html.escape(url, quote=True)}" width="1" height="1" '
        f'alt="" style="display:none;max-height:0;max-width:0;opacity:0;overflow:hidden">'
    )


def wrap_html(body_text: str, pixel_html: str) -> str:
    """Render the plain-text body as a minimal HTML document with the pixel
    appended. The plain-text part is sent alongside (primary alternative), so
    plaintext clients and the app's own inbound parser are unaffected."""
    safe = _html.escape(body_text or "").replace("\r\n", "\n").replace("\n", "<br>\n")
    return (
        "<!DOCTYPE html><html><body>"
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
        f'line-height:1.5;color:#222;">{safe}</div>{pixel_html}'
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def tracked_send(gmail_client, to_email: str, subject: str, body_text: str, *,
                 contact_id: str | None = None, name: str | None = None,
                 kind: str = "campaign") -> bool:
    """Send an outbound email with an embedded open-tracking pixel.

    Drop-in replacement for `gmail_client.send_new_email(to, subject, body)`:
    returns the same success bool. When tracking is disabled it simply calls
    `send_new_email` with no html_body (identical to the previous behaviour).
    The tracking record is written ONLY on a confirmed successful send.
    """
    if not enabled():
        return gmail_client.send_new_email(to_email, subject, body_text)

    rec = _build_record(contact_id, to_email, name, subject, kind)
    pixel = _pixel_html(rec["tid"], rec["sig"])
    html_body = wrap_html(body_text, pixel)

    ok = gmail_client.send_new_email(to_email, subject, body_text, html_body=html_body)
    if ok:
        with _LOCK:
            data = _load()
            data[rec["tid"]] = rec
            _save(data)
    return ok


def record_open(tid: str, sig: str) -> bool:
    """Record an open for a previously-issued (tid, sig).

    Counts at most ONE open per email — the FIRST time it is opened. Repeat
    opens of the same email (refreshes, reopening, Gmail re-fetching the pixel)
    refresh `last_opened_at` but never increment `open_count`. Returns True only
    when this call records the first open; False for an invalid/unknown pixel or
    a repeat open.
    """
    if not verify(tid, sig):
        return False
    with _LOCK:
        data = _load()
        rec = data.get(tid)
        if not rec:
            return False
        now = _now_iso()
        first_open = int(rec.get("open_count") or 0) == 0
        if first_open:
            rec["open_count"] = 1          # count-once: never goes above 1
            rec["first_opened_at"] = now
        rec["last_opened_at"] = now        # always reflect the most recent open
        data[tid] = rec
        _save(data)
    return first_open


def open_stats() -> dict:
    """Aggregate KPIs for the dashboard."""
    with _LOCK:
        data = _load()
    recs = list(data.values())
    tracked_sent = len(recs)
    total_opens = sum(int(r.get("open_count") or 0) for r in recs)
    emails_opened = sum(1 for r in recs if int(r.get("open_count") or 0) > 0)
    open_rate = round(emails_opened / tracked_sent * 100, 1) if tracked_sent else 0.0
    return {
        "total_opens": total_opens,
        "emails_opened": emails_opened,
        "tracked_sent": tracked_sent,
        "open_rate": open_rate,
    }


def list_opens(limit: int = 200, opened_only: bool = True) -> list[dict]:
    """Tracked emails for the dashboard list, most-recently-opened first."""
    with _LOCK:
        data = _load()
    recs = list(data.values())
    if opened_only:
        recs = [r for r in recs if int(r.get("open_count") or 0) > 0]
    recs.sort(key=lambda r: (r.get("last_opened_at") or r.get("sent_at") or ""),
              reverse=True)
    out = []
    for r in recs[: max(0, int(limit or 0))]:
        out.append({
            "email": r.get("email", ""),
            "name": r.get("name", ""),
            "subject": r.get("subject", ""),
            "kind": r.get("kind", ""),
            "open_count": int(r.get("open_count") or 0),
            "sent_at": r.get("sent_at"),
            "first_opened_at": r.get("first_opened_at"),
            "last_opened_at": r.get("last_opened_at"),
        })
    return out


def opens_by_email() -> dict:
    """Aggregate open info keyed by lowercased recipient email, so callers (e.g.
    the CRM contacts endpoint) can stamp an `opened` flag onto each contact.
    Returns {email: {opened: bool, open_count: int, last_opened_at: str|None}}."""
    with _LOCK:
        data = _load()
    out: dict = {}
    for r in data.values():
        em = (r.get("email") or "").strip().lower()
        if not em:
            continue
        oc = int(r.get("open_count") or 0)
        cur = out.setdefault(em, {"opened": False, "open_count": 0, "last_opened_at": None})
        cur["open_count"] += oc
        if oc > 0:
            cur["opened"] = True
        lo = r.get("last_opened_at")
        if lo and (cur["last_opened_at"] is None or lo > cur["last_opened_at"]):
            cur["last_opened_at"] = lo
    return out
