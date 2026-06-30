import json
import threading
import time
import uuid
import webbrowser
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import re
from marketing_campaign_agent import get_marketing_system_prompt, set_marketing_system_prompt, generate_campaign_from_text
import send_dm
from config import LINKEDIN_ENABLED

APPROVAL_HOST = os.environ.get("APPROVAL_HOST", "127.0.0.1")
APPROVAL_PORT = int(os.environ.get("PORT", os.environ.get("APPROVAL_PORT", 8787)))
APPROVAL_URL = f"http://{APPROVAL_HOST}:{APPROVAL_PORT}"

# Public-facing tracking-pixel server. The full dashboard stays bound to
# 127.0.0.1 (never exposed); only this tiny server — which serves ONLY the
# open-tracking pixel — is meant to be reached from outside. Point the Tailscale
# Funnel at PIXEL_PORT instead of the dashboard port, so send-all / prompt-edit /
# upload endpoints are never reachable from the internet. It runs in THIS process,
# so it shares tracking.py's lock (no cross-process race on email_opens.json).
PIXEL_HOST = os.environ.get("PIXEL_HOST", "127.0.0.1")
PIXEL_PORT = int(os.environ.get("PIXEL_PORT", 8788))

# Disk-persisted files live under data/ (cwd-independent via paths.py).
import paths

_SERVER = None
_PIXEL_SERVER = None
_SERVER_LOCK = threading.Lock()
_ITEMS = {}
_ITEMS_LOCK = threading.Lock()

_STATS_LOCK = threading.Lock()
_STATS = {
    "replied": 0,
    "cancelled": 0,
    "total_queued": 0,
    "unread_inbox": None,
    "recent_inbox_sample": None,
    "stats_updated_at": None,
}

_APOLLO_CAMPAIGN_JOBS = {}
_APOLLO_CAMPAIGN_JOBS_LOCK = threading.Lock()

# Disk-backed persistence so the Marketing Agent's "Campaign History Feed"
# survives page refreshes AND process restarts (same model as
# Email_contacts.json for the CRM tab).
MARKETING_CAMPAIGNS_FILE = paths.data("marketing_campaigns.json")


def _load_marketing_campaigns_from_disk():
    """Populate _APOLLO_CAMPAIGN_JOBS from marketing_campaigns.json on startup.
    Idempotent — safe to call multiple times. Missing/invalid file = no-op."""
    if not os.path.isfile(MARKETING_CAMPAIGNS_FILE):
        return
    try:
        with open(MARKETING_CAMPAIGNS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f) or []
    except Exception as e:
        print(f"Could not load {MARKETING_CAMPAIGNS_FILE}: {e}")
        return
    if not isinstance(saved, list):
        return
    with _APOLLO_CAMPAIGN_JOBS_LOCK:
        for job in saved:
            job_id = (job or {}).get("job_id")
            if not job_id:
                continue
            # Demote any 'running' state from a previous process — that thread
            # is gone now so the job will never advance. Mark it as error so
            # the UI shows it's stuck rather than spinning forever.
            if job.get("status") == "running":
                job["status"] = "error"
                job["error"] = "Process restarted while this campaign was running. Please re-run."
            _APOLLO_CAMPAIGN_JOBS[job_id] = {k: v for k, v in job.items() if k != "job_id"}


def _save_marketing_campaigns_to_disk():
    """Snapshot the current in-memory jobs dict to disk. Called after every
    update() in the campaign workers so the file stays current."""
    try:
        with _APOLLO_CAMPAIGN_JOBS_LOCK:
            payload = [
                {"job_id": jid, **job}
                for jid, job in _APOLLO_CAMPAIGN_JOBS.items()
            ]
        with open(MARKETING_CAMPAIGNS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Could not save {MARKETING_CAMPAIGNS_FILE}: {e}")


# Disk-backed persistence for the EMAIL approval queue so a human-approved reply
# (or a still-pending one) survives a process restart / Azure recycle / redeploy
# in the window before the main loop sends it. The threading.Event is dropped
# (not serialisable / only used by the legacy blocking path).
APPROVAL_QUEUE_FILE = paths.data("approval_queue.json")


def _save_items_to_disk():
    """Snapshot the email approval queue to disk. MUST be called OUTSIDE
    _ITEMS_LOCK (it acquires the lock itself to build the payload)."""
    try:
        with _ITEMS_LOCK:
            payload = {
                iid: {k: v for k, v in item.items() if k != "event"}
                for iid, item in _ITEMS.items()
            }
        with open(APPROVAL_QUEUE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception as e:
        print(f"Could not save {APPROVAL_QUEUE_FILE}: {e}")


def _load_items_from_disk():
    """Restore the email approval queue on startup (event recreated as None).
    Missing/invalid file = empty queue. Idempotent."""
    if not os.path.isfile(APPROVAL_QUEUE_FILE):
        return
    try:
        with open(APPROVAL_QUEUE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f) or {}
    except Exception as e:
        print(f"Could not load {APPROVAL_QUEUE_FILE}: {e}")
        return
    if not isinstance(saved, dict):
        return
    with _ITEMS_LOCK:
        for iid, item in saved.items():
            if not isinstance(item, dict):
                continue
            item["event"] = None
            item.setdefault("result", {"status": "pending", "final_draft": None})
            _ITEMS[iid] = item

_SEND_ALL_JOBS = {}
_SEND_ALL_JOBS_LOCK = threading.Lock()

# How often the follow-up scheduler wakes up to check Email_contacts.json for
# any contact whose next_followup_at is due. 30 minutes is plenty for a 3-day
# cadence and keeps load minimal.
FOLLOWUP_TICK_SECONDS = int(os.environ.get("FOLLOWUP_TICK_SECONDS", "1800"))
_FOLLOWUP_THREAD_STARTED = False
_FOLLOWUP_THREAD_LOCK = threading.Lock()


def _followup_scheduler_loop():
    """Background thread: tick every FOLLOWUP_TICK_SECONDS and let
    apollo_agent.process_due_followups() send any due follow-up emails.
    Always sleeps before the first tick so the dashboard finishes booting
    before we touch the Graph API."""
    import apollo_agent
    while True:
        try:
            time.sleep(FOLLOWUP_TICK_SECONDS)
            summary = apollo_agent.process_due_followups()
            if summary.get("sent") or summary.get("failed"):
                print(f"[Follow-up Scheduler] tick → {summary}")
        except Exception as e:
            print(f"[Follow-up Scheduler] tick error: {e}")


def _start_followup_scheduler():
    global _FOLLOWUP_THREAD_STARTED
    with _FOLLOWUP_THREAD_LOCK:
        if _FOLLOWUP_THREAD_STARTED:
            return
        t = threading.Thread(target=_followup_scheduler_loop, daemon=True)
        t.start()
        _FOLLOWUP_THREAD_STARTED = True
        print(
            f"Follow-up scheduler armed — checking every {FOLLOWUP_TICK_SECONDS}s "
            "for due 3-day follow-ups (max 5 emails per contact)."
        )


# How often the HubSpot sync thread wakes. The sync itself only runs once per
# calendar day (it stamps last_sync_date), so a 1h tick just means "act soon
# after midnight / soon after boot".
HUBSPOT_SYNC_TICK_SECONDS = int(os.environ.get("HUBSPOT_SYNC_TICK_SECONDS", "3600"))
_HUBSPOT_THREAD_STARTED = False
_HUBSPOT_THREAD_LOCK = threading.Lock()


def _hubspot_sync_loop():
    """Background thread: pull the next batch of HubSpot contacts on a fixed
    interval (HUBSPOT_SYNC_INTERVAL_SECONDS). sync_hubspot_contacts() self-limits
    to that same interval, so the schedule and the gate stay in step."""
    import apollo_agent
    from config import HUBSPOT_SYNC_ENABLED, HUBSPOT_SYNC_INTERVAL_SECONDS
    time.sleep(60)  # let the dashboard finish booting before the first pull
    while True:
        sleep_s = max(60, HUBSPOT_SYNC_INTERVAL_SECONDS)
        try:
            if HUBSPOT_SYNC_ENABLED:
                summary = apollo_agent.sync_hubspot_contacts()
                if summary.get("imported"):
                    print(f"[HubSpot Sync] tick → {summary}")
                # A transient fetch error didn't stamp the daily gate — retry
                # in ~10 min instead of waiting out the full interval.
                if summary.get("status") == "error":
                    sleep_s = min(sleep_s, 600)
        except Exception as e:
            print(f"[HubSpot Sync] tick error: {e}")
            sleep_s = min(sleep_s, 600)
        time.sleep(sleep_s)


def _start_hubspot_sync_scheduler():
    global _HUBSPOT_THREAD_STARTED
    from config import HUBSPOT_SYNC_ENABLED, HUBSPOT_DAILY_COUNT, HUBSPOT_SYNC_INTERVAL_SECONDS
    if not HUBSPOT_SYNC_ENABLED:
        return
    with _HUBSPOT_THREAD_LOCK:
        if _HUBSPOT_THREAD_STARTED:
            return
        t = threading.Thread(target=_hubspot_sync_loop, daemon=True)
        t.start()
        _HUBSPOT_THREAD_STARTED = True
        print(f"HubSpot sync armed — up to {HUBSPOT_DAILY_COUNT} contacts every "
              f"{HUBSPOT_SYNC_INTERVAL_SECONDS}s (no auto-send).")

# Separate approval queue for LinkedIn DM replies. Same shape as _ITEMS but
# the send-channel is Playwright (send_dm.send_dm) instead of Graph send_reply.
_LINKEDIN_ITEMS = {}
_LINKEDIN_ITEMS_LOCK = threading.Lock()


def _run_send_all_job(job_id, subject_template=None, body_template=None):
    """Background thread: send ONE campaign message to every unsent lead. When a
    subject/body template is given (the edited Campaign Preview), the same content
    is sent to all with {first_name}/{company} merged per recipient."""
    import apollo_agent

    def update(**kwargs):
        with _SEND_ALL_JOBS_LOCK:
            _SEND_ALL_JOBS[job_id].update(kwargs)

    def on_log(entry):
        with _SEND_ALL_JOBS_LOCK:
            _SEND_ALL_JOBS[job_id]["logs"].append(entry)

    try:
        result = apollo_agent.send_campaign_to_all(
            on_log=on_log, subject_template=subject_template, body_template=body_template)
        if "error" in result:
            update(status="error", error=result["error"])
        else:
            update(status="done", total=result["total"], sent=result["sent"], failed=result["failed"],
                   deferred=result.get("deferred", 0), eligible=result.get("eligible", result["total"]))
    except Exception as e:
        print(f"[Send-All Job {job_id}] Unhandled error: {e}")
        update(status="error", error=str(e))


def _run_apollo_campaign_job(job_id, description, keyword, roles, fetch_count):
    """Phase 1: generate LinkedIn message + fetch leads via Apify, then stop at preview_ready.
    Sending is deferred until the user clicks "Send Campaign" (handled by
    _run_apollo_campaign_send_job)."""
    def update(**kwargs):
        with _APOLLO_CAMPAIGN_JOBS_LOCK:
            _APOLLO_CAMPAIGN_JOBS[job_id].update(kwargs)
        _save_marketing_campaigns_to_disk()

    try:
        update(progress_msg="Generating LinkedIn campaign message...")
        result = generate_campaign_from_text(description)
        if not result or not getattr(result, "linkedin_message", None):
            update(status="error", error="Could not generate campaign — description not recognized as a marketing product")
            return
        message = result.linkedin_message

        update(progress_msg="Fetching leads via Apify...")
        import apollo_agent
        apollo_agent.fetch_linkedin_contacts(fetch_count=fetch_count, keyword=keyword, roles=roles)

        # Read Marketing-Agent contacts from the separate marketing_contacts.json.
        # Exclude anyone already DM'd ("Sent") or who's already replied
        # ("Replied") — re-DMing them is spammy and damages account standing.
        # Only contacts in the "Lead Fetched" (or any other) state are eligible.
        contacts = apollo_agent.load_marketing_contacts()
        all_with_linkedin   = [c for c in contacts if c.get("linkedin")]
        linkedin_contacts   = [c for c in all_with_linkedin
                               if c.get("status") not in ("Sent", "Replied")]
        skipped             = len(all_with_linkedin) - len(linkedin_contacts)
        total               = len(linkedin_contacts)

        msg = f"Preview ready — {total} new LinkedIn contact(s) to DM"
        if skipped:
            msg += f" ({skipped} already DM'd, skipped)"

        update(
            status="preview_ready",
            progress_msg=msg,
            message=message,
            total=total,
            linkedin_contacts=linkedin_contacts,
        )
        print(f"[Marketing Apollo Job {job_id}] {msg}")

    except Exception as e:
        print(f"[Marketing Apollo Job {job_id}] Unhandled error: {e}")
        update(status="error", error=str(e))


def _run_apollo_campaign_send_job(job_id, message_override=None):
    """Phase 2: send LinkedIn DMs to every contact saved on the job during Phase 1."""
    def update(**kwargs):
        with _APOLLO_CAMPAIGN_JOBS_LOCK:
            _APOLLO_CAMPAIGN_JOBS[job_id].update(kwargs)
        _save_marketing_campaigns_to_disk()

    try:
        with _APOLLO_CAMPAIGN_JOBS_LOCK:
            job = _APOLLO_CAMPAIGN_JOBS.get(job_id, {})
            linkedin_contacts = list(job.get("linkedin_contacts") or [])
            stored_message = job.get("message") or ""

        message = (message_override or stored_message or "").strip()
        if not message:
            update(status="error", error="No campaign message to send")
            return

        total = len(linkedin_contacts)
        update(
            status="running",
            progress_msg=f"Sending LinkedIn DMs to {total} contact(s)...",
            message=message,
            total=total,
            sent=0,
            failed=0,
            results=[],
        )

        results = []
        sent_count = 0
        failed_count = 0

        import apollo_agent
        from datetime import datetime, timezone

        for i, contact in enumerate(linkedin_contacts):
            url = contact["linkedin"]
            name = contact.get("name", "Unknown")
            update(progress_msg=f"Sending DM {i + 1}/{total}: {name}...")
            try:
                success = send_dm.send_dm(message, profile_url=url)
            except Exception as e:
                print(f"[Marketing Apollo Send Job] DM error for {name}: {e}")
                success = False
            results.append({"name": name, "linkedin": url, "sent": success})
            if success:
                sent_count += 1
                # Mark this person as DM'd so the LinkedIn Pipeline can recognise
                # their reply later. We store the message we sent on the contact
                # so the approval card has the original-campaign context.
                try:
                    fresh = apollo_agent.load_marketing_contacts()
                    needle = (url or "").lower().rstrip("/")
                    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    for c in fresh:
                        if (c.get("linkedin") or "").lower().rstrip("/") == needle:
                            c["status"] = "Sent"
                            c["draft"] = message
                            c["sent_at"] = ts
                            break
                    apollo_agent.save_marketing_contacts(fresh)
                except Exception as e:
                    print(f"[Marketing Apollo Send Job] Could not update marketing_contacts status for {url}: {e}")
            else:
                failed_count += 1
            update(sent=sent_count, failed=failed_count, results=list(results))

        update(status="done", message=message, total=total, sent=sent_count, failed=failed_count, results=results)
        print(f"[Marketing Apollo Send Job {job_id}] Done — sent {sent_count}/{total}")

    except Exception as e:
        print(f"[Marketing Apollo Send Job {job_id}] Unhandled error: {e}")
        update(status="error", error=str(e))


def update_inbox_stats(unread_count, recent_fetched_count):
    """Called from main agent loop so the UI can show live mailbox numbers."""
    with _STATS_LOCK:
        _STATS["unread_inbox"] = unread_count
        _STATS["recent_inbox_sample"] = recent_fetched_count
        _STATS["stats_updated_at"] = time.time()


def _stats_snapshot(pending_count):
    with _STATS_LOCK:
        return {
            "pending_queue": pending_count,
            "unread_inbox": _STATS["unread_inbox"],
            "recent_inbox_sample": _STATS["recent_inbox_sample"],
            "total_ever_queued": _STATS["total_queued"],
            "replied": _STATS["replied"],
            "cancelled": _STATS["cancelled"],
            "stats_updated_at": _STATS["stats_updated_at"],
        }


def clean_email_body(body):
    """
    Strips history/quoted messages from the email body to show only the latest message.
    """
    if not body:
        return ""

    # "Strong" markers reliably indicate the start of quoted history on their own.
    strong_markers = [
        r"(?i)^On\s+.*\s+wrote:.*",
        r"^---.*---.*",
        r"^_{10,}.*",
        r"(?i)^-+\s*Original Message\s*-+.*",
        r"(?i)^Begin forwarded message:.*",
        r"^\[.*\]<https?://.*>",  # Signature links/logos
    ]
    # Email-header lines (From:/Sent:/To:/Cc:/Subject:/Date:). A SINGLE one can
    # occur in normal prose ("From: my point of view, ..."), so only treat them
    # as the start of a quoted header block when 2+ appear close together.
    header_re = re.compile(r"(?i)^(From|Sent|To|Cc|Subject|Date):\s")

    lines = body.splitlines()
    clean_lines = []
    n = len(lines)

    for i in range(n):
        stripped_line = lines[i].strip()

        if any(re.match(m, stripped_line) for m in strong_markers):
            break

        if header_re.match(stripped_line):
            # Count header-like lines in this small window; a real quoted header
            # block has several (From/Sent/To/Subject), prose has just one.
            window_headers = sum(
                1 for j in range(i, min(i + 4, n)) if header_re.match(lines[j].strip())
            )
            if window_headers >= 2:
                break

        clean_lines.append(lines[i])

    return "\n".join(clean_lines).strip()


HTML_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AI Email | Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  <style>
    :root {
      color-scheme: light;
      --bg: #eef2f9;
      --surface: #ffffff;
      --card: #ffffff;
      --border: #e3e8f2;
      --text: #1f2a3d;
      --muted: #64748b;
      --accent: #2f6bff;
      --success: #16a34a;
      --danger: #e11d48;
      --warning: #d97706;
      --font: "Inter", system-ui, -apple-system, sans-serif;
      --radius: 12px;
      --shadow: 0 6px 24px rgba(16, 24, 40, 0.06);
      --input-bg: #f1f5fb;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      font-family: var(--font);
      color: var(--text);
      background: var(--bg);
      background-image:
        radial-gradient(900px 520px at 10% -10%, rgba(47,107,255,0.12), transparent 60%),
        radial-gradient(820px 520px at 100% 0%, rgba(124,58,237,0.09), transparent 55%),
        linear-gradient(180deg, #eef2f9 0%, #e9eefb 100%);
      background-attachment: fixed;
      line-height: 1.5;
      overflow-x: hidden;
    }
    
    /* App shell: glass left sidebar + main */
    .app-shell { display: flex; min-height: 100vh; align-items: stretch; }
    .sidebar {
      width: 248px; flex-shrink: 0;
      position: sticky; top: 0; align-self: flex-start;
      height: 100vh; overflow-y: auto;
      padding: 20px 14px;
      background: rgba(255, 255, 255, 0.55);
      backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px);
      border-right: 1px solid rgba(255, 255, 255, 0.6);
      box-shadow: 1px 0 24px rgba(16, 24, 40, 0.05);
      z-index: 100;
    }
    .brand { display: flex; align-items: center; gap: 10px; padding: 4px 10px 18px; }
    .brand-logo {
      width: 34px; height: 34px; border-radius: 10px; flex-shrink: 0;
      background: linear-gradient(135deg, var(--accent), #7c3aed);
      color: #fff; display: flex; align-items: center; justify-content: center;
      font-size: 0.95rem; box-shadow: 0 6px 16px rgba(47, 107, 255, 0.35);
    }
    .brand-name { font-weight: 800; font-size: 0.98rem; letter-spacing: -0.01em; }
    .brand-sub { font-size: 0.66rem; color: var(--muted); }
    .side-nav { display: flex; flex-direction: column; gap: 3px; }
    .nav-group-label {
      font-size: 0.64rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em;
      color: var(--muted); padding: 14px 12px 4px;
    }
    .nav-tab {
      display: block; width: 100%; text-align: left;
      padding: 9px 12px; border-radius: 10px;
      font-size: 0.86rem; font-weight: 600; color: var(--muted);
      cursor: pointer; background: none; border: 1px solid transparent;
      transition: all 0.16s ease;
    }
    .nav-tab .nav-hint {
      display: block; font-size: 0.7rem; font-weight: 500; color: var(--muted);
      margin-top: 1px; opacity: 0.85;
    }
    .nav-tab:hover:not(.active) { background: rgba(47, 107, 255, 0.07); color: var(--text); }
    .nav-tab.active {
      background: linear-gradient(135deg, rgba(47, 107, 255, 0.14), rgba(124, 58, 237, 0.10));
      color: var(--accent); border-color: rgba(47, 107, 255, 0.25);
    }
    .nav-tab.active .nav-hint { color: var(--accent); opacity: 0.85; }

    main {
      flex: 1; min-width: 0;
      max-width: 1200px; margin: 0 auto;
      padding: 28px 32px;
    }

    /* Connector Cards */
    .connectors {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(280px, 360px));
      gap: 20px;
      margin-bottom: 24px;
    }
    .connector-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      box-shadow: var(--shadow);
    }
    .connector-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .connector-info {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .connector-icon {
      width: 32px;
      height: 32px;
      border-radius: 6px;
      background: var(--accent);
      color: #ffffff;
      display: grid;
      place-items: center;
      font-weight: bold;
    }
    .connector-name {
      font-size: 0.95rem;
      font-weight: 700;
    }
    .status-badge {
      font-size: 0.7rem;
      font-weight: 700;
      text-transform: uppercase;
      padding: 2px 8px;
      border-radius: 4px;
      background: rgba(35, 134, 54, 0.15);
      color: var(--success);
      border: 1px solid rgba(35, 134, 54, 0.3);
    }
    .connector-desc {
      font-size: 0.75rem;
      color: var(--muted);
    }
    .connector-meta {
      font-size: 0.75rem;
      background: var(--input-bg);
      padding: 8px;
      border-radius: 6px;
      color: var(--muted);
      font-family: monospace;
      word-break: break-all;
      overflow-wrap: anywhere;
    }
    .disconnect-btn {
      align-self: flex-start;
      background: none;
      border: 1px solid var(--border);
      color: var(--muted);
      padding: 4px 12px;
      border-radius: 4px;
      font-size: 0.75rem;
      cursor: pointer;
    }

    /* Stats Grid */
    .stats-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 12px;
      margin-bottom: 24px;
    }
    .stat-tile {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 18px;
      box-shadow: var(--shadow);
    }
    .stat-label {
      font-size: 0.65rem;
      font-weight: 700;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .stat-value {
      font-size: 1.5rem;
      font-weight: 800;
      letter-spacing: -0.02em;
    }

    /* Two Column Layout */
    .dashboard-content {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      gap: 24px;
      align-items: start;
    }
    .column-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 16px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
    }
    .column-title {
      font-size: 0.75rem;
      font-weight: 800;
      text-transform: uppercase;
      color: var(--muted);
      letter-spacing: 0.05em;
    }
    .column-count {
      font-size: 0.7rem;
      color: var(--muted);
    }

    /* Item Cards */
    .item-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .item-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      position: relative;
      overflow: hidden;
      word-wrap: break-word;
      box-shadow: var(--shadow);
    }
    .item-card.pipeline { border-left: 4px solid var(--warning); }
    .item-card.approval { border-left: 4px solid var(--accent); }
    
    .item-badge {
      position: absolute;
      top: 16px;
      right: 16px;
      font-size: 0.6rem;
      font-weight: 700;
      padding: 2px 6px;
      border-radius: 4px;
      background: rgba(210, 153, 34, 0.15);
      color: var(--warning);
    }
    .item-card.approval .item-badge {
      background: rgba(47, 129, 247, 0.15);
      color: var(--accent);
    }

    .item-name { 
      font-weight: 700; 
      font-size: 0.9rem; 
      margin-bottom: 2px;
      word-break: break-word;
      overflow-wrap: anywhere;
    }
    .item-sub { 
      font-size: 0.75rem; 
      color: var(--muted); 
      margin-bottom: 8px;
      word-break: break-word;
      overflow-wrap: anywhere;
    }
    .item-snippet {
      font-size: 0.8rem;
      color: var(--muted);
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      margin-bottom: 12px;
      word-break: break-word;
      overflow-wrap: anywhere;
    }
    .item-date { font-size: 0.7rem; color: var(--muted); }

    /* Approval Form */
    .approval-form {
      margin-top: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .input-label {
      font-size: 0.65rem;
      font-weight: 700;
      text-transform: uppercase;
      color: var(--muted);
    }
    .msg-box {
      background: var(--input-bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      font-size: 0.8rem;
      color: var(--text);
      white-space: pre-wrap;
      max-height: 150px;
      overflow-y: auto;
    }
    textarea {
      background: var(--input-bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      font-family: inherit;
      font-size: 0.85rem;
      color: var(--text);
      min-height: 120px;
      width: 100%;
      resize: vertical;
    }
    textarea:focus { outline: 1px solid var(--accent); }
    
    .button-row { display: flex; gap: 8px; }
    .btn {
      padding: 8px 16px;
      border-radius: 6px;
      font-size: 0.85rem;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid var(--border);
      transition: all 0.2s;
    }
    .btn-primary {
      background: var(--accent);
      color: #ffffff;
      border: none;
    }
    .btn-primary:hover { background: #1e54e6; }
    .btn-secondary {
      background: var(--surface);
      color: var(--text);
    }
    .btn-secondary:hover { background: var(--border); }

    /* Marketing View Redesign */
    .view-content { display: none; }
    .view-content.active { display: block; }
    /* Campaign Builder inputs */
    .cb-input { width:100%; box-sizing:border-box; background:var(--input-bg); border:1px solid var(--border);
      border-radius:6px; padding:9px 10px; color:var(--text); font-size:0.86rem; resize:vertical; }
    .marketing-container {
      max-width: 1400px;
      margin: 0 auto;
    }
    .marketing-grid {
      display: grid;
      grid-template-columns: 400px 1fr;
      gap: 32px;
      align-items: start;
    }
    .marketing-sidebar {
      display: flex;
      flex-direction: column;
      gap: 24px;
      position: sticky;
      top: 24px;
    }
    .marketing-main {
      display: flex;
      flex-direction: column;
      gap: 24px;
    }
    .glass-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 24px;
      box-shadow: var(--shadow);
    }
    /* Glassmorphism pass (same palette) — translucent panels over the gradient bg */
    .glass-card, .kpi-card, .chart-card, .item-card {
      background: rgba(255, 255, 255, 0.72) !important;
      backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
      border: 1px solid rgba(255, 255, 255, 0.6) !important;
      box-shadow: 0 8px 30px rgba(16, 24, 40, 0.08) !important;
      border-radius: 16px;
    }
    .kpi-card, .chart-card { transition: transform 0.18s ease, box-shadow 0.18s ease; }
    .kpi-card:hover, .chart-card:hover {
      transform: translateY(-2px);
      box-shadow: 0 14px 40px rgba(16, 24, 40, 0.13) !important;
    }
    .marketing-section h2 { 
      margin-top: 0; 
      margin-bottom: 8px; 
      font-size: 1.25rem;
      letter-spacing: -0.01em;
    }
    .marketing-section p { 
      font-size: 0.85rem; 
      color: var(--muted); 
      margin-bottom: 16px; 
    }
    
    /* Campaign Cards in Feed */
    .campaign-feed {
      display: flex;
      flex-direction: column;
      gap: 20px;
    }
    .campaign-card {
      border-left: 4px solid var(--accent);
      transition: transform 0.2s, box-shadow 0.2s;
    }
    .campaign-card:hover {
      transform: translateY(-2px);
      box-shadow: 0 12px 28px rgba(16, 24, 40, 0.10);
    }
    .campaign-card.sent { border-left-color: var(--success); }
    .campaign-card.cancelled { border-left-color: var(--danger); opacity: 0.8; }
    
    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 16px;
    }
    .card-tag {
      font-size: 0.7rem;
      font-weight: 700;
      text-transform: uppercase;
      padding: 4px 8px;
      border-radius: 4px;
      background: rgba(47, 129, 247, 0.1);
      color: var(--accent);
    }
    .campaign-card.sent .card-tag { background: rgba(35, 134, 54, 0.1); color: var(--success); }
    
    .campaign-card textarea {
      background: var(--input-bg);
      border: 1px solid var(--border);
      margin-bottom: 16px;
      font-size: 0.9rem;
      line-height: 1.5;
    }

    .status-msg {
      margin-top: 12px;
      padding: 8px 12px;
      border-radius: 6px;
      font-size: 0.85rem;
      display: none;
    }
    .status-msg.success { background: rgba(35, 134, 54, 0.15); color: var(--success); display: block; }
    .status-msg.error { background: rgba(218, 54, 51, 0.15); color: var(--danger); display: block; }

    /* Apollo CRM tab styling */
    .apollo-container {
      max-width: 1400px;
      margin: 0 auto;
    }
    .apollo-grid {
      display: grid;
      grid-template-columns: 350px 1fr;
      gap: 32px;
      align-items: start;
    }
    .apollo-sidebar {
      display: flex;
      flex-direction: column;
      gap: 20px;
      position: sticky;
      top: 24px;
      max-height: calc(100vh - 100px);
      overflow-y: auto;
      padding-right: 4px;
    }
    .apollo-sidebar::-webkit-scrollbar {
      width: 6px;
    }
    .apollo-sidebar::-webkit-scrollbar-track {
      background: transparent;
    }
    .apollo-sidebar::-webkit-scrollbar-thumb {
      background: var(--border);
      border-radius: 3px;
    }
    .apollo-sidebar::-webkit-scrollbar-thumb:hover {
      background: var(--accent);
    }
    .apollo-main {
      display: flex;
      flex-direction: column;
      gap: 20px;
    }
    .apollo-table-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px;
    }
    .apollo-lead-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 12px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      box-shadow: var(--shadow);
      transition: transform 0.2s, box-shadow 0.2s;
    }
    .apollo-lead-card:hover {
      transform: translateY(-2px);
      box-shadow: 0 4px 14px rgba(16, 24, 40, 0.08);
    }
    .lead-row {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
    }
    .lead-details {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .lead-name {
      font-size: 1.05rem;
      font-weight: 700;
      color: var(--text);
    }
    .lead-company-badge {
      display: inline-block;
      padding: 2px 6px;
      border-radius: 4px;
      background: rgba(47, 129, 247, 0.1);
      color: var(--accent);
      font-size: 0.75rem;
      font-weight: 600;
    }
    .lead-meta {
      font-size: 0.8rem;
      color: var(--muted);
    }
    .status-badge-apollo {
      font-size: 0.7rem;
      font-weight: 700;
      text-transform: uppercase;
      padding: 2px 8px;
      border-radius: 4px;
    }
    .status-fetched {
      background: rgba(210, 153, 34, 0.15);
      color: var(--warning);
      border: 1px solid rgba(210, 153, 34, 0.3);
    }
    .status-drafted {
      background: rgba(47, 129, 247, 0.15);
      color: var(--accent);
      border: 1px solid rgba(47, 129, 247, 0.3);
    }
    .status-sent {
      background: rgba(35, 134, 54, 0.15);
      color: var(--success);
      border: 1px solid rgba(35, 134, 54, 0.3);
    }
    .status-discarded {
      background: rgba(218, 54, 51, 0.15);
      color: var(--danger);
      border: 1px solid rgba(218, 54, 51, 0.3);
    }
    .lead-draft-box {
      background: var(--input-bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      margin-top: 8px;
      font-size: 0.85rem;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .btn-sm {
      padding: 6px 12px;
      font-size: 0.75rem;
    }
    /* ── Follow-up visibility: filter chips + per-contact sequence strip ── */
    .fu-filter-bar { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:16px; }
    .fu-chip {
      padding:7px 14px; border-radius:999px; border:1px solid var(--border);
      background:var(--surface); color:var(--muted); font-size:0.78rem; font-weight:600;
      cursor:pointer; display:inline-flex; align-items:center; gap:7px; transition:all .15s ease;
    }
    .fu-chip:hover { border-color:var(--accent); color:var(--accent); }
    .fu-chip.active { background:var(--accent); color:#ffffff; border-color:var(--accent); }
    .fu-chip-count {
      background:rgba(0,0,0,.08); color:inherit; border-radius:999px; padding:1px 7px;
      font-size:0.7rem; font-weight:700; min-width:18px; text-align:center;
    }
    .fu-chip.active .fu-chip-count { background:rgba(255,255,255,.28); }
    /* ── Pagination controls (Prev / 1 2 3 … / Next) ── */
    .pager { display:flex; gap:6px; flex-wrap:wrap; align-items:center; justify-content:center; margin-top:16px; }
    .pager-btn {
      min-width:34px; padding:6px 10px; border-radius:8px; border:1px solid var(--border);
      background:var(--surface); color:var(--muted); font-size:0.8rem; font-weight:600; cursor:pointer; transition:all .15s ease;
    }
    .pager-btn:hover:not(:disabled) { border-color:var(--accent); color:var(--accent); }
    .pager-btn.active { background:var(--accent); color:#ffffff; border-color:var(--accent); cursor:default; }
    .pager-btn:disabled { opacity:.45; cursor:not-allowed; }
    .pager-ellipsis { color:var(--muted); padding:0 4px; }
    .fu-strip {
      margin-top:12px; padding:12px 14px; background:rgba(47,107,255,.05);
      border:1px solid var(--border); border-radius:8px;
    }
    .fu-strip-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:9px; gap:8px; }
    .fu-strip-title { font-size:0.72rem; font-weight:800; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); }
    .fu-badge { font-size:0.72rem; font-weight:700; padding:3px 10px; border-radius:999px; background:rgba(47,107,255,.12); color:var(--accent); white-space:nowrap; }
    .fu-badge.replied { background:rgba(22,163,74,.14); color:var(--success); }
    .fu-badge.done { background:rgba(100,116,139,.16); color:var(--muted); }
    .fu-progress { display:flex; align-items:center; gap:10px; font-size:0.8rem; color:var(--text); font-weight:600; }
    .fu-dots { display:inline-flex; gap:5px; align-items:center; }
    .fu-dot { width:10px; height:10px; border-radius:50%; background:var(--border); }
    .fu-dot.on { background:var(--accent); }
    .fu-dot.on.replied { background:var(--success); }
    .fu-meta { font-size:0.76rem; color:var(--muted); margin-top:8px; display:flex; gap:16px; flex-wrap:wrap; }
    .fu-meta b { color:var(--text); font-weight:700; }
    .fu-toggle { margin-top:9px; background:none; border:none; color:var(--accent); font-size:0.74rem; font-weight:700; cursor:pointer; padding:0; }
    .fu-toggle:hover { text-decoration:underline; }
    .fu-history { display:none; margin-top:10px; border-top:1px dashed var(--border); padding-top:10px; }
    .fu-hist-item { display:flex; gap:10px; font-size:0.76rem; padding:5px 0; align-items:baseline; }
    .fu-hist-num { font-weight:800; color:var(--accent); min-width:54px; }
    .fu-hist-date { font-weight:700; color:var(--text); min-width:100px; }
    .fu-hist-subj { color:var(--muted); word-break:break-word; }

    @media (max-width: 1000px) {
      .dashboard-content, .connectors { grid-template-columns: 1fr; }
      .stats-grid { grid-template-columns: 1fr 1fr; }
    }

    /* ── Stats / Analytics screen ───────────────────────────────────── */
    .stats-page { max-width: 1120px; margin: 0 auto; }
    .kpi-title { font-size: 1.15rem; font-weight: 800; margin: 4px 0 18px; letter-spacing: -0.01em; }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 18px;
      margin-bottom: 30px;
    }
    .kpi-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      box-shadow: var(--shadow);
      display: flex;
      align-items: center;
      gap: 16px;
    }
    .kpi-icon {
      width: 48px; height: 48px;
      border-radius: 12px;
      display: grid; place-items: center;
      font-size: 1.15rem;
      flex-shrink: 0;
    }
    .kpi-meta { display: flex; flex-direction: column; min-width: 0; }
    .kpi-label { font-size: 0.78rem; color: var(--muted); font-weight: 600; }
    .kpi-value { font-size: 2rem; font-weight: 800; letter-spacing: -0.03em; line-height: 1.1; color: var(--text); }
    .kpi-sub { font-size: 0.72rem; color: var(--muted); margin-top: 2px; }
    .chart-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 24px;
      box-shadow: var(--shadow);
      margin-bottom: 24px;
    }
    .chart-head { font-size: 1.05rem; font-weight: 800; margin-bottom: 4px; letter-spacing: -0.01em; }
    .chart-legend { display: flex; flex-wrap: wrap; gap: 18px; margin: 6px 0 22px; font-size: 0.78rem; color: var(--muted); }
    .chart-legend span { display: inline-flex; align-items: center; gap: 6px; }
    .dot { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
    .bars { display: flex; align-items: flex-end; gap: 14px; height: 210px; padding-top: 8px; }
    .bar-col { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 8px; height: 100%; justify-content: flex-end; }
    .bar { width: 100%; max-width: 64px; border-radius: 8px 8px 0 0; min-height: 3px; transition: height 0.5s ease; }
    .bar-val { font-size: 0.85rem; font-weight: 700; color: var(--text); }
    .bar-label { font-size: 0.7rem; color: var(--muted); text-align: center; white-space: nowrap; }
    @media (max-width: 820px) { .kpi-grid { grid-template-columns: 1fr 1fr; } }

    /* ── Toast notifications ───────────────────────────────────────── */
    #toast-container {
      position: fixed; top: 18px; right: 18px; z-index: 9999;
      display: flex; flex-direction: column; gap: 10px; pointer-events: none;
    }
    .toast {
      pointer-events: auto;
      min-width: 260px; max-width: 380px;
      padding: 12px 14px; border-radius: 10px;
      background: var(--surface); color: var(--text);
      border: 1px solid var(--border); border-left: 4px solid var(--accent);
      box-shadow: 0 10px 30px rgba(16, 24, 40, 0.18);
      font-size: 0.88rem; display: flex; align-items: center; gap: 10px;
      animation: toastIn 0.22s ease;
    }
    .toast.success { border-left-color: var(--success); }
    .toast.success .toast-ico { color: var(--success); }
    .toast.error   { border-left-color: var(--danger); }
    .toast.error .toast-ico   { color: var(--danger); }
    .toast.info    { border-left-color: var(--accent); }
    .toast.info .toast-ico    { color: var(--accent); }
    .toast.loading { border-left-color: var(--warning); }
    .toast.loading .toast-ico { color: var(--warning); }
    .toast.hide { animation: toastOut 0.2s ease forwards; }
    @keyframes toastIn  { from { transform: translateX(24px); opacity: 0; } to { transform: none; opacity: 1; } }
    @keyframes toastOut { to { transform: translateX(24px); opacity: 0; } }
  </style>
</head>
<body>
  <div class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <div class="brand-logo"><i class="fas fa-paper-plane"></i></div>
        <div>
          <div class="brand-name">AI Email Agent</div>
          <div class="brand-sub">human-in-the-loop outreach</div>
        </div>
      </div>
      <nav class="side-nav">
        <div class="nav-group-label">Overview</div>
        <button class="nav-tab active" data-target="stats-view">Dashboard<span class="nav-hint">Overview &amp; open stats</span></button>
        <div class="nav-group-label">Workflow</div>
        <button class="nav-tab" data-target="campaign-view">1 &middot; Campaign Builder<span class="nav-hint">Form + docs &rarr; AI email</span></button>
        <button class="nav-tab" data-target="apollo-view">2 &middot; Leads &amp; Send<span class="nav-hint">HubSpot leads &middot; send</span></button>
        <button class="nav-tab" data-target="dashboard-view">3 &middot; Reply Inbox<span class="nav-hint">Approve AI replies</span></button>
        <!-- LinkedIn tabs hidden: LinkedIn flow disabled (see LINKEDIN_ENABLED). Remove display:none to restore. -->
        <button class="nav-tab" data-target="linkedin-pipeline-view" style="display:none;">LinkedIn Pipeline</button>
        <button class="nav-tab" data-target="marketing-view" style="display:none;">LinkedIn Agent</button>
      </nav>
    </aside>

  <main>
    <div id="dashboard-view" class="view-content">
      <!-- Connectors Section -->
      <section class="connectors">
        <div class="connector-card">
          <div class="connector-header">
            <div class="connector-info">
              <div class="connector-icon" style="background: #ea4335;">G</div>
              <div class="connector-name">Gmail</div>
            </div>
            <span class="status-badge">Connected</span>
          </div>
          <p class="connector-desc">Read inbound replies - send approved drafts</p>
          <div class="connector-meta">Account: team@mydriverbook.com</div>
          <button class="disconnect-btn">Disconnect</button>
        </div>
        <!-- OneDrive and LinkedIn connectors are not in use (OneDrive disabled; LinkedIn disabled) — hidden.
        <div class="connector-card">
          <div class="connector-header">
            <div class="connector-info">
              <div class="connector-icon" style="background: #00a4ef;">S</div>
              <div class="connector-name">OneDrive</div>
            </div>
            <span class="status-badge">Connected</span>
          </div>
          <p class="connector-desc">Marketing & product context as grounding</p>
          <div class="connector-meta">Folder: /Marketing Campaigns</div>
          <button class="disconnect-btn">Disconnect</button>
        </div>
        <div class="connector-card">
          <div class="connector-header">
            <div class="connector-info">
              <div class="connector-icon" style="background: #0a66c2;">L</div>
              <div class="connector-name">LinkedIn</div>
            </div>
            <span class="status-badge">Connected</span>
          </div>
          <p class="connector-desc">Context & profiles - post content</p>
          <div class="connector-meta">Profile: DriverBook Team</div>
          <button class="disconnect-btn">Disconnect</button>
        </div>
        -->
      </section>

      <!-- Stats Section -->
      <section class="stats-grid" id="stats-container">
        <div class="stat-tile">
          <div class="stat-label">Awaiting Reply</div>
          <div class="stat-value" id="stat-pending">0</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">Replies Sent</div>
          <div class="stat-value" id="stat-replied" style="color: var(--success);">0</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">Discarded</div>
          <div class="stat-value" id="stat-cancelled" style="color: var(--danger);">0</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">Events Recorded</div>
          <div class="stat-value" id="stat-events">0</div>
        </div>
      </section>

      <!-- Main Dashboard Grid -->
      <div class="dashboard-content">
        <!-- Pipeline Column -->
        <div class="column">
          <div class="column-header">
            <div class="column-title">Pipeline</div>
            <div class="column-count" id="pipeline-count">0 Items</div>
          </div>
          <div class="item-list" id="pipeline-list"></div>
          <div id="pipeline-pager" class="pager"></div>
        </div>

        <!-- Approval Column -->
        <div class="column">
          <div class="column-header">
            <div class="column-title">Human Approval Queue</div>
            <div class="column-count" id="approval-count">0 Pending</div>
          </div>
          <div class="item-list" id="approval-list"></div>
          <div id="approval-pager" class="pager"></div>
        </div>
      </div>
    </div>

    <!-- LinkedIn Pipeline View -->
    <div id="linkedin-pipeline-view" class="view-content">
      <section class="stats-grid" id="linkedin-stats-container" style="grid-template-columns: repeat(3, 1fr);">
        <div class="stat-tile">
          <div class="stat-label">DMs Sent (Marketing Agent)</div>
          <div class="stat-value" id="li-stat-sent">0</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">Replied</div>
          <div class="stat-value" id="li-stat-replied">0</div>
        </div>
        <div class="stat-tile">
          <div class="stat-label">Pending Approval</div>
          <div class="stat-value" id="li-stat-queue">0</div>
        </div>
      </section>

      <div class="dashboard-content">
        <div class="column">
          <div class="column-header">
            <div class="column-title">LinkedIn Replies</div>
            <div class="column-count" id="linkedin-pipeline-count">0 Items</div>
          </div>
          <div class="item-list" id="linkedin-pipeline-list"></div>
        </div>

        <div class="column">
          <div class="column-header">
            <div class="column-title">LinkedIn Human Approval Queue</div>
            <div class="column-count" id="linkedin-approval-count">0 Pending</div>
          </div>
          <div class="item-list" id="linkedin-approval-list"></div>
        </div>
      </div>
    </div>

    <!-- Marketing/Prompt View -->
    <div id="marketing-view" class="view-content">
      <div class="marketing-container">
        <div class="marketing-grid">
          <!-- Sidebar: Inputs and Prompt -->
          <div class="marketing-sidebar">
            <div class="marketing-section glass-card">
              <h2><i class="fas fa-magic"></i> New Campaign</h2>
              <p>Enter product details and target profile.</p>
              <div class="approval-form">
                <label class="input-label">Product Description</label>
                <textarea id="manual-marketing-description" placeholder="Describe the product..." style="min-height: 120px;"></textarea>
                
                <label class="input-label" style="margin-top: 10px;"> Search Keyword</label>
                <input type="text" id="apollo-mkt-keyword" placeholder="Domain keyword (e.g. trucking, fleet, logistics)" value="trucking, fleet, logistics, transportation, carrier, freight, motor carrier, owner operator, owner-operator, fleet management, last mile delivery, courier, cargo, hauling, 3PL, third party logistics, supply chain, commercial vehicles, semi truck, box truck, trucking company, freight carrier, dispatch, CDL, transport, haulage, intermodal, drayage, refrigerated trucking, flatbed, dry van, LTL, FTL, fleet operations, delivery service, distribution, warehousing, expedited freight, regional carrier, long haul, OTR, trucking fleet, commercial fleet, transportation company, logistics company, freight brokerage, food distribution, construction fleet, oilfield services, waste management fleet" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; color: var(--text); margin-bottom: 8px; width: 100%; box-sizing: border-box;">

                <label class="input-label">Target Roles (comma-separated)</label>
                <input type="text" id="apollo-mkt-roles" placeholder="Fleet Manager, Safety Manager, Dispatcher..." value="Fleet Manager, Owner Operator, Safety Manager, Compliance Manager, Operations Manager, Dispatcher, Transportation Manager, Director of Safety, Director of Operations, VP of Operations, Fleet Operations Manager, Director of Fleet, Logistics Manager, Terminal Manager" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; color: var(--text); margin-bottom: 8px; width: 100%; box-sizing: border-box;">

                <div style="margin-bottom:15px;">
                  <label class="input-label">Fetch Count</label>
                  <input type="number" id="apollo-mkt-fetch-count" value="10" min="1" max="10000" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; color: var(--text); width: 100%; box-sizing: border-box;">
                  <div style="font-size: 0.7rem; color: var(--muted); margin-top: 4px;">
                    Max LinkedIn contacts to fetch via Apify for this campaign.
                  </div>
                </div>

                <button id="generate-manual-marketing" class="btn btn-primary" style="width: 100%;">
                  Generate Campaign
                </button>
              </div>
            </div>

            <div class="marketing-section glass-card">
              <h2><i class="fas fa-cog"></i> Linkedin System prompt</h2>
              <p>Adjust the AI's core persona and rules.</p>
              <div class="approval-form">
                <textarea id="marketing-prompt-textarea" placeholder="System prompt..." style="min-height: 150px; font-size: 0.8rem;"></textarea>
                <button id="save-marketing-prompt" class="btn btn-secondary" style="width: 100%;">
                  Save Settings
                </button>
                <div id="marketing-status" class="status-msg"></div>
              </div>
            </div>
          </div>

          <!-- Main Area: Campaign Feed -->
          <div class="marketing-main">
            <div class="column-header">
              <div class="column-title">Campaign History Feed</div>
              <div id="manual-marketing-status" class="status-msg" style="margin: 0;"></div>
            </div>
            <div class="campaign-feed" id="campaign-history-feed">
              <!-- Empty State -->
              <div id="feed-empty-state" style="text-align: center; padding: 60px; color: var(--muted);">
                <i class="fas fa-paper-plane" style="font-size: 3rem; margin-bottom: 16px; opacity: 0.2;"></i>
                <p>No campaigns generated yet.<br>Use the sidebar to start a new one.</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Apollo CRM View -->
    <div id="apollo-view" class="view-content">
      <div class="apollo-container">
        <!-- CRM Stats Dashboard Scorecard -->
        <section class="stats-grid" style="margin-bottom: 24px; display: grid; grid-template-columns: repeat(3, 1fr); gap: 20px;">
          <div class="stat-card" style="border-top: 4px solid var(--accent); background: var(--card); border-radius: var(--radius); padding: 20px; border-left: 1px solid var(--border); border-right: 1px solid var(--border); border-bottom: 1px solid var(--border);">
            <div class="stat-value" id="apollo-stat-total" style="font-size: 2rem; font-weight: 800; color: var(--text);">0</div>
            <div class="stat-label" style="color: var(--muted); font-size: 0.85rem; font-weight: 600; margin-top: 4px;"><i class="fas fa-users" style="margin-right: 6px; color: var(--accent);"></i> Total Enriched Leads</div>
          </div>
          <div class="stat-card" style="border-top: 4px solid var(--success); background: var(--card); border-radius: var(--radius); padding: 20px; border-left: 1px solid var(--border); border-right: 1px solid var(--border); border-bottom: 1px solid var(--border);">
            <div class="stat-value" id="apollo-stat-sent" style="font-size: 2rem; font-weight: 800; color: var(--text);">0</div>
            <div class="stat-label" style="color: var(--muted); font-size: 0.85rem; font-weight: 600; margin-top: 4px;"><i class="fas fa-paper-plane" style="margin-right: 6px; color: var(--success);"></i> Sent Campaigns</div>
          </div>
          <div class="stat-card" style="border-top: 4px solid var(--danger); background: var(--card); border-radius: var(--radius); padding: 20px; border-left: 1px solid var(--border); border-right: 1px solid var(--border); border-bottom: 1px solid var(--border);">
            <div class="stat-value" id="apollo-stat-discarded" style="font-size: 2rem; font-weight: 800; color: var(--text);">0</div>
            <div class="stat-label" style="color: var(--muted); font-size: 0.85rem; font-weight: 600; margin-top: 4px;"><i class="fas fa-trash-alt" style="margin-right: 6px; color: var(--danger);"></i> Discarded Leads</div>
          </div>
        </section>

        <div class="apollo-grid">
          <!-- Sidebar: Control Panel -->
          <div class="apollo-sidebar">
            <!-- HubSpot is the active lead source (replaces the Apify Lead Finder). -->
            <div class="marketing-section glass-card">
              <h2><i class="fas fa-database"></i>  HubSpot Leads</h2>
              <p>Leads auto-sync from your HubSpot CRM — up to 500 contacts/day. Drafts are generated automatically; review and send them below.</p>
              <div class="approval-form">
                <button id="hubspot-sync-btn" class="btn btn-primary" style="width:100%;">
                  Sync 500 from HubSpot now
                </button>
                <div id="hubspot-sync-status" class="status-msg" style="display:none; font-size:0.8rem; margin-top:8px;"></div>
              </div>
            </div>

            <!-- Legacy Apify Lead Finder — hidden (lead source is HubSpot). To restore: set APIFY_ENABLED=true and remove display:none below. -->
            <div class="marketing-section glass-card" style="display:none;">
              <h2><i class="fas fa-search"></i>  Lead Finder</h2>
              <p>Search and enrich targets matching your ideal trucking & fleet profile.</p>
              
              <div class="approval-form">
                <label class="input-label">Domain Keywords</label>
                <input type="text" id="apollo-keyword" value="trucking, fleet, logistics, transportation, carrier, freight, motor carrier, owner operator, owner-operator, fleet management, last mile delivery, courier, cargo, hauling, 3PL, third party logistics, supply chain, commercial vehicles, semi truck, box truck, trucking company, freight carrier, dispatch, CDL, transport, haulage, intermodal, drayage, refrigerated trucking, flatbed, dry van, LTL, FTL, fleet operations, delivery service, distribution, warehousing, expedited freight, regional carrier, long haul, OTR, trucking fleet, commercial fleet, transportation company, logistics company, freight brokerage, food distribution, construction fleet, oilfield services, waste management fleet" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; color: var(--text); width: 100%; box-sizing: border-box; font-size: 0.85rem; margin-bottom: 10px;">
                
                <label class="input-label">Target Roles (comma-separated)</label>
                <textarea id="apollo-roles" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px; color: var(--text); font-size: 0.8rem; width: 100%; box-sizing: border-box; min-height: 100px; line-height: 1.4; resize: vertical; margin-bottom: 10px;">Fleet Manager, Owner Operator, Safety Manager, Compliance Manager, Operations Manager, Dispatcher, Transportation Manager, Director of Safety, Director of Operations, VP of Operations, Fleet Operations Manager, Director of Fleet, Logistics Manager, Terminal Manager</textarea>
                
                <div style="margin-top: 10px;">
                  <label class="input-label">Fetch Count</label>
                  <input type="number" id="apollo-fetch-count" value="100" min="1" max="10000" style="background: var(--input-bg); border: 1px solid var(--border); border-radius: 6px; padding: 8px; color: var(--text); width: 100%; box-sizing: border-box;">
                  <div style="font-size: 0.7rem; color: var(--muted); margin-top: 4px;">
                    Max number of leads Apify will return for this run.
                  </div>
                </div>

                <button id="fetch-apollo-btn" class="btn btn-primary" style="width: 100%; margin-top: 15px;">
                  Find & Enrich Leads
                </button>
                <div id="apollo-fetch-status" class="status-msg" style="display: none; font-size: 0.8rem;"></div>
              </div>
            </div>

            <!-- System Prompt moved to the new "Campaign Builder" tab. -->
          </div>

          <!-- Main Panel: Contacts & CRM -->
          <div class="apollo-main">
            <div class="column-header">
              <div class="column-title">Prospect Database</div>
              <div class="column-count" id="apollo-contacts-count">0 Leads</div>
            </div>

            <!-- One editable campaign message, sent to every lead with name/company merged per email. -->
            <div id="campaign-preview-panel" style="margin-bottom:20px;">
              <div style="background:var(--surface); border:1px solid var(--border); border-radius:var(--radius); padding:20px;">

                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; padding-bottom:12px; border-bottom:1px solid var(--border);">
                  <div>
                    <div style="font-size:0.72rem; font-weight:800; text-transform:uppercase; letter-spacing:.06em; color:var(--muted);">
                      <i class="fas fa-envelope-open-text" style="color:var(--accent); margin-right:6px;"></i>Campaign Message
                    </div>
                    <div id="preview-lead-count" style="font-size:0.78rem; color:var(--muted); margin-top:3px;"></div>
                  </div>
                  <button id="regenerate-preview-btn" class="btn btn-secondary btn-sm" style="font-size:0.74rem;">
                    <i class="fas fa-sync"></i> Regenerate
                  </button>
                </div>

                <div id="preview-loading" style="text-align:center; padding:28px 0; color:var(--muted);">
                  <i class="fas fa-spinner fa-spin" style="font-size:1.4rem; display:block; margin-bottom:10px;"></i>
                  <span style="font-size:0.84rem;">Generating campaign preview…</span>
                </div>

                <div id="preview-content" style="display:none;">
                  <div style="margin-bottom:12px;">
                    <label class="input-label">Subject Line</label>
                    <input type="text" id="preview-subject"
                      style="margin-top:4px; width:100%; box-sizing:border-box; background:var(--input-bg); border:1px solid var(--border); border-radius:6px; padding:10px; color:var(--text); font-size:0.9rem; font-weight:600;">
                  </div>
                  <div>
                    <label class="input-label">Email Body</label>
                    <textarea id="preview-body" style="margin-top:4px; min-height:220px; font-size:0.84rem; line-height:1.55;"></textarea>
                  </div>
                  <div style="margin-top:12px; padding:9px 12px; background:rgba(47,129,247,.05); border:1px solid rgba(47,129,247,.15); border-radius:6px; font-size:0.74rem; color:var(--muted);">
                    <i class="fas fa-info-circle" style="color:var(--accent); margin-right:6px;"></i>
                    This one message is sent to every lead. Use <b>{first_name}</b> and <b>{company}</b> — they're filled in per recipient automatically (a neutral word is used if unknown).
                  </div>
                  <div style="margin-top:16px;">
                    <button id="send-all-btn" class="btn btn-primary" style="width:100%; font-size:0.9rem; padding:11px 16px;">
                      <i class="fas fa-paper-plane"></i>&nbsp; <span id="send-all-btn-label">Send Campaign to All Leads</span>
                    </button>
                  </div>
                </div>

                <!-- Live send logs (shown once Send is clicked) -->
                <div id="send-all-logs-section" style="display:none; margin-top:18px;">
                  <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:7px;">
                    <label class="input-label">Send Progress</label>
                    <span id="send-all-summary" style="font-size:0.74rem; color:var(--muted);"></span>
                  </div>
                  <div id="send-all-log-output"
                    style="background:var(--input-bg); border:1px solid var(--border); border-radius:6px; padding:12px;
                           font-family:monospace; font-size:0.72rem; max-height:260px; overflow-y:auto; line-height:1.9;"></div>
                </div>

              </div>
            </div>

            <!-- Follow-up visibility filters: scan who got nudges / who's scheduled / who replied. -->
            <div class="fu-filter-bar" id="apollo-filter-bar">
              <button class="fu-chip active" data-filter="all" onclick="setApolloFilter('all', this)">All <span class="fu-chip-count" id="fc-all">0</span></button>
              <button class="fu-chip" data-filter="followed" onclick="setApolloFilter('followed', this)"><i class="fas fa-rotate"></i> Followed up <span class="fu-chip-count" id="fc-followed">0</span></button>
              <button class="fu-chip" data-filter="scheduled" onclick="setApolloFilter('scheduled', this)"><i class="fas fa-clock"></i> Next scheduled <span class="fu-chip-count" id="fc-scheduled">0</span></button>
              <button class="fu-chip" data-filter="replied" onclick="setApolloFilter('replied', this)"><i class="fas fa-reply"></i> Replied <span class="fu-chip-count" id="fc-replied">0</span></button>
              <button class="fu-chip" data-filter="opened" onclick="setApolloFilter('opened', this)"><i class="fas fa-eye"></i> Opened <span class="fu-chip-count" id="fc-opened">0</span></button>
            </div>

            <div id="apollo-contacts-list" style="display: flex; flex-direction: column; gap: 15px;">
              <!-- Lead Cards go here -->
              <div id="apollo-empty-state" style="text-align: center; padding: 60px; color: var(--muted); background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);">
                <i class="fas fa-users" style="font-size: 3rem; margin-bottom: 16px; opacity: 0.2;"></i>
                <p id="apollo-empty-text">No leads yet.<br>Use "Sync 500 from HubSpot now" (left) to pull contacts.</p>
              </div>
            </div>
            <div id="apollo-pager" class="pager"></div>
          </div>
        </div>
      </div>
    </div>

    <!-- Campaign Builder View -->
    <div id="campaign-view" class="view-content">
      <div class="stats-page">
        <h2 class="kpi-title">Campaign Builder</h2>
        <p style="color:var(--muted); margin-top:-6px; margin-bottom:18px; font-size:0.88rem;">
          Build the campaign email from any of: a form, uploaded documents, or the system prompt
          (at least one is needed). <b>Form + documents take priority</b>; the system prompt sets the tone.
        </p>

        <div class="chart-card" style="margin-bottom:18px;">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <div class="chart-head">1 &middot; Campaign details (form)</div>
            <button class="btn btn-secondary btn-sm" style="font-size:0.72rem;" onclick="cbClearForm()">Clear</button>
          </div>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-top:10px;">
            <div><label class="input-label">Company / Product</label>
              <input type="text" id="cb-company" class="cb-input" placeholder="e.g. DriverBook"></div>
            <div><label class="input-label">Sender name</label>
              <input type="text" id="cb-sender" class="cb-input" placeholder="e.g. DriverBook Team"></div>
          </div>
          <div style="margin-top:10px;"><label class="input-label">Product / Offering</label>
            <input type="text" id="cb-product" class="cb-input" placeholder="e.g. AI fleet-management & compliance platform"></div>
          <div style="margin-top:10px;"><label class="input-label">Campaign goal</label>
            <input type="text" id="cb-goal" class="cb-input" placeholder="e.g. Book a 15-min demo with fleet operators"></div>
          <div style="margin-top:10px;"><label class="input-label">Value propositions</label>
            <textarea id="cb-valueprops" class="cb-input" style="min-height:70px;" placeholder="Key benefits to highlight..."></textarea></div>
        </div>

        <div class="chart-card" style="margin-bottom:18px;">
          <div class="chart-head">2 &middot; Documents &amp; Links</div>
          <p style="color:var(--muted); font-size:0.82rem; margin:6px 0 10px;">
            Upload product sheets, brochures or case studies — proof points are extracted for the email.</p>
          <input type="file" id="cb-file" accept=".pdf,.docx,.txt,.md" onchange="cbUpload(this)" style="font-size:0.82rem;">
          <div id="cb-upload-status" class="status-msg" style="display:none; margin-top:8px;"></div>
          <div style="display:flex; gap:8px; margin-top:14px;">
            <input type="url" id="cb-link" class="cb-input" placeholder="https://example.com  (crawls the page + its same-site links)" style="flex:1;">
            <button class="btn btn-secondary" style="white-space:nowrap;" onclick="cbAddLink()">Add link</button>
          </div>
          <div id="cb-link-status" class="status-msg" style="display:none; margin-top:8px;"></div>
          <div id="cb-docs" style="margin-top:14px;"></div>
        </div>

        <div class="chart-card" style="margin-bottom:18px;">
          <div class="chart-head">3 &middot; System prompt (tone &amp; rules)</div>
          <p style="color:var(--muted); font-size:0.82rem; margin:6px 0 10px;">
            Pre-filled with the default. Edit to change the persona/tone. Optional.</p>
          <textarea id="cb-prompt" class="cb-input" style="min-height:200px; font-size:0.82rem; line-height:1.45;"></textarea>
        </div>

        <div class="chart-card">
          <div class="chart-head">4 &middot; Generate &amp; save</div>
          <button id="cb-generate-btn" class="btn btn-primary" style="margin-top:10px;" onclick="cbGenerate()">
            <i class="fas fa-wand-magic-sparkles"></i>&nbsp; Generate Campaign
          </button>
          <div id="cb-generate-status" class="status-msg" style="display:none; margin-top:8px;"></div>
          <div id="cb-result" style="display:none; margin-top:16px;">
            <label class="input-label">Subject Line</label>
            <input type="text" id="cb-subject" class="cb-input" style="font-weight:600; margin-top:4px;">
            <label class="input-label" style="margin-top:12px; display:block;">Email Body</label>
            <textarea id="cb-body" class="cb-input" style="min-height:240px; margin-top:4px; line-height:1.55;"></textarea>
            <div style="margin-top:10px; padding:9px 12px; background:rgba(47,129,247,.05); border:1px solid rgba(47,129,247,.15); border-radius:6px; font-size:0.74rem; color:var(--muted);">
              <i class="fas fa-info-circle" style="color:var(--accent); margin-right:6px;"></i>
              Uses <b>{first_name}</b> and <b>{company}</b> tokens. Saved here, then sent from
              <b>Email Agent &rarr; Send Campaign to All</b>.
            </div>
            <button id="cb-save-btn" class="btn btn-secondary" style="margin-top:12px;" onclick="cbSaveCampaign()">
              Save Campaign
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Stats / Analytics View (default landing screen) -->
    <div id="stats-view" class="view-content active">
      <div class="stats-page">
        <h2 class="kpi-title">Main Stat board</h2>
        <div class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(47,107,255,.12); color:var(--accent);"><i class="fas fa-users"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Total Leads</div><div class="kpi-value" id="kpi-total">0</div><div class="kpi-sub">in your CRM</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(47,107,255,.12); color:var(--accent);"><i class="fas fa-paper-plane"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Sent Campaigns</div><div class="kpi-value" id="kpi-sent">0</div><div class="kpi-sub">contacts emailed</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(22,163,74,.12); color:var(--success);"><i class="fas fa-reply"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Replied</div><div class="kpi-value" id="kpi-replied">0</div><div class="kpi-sub">responses received</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(22,163,74,.12); color:var(--success);"><i class="fas fa-chart-line"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Reply Rate</div><div class="kpi-value" id="kpi-replyrate">0%</div><div class="kpi-sub">replied / sent</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(217,119,6,.12); color:var(--warning);"><i class="fas fa-hourglass-half"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Pending Approval</div><div class="kpi-value" id="kpi-pending">0</div><div class="kpi-sub">awaiting your review</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(47,107,255,.12); color:var(--accent);"><i class="fas fa-rotate"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Follow-ups Sent</div><div class="kpi-value" id="kpi-followups">0</div><div class="kpi-sub">automatic 3-day nudges</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(124,58,237,.12); color:#7c3aed;"><i class="fas fa-eye"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Email Opens</div><div class="kpi-value" id="kpi-opens">0</div><div class="kpi-sub">unique opens (first open per email)</div></div>
          </div>
          <div class="kpi-card">
            <div class="kpi-icon" style="background:rgba(124,58,237,.12); color:#7c3aed;"><i class="fas fa-envelope-open-text"></i></div>
            <div class="kpi-meta"><div class="kpi-label">Open Rate</div><div class="kpi-value" id="kpi-openrate">0%</div><div class="kpi-sub">opened / tracked sent</div></div>
          </div>
        </div>

        <div class="chart-card">
          <div class="chart-head">Sent vs Not Sent</div>
          <div class="chart-legend">
            <span><i class="dot" style="background:var(--warning);"></i> Not sent</span>
            <span><i class="dot" style="background:var(--accent);"></i> Sent</span>
            <span><i class="dot" style="background:#7c3aed;"></i> Opened</span>
            <span><i class="dot" style="background:var(--success);"></i> Replied</span>
            <span><i class="dot" style="background:var(--danger);"></i> Discarded</span>
          </div>
          <div class="bars" id="status-bars"></div>
        </div>

        <div class="chart-card">
          <div class="chart-head">Emails Sent</div>
          <div class="chart-legend"><span><i class="dot" style="background:var(--accent);"></i> per day (last 14 days)</span></div>
          <div class="bars" id="day-bars"></div>
        </div>
      </div>
    </div>
  </main>
  </div>

  <script>
    const pipelineList = document.getElementById("pipeline-list");
    const approvalList = document.getElementById("approval-list");
    const marketingTextarea = document.getElementById("marketing-prompt-textarea");
    const saveMarketingBtn = document.getElementById("save-marketing-prompt");
    const marketingStatus = document.getElementById("marketing-status");
    
    const manualMarketingDescription = document.getElementById("manual-marketing-description");
    const generateManualMarketingBtn = document.getElementById("generate-manual-marketing");
    const manualMarketingStatus = document.getElementById("manual-marketing-status");

    // Tab Switching
    document.querySelectorAll(".nav-tab").forEach(tab => {
      tab.addEventListener("click", () => {
        if (!tab.dataset.target) return;
        document.querySelectorAll(".nav-tab").forEach(t => t.classList.remove("active"));
        document.querySelectorAll(".view-content").forEach(v => v.classList.remove("active"));
        tab.classList.add("active");
        document.getElementById(tab.dataset.target).classList.add("active");
        if (tab.dataset.target === "marketing-view") {
          loadMarketingPrompt();
          loadMarketingHistory();
        }
        if (tab.dataset.target === "campaign-view") {
          loadCampaignBuilder();
        }
        if (tab.dataset.target === "apollo-view") {
          loadApolloContacts();
          loadHubspotStatus();
          // Show the single campaign message; auto-generate it once if empty.
          const pv = document.getElementById("preview-body");
          if (pv && !pv.value.trim()) {
            loadCampaignPreview();
          } else {
            document.getElementById("campaign-preview-panel").style.display = "block";
          }
        }
        if (tab.dataset.target === "stats-view") {
          loadStats();
        }
      });
    });

    function formatTime(ts) {
      if (!ts) return "";
      const d = new Date(ts * 1000);
      return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + " · " + d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    }

    function escapeHtml(v) {
      return String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
    }

    // Toast notifications (react-toastify style). Returns a handle so a
    // "loading" toast can be updated in place and closed when work finishes.
    const TOAST_ICONS = { success: "fa-circle-check", error: "fa-circle-exclamation",
                          info: "fa-circle-info", loading: "fa-spinner fa-spin" };
    function showToast(message, type = "info", opts = {}) {
      let c = document.getElementById("toast-container");
      if (!c) { c = document.createElement("div"); c.id = "toast-container"; document.body.appendChild(c); }
      const el = document.createElement("div");
      const render = (msg, t) => {
        el.className = "toast " + t;
        el.innerHTML = `<i class="fas ${TOAST_ICONS[t] || TOAST_ICONS.info} toast-ico"></i><span>${escapeHtml(msg)}</span>`;
      };
      render(message, type);
      c.appendChild(el);
      let timer = null;
      const close = () => { el.classList.add("hide"); setTimeout(() => el.remove(), 220); };
      const arm = (t) => { if (timer) clearTimeout(timer); if (t > 0) timer = setTimeout(close, t); };
      arm(opts.duration != null ? opts.duration : (type === "loading" ? 0 : 4000));  // loading stays until closed
      return {
        update: (msg, t) => { render(msg, t || type); },
        success: (msg) => { render(msg, "success"); arm(4000); },
        error: (msg) => { render(msg, "error"); arm(5000); },
        info: (msg) => { render(msg, "info"); arm(4000); },
        close,
      };
    }

    function createPipelineCard(item) {
      return `
        <div class="item-card pipeline">
          <div class="item-badge">Shared working here</div>
          <div class="item-name">${escapeHtml(item.sender)}</div>
          <div class="item-sub">${escapeHtml(item.subject)}</div>
          <div class="item-snippet">${escapeHtml(item.body)}</div>
          <div class="item-date">Last touch: ${formatTime(item.created_at)}</div>
        </div>
      `;
    }

    function createApprovalCard(item) {
      // Optional "Your original campaign" panel — only shown when the inbound
      // is a reply to an Apollo CRM campaign (original_campaign is populated).
      let originalCampaignHtml = "";
      if (item.original_campaign && (item.original_campaign.subject || item.original_campaign.body)) {
        const oc = item.original_campaign;
        const recipient = oc.name ? `${oc.name}${oc.company ? ' · ' + oc.company : ''}` : (oc.company || '');
        originalCampaignHtml = `
          <div class="input-label" style="display:flex; align-items:center; gap:6px;">
            <i class="fas fa-paper-plane" style="color:var(--accent);"></i>
            Your original campaign${recipient ? ' → ' + escapeHtml(recipient) : ''}
          </div>
          <div class="msg-box" style="border-left:3px solid var(--accent);">
            <div style="font-weight:600; margin-bottom:6px; color:var(--accent);">${escapeHtml(oc.subject || '(no subject)')}</div>
            <div style="white-space:pre-wrap;">${escapeHtml(oc.body || '')}</div>
          </div>
        `;
      }
      return `
        <div class="item-card approval" data-id="${item.id}">
          <div class="item-name">${escapeHtml(item.sender)}</div>
          <div class="item-sub">${escapeHtml(item.subject)}</div>
          <div class="approval-form">
            ${originalCampaignHtml}
            <div class="input-label">Incoming Message</div>
            <div class="msg-box">${escapeHtml(item.body)}</div>
            <div class="input-label">AI Draft Response</div>
            <textarea data-draft>${escapeHtml(item.draft)}</textarea>
            <div class="button-row">
              <button class="btn btn-primary" onclick="decide('${item.id}', 'reply', this)">Approve & Send</button>
              <button class="btn btn-secondary" onclick="decide('${item.id}', 'cancel', this)">Discard</button>
            </div>
          </div>
        </div>
      `;
    }

    // ── Reusable pagination control (Prev / 1 2 3 … / Next), 20 per page ──
    const PAGE_SIZE = 20;
    function _pageWindow(page, total) {
      const set = new Set([1, total, page, page - 1, page + 1]);
      const arr = [...set].filter(p => p >= 1 && p <= total).sort((a, b) => a - b);
      const out = []; let prev = 0;
      arr.forEach(p => { if (p - prev > 1) out.push("..."); out.push(p); prev = p; });
      return out;
    }
    function buildPager(page, totalPages, fnName) {
      if (totalPages <= 1) return "";   // nothing to page through
      let html = '<button class="pager-btn" ' + (page <= 1 ? "disabled" : "") + ' onclick="' + fnName + '(' + (page - 1) + ')">Prev</button>';
      _pageWindow(page, totalPages).forEach(p => {
        html += (p === "...")
          ? '<span class="pager-ellipsis">…</span>'
          : '<button class="pager-btn ' + (p === page ? "active" : "") + '" onclick="' + fnName + '(' + p + ')">' + p + '</button>';
      });
      html += '<button class="pager-btn" ' + (page >= totalPages ? "disabled" : "") + ' onclick="' + fnName + '(' + (page + 1) + ')">Next</button>';
      return html;
    }

    let _pipelineItems = [];
    let _pipelinePage = 1;

    async function loadItems() {
      try {
        const [itemsRes, statsRes] = await Promise.all([
          fetch("/api/items"),
          fetch("/api/stats"),
        ]);
        const data = await itemsRes.json();
        const stats = await statsRes.json();
        const items = data.items || [];

        // Update Stats
        const _setStat = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
        const repliedN = stats.replied || 0;
        const cancelledN = stats.cancelled || 0;
        // "Awaiting Reply" (stat-pending) is updated separately by
        // updateAwaitingReply() on a slow poll — it's a CRM-wide count, too
        // heavy to recompute on this 3s loop.
        _setStat("stat-replied", repliedN);                     // Replies Sent
        _setStat("stat-cancelled", cancelledN);                 // Discarded
        _setStat("stat-events", repliedN + cancelledN);         // Events Recorded = sent + discarded

        document.getElementById("pipeline-count").textContent = items.length + " Items";
        document.getElementById("approval-count").textContent = items.length + " Pending";

        _pipelineItems = items;
        renderPipelineLists();
      } catch (e) { console.error(e); }
    }

    function renderPipelineLists() {
      const items = _pipelineItems || [];
      // Preserve textarea edits across the re-render (only visible page's cards).
      const drafts = {};
      approvalList.querySelectorAll("textarea").forEach(ta => {
        const card = ta.closest(".item-card");
        if (card) drafts[card.dataset.id] = ta.value;
      });

      const totalPages = Math.max(1, Math.ceil(items.length / PAGE_SIZE));
      if (_pipelinePage > totalPages) _pipelinePage = totalPages;
      if (_pipelinePage < 1) _pipelinePage = 1;
      const start = (_pipelinePage - 1) * PAGE_SIZE;
      const pageItems = items.slice(start, start + PAGE_SIZE);

      pipelineList.innerHTML = pageItems.map(createPipelineCard).join("");
      approvalList.innerHTML = pageItems.map(createApprovalCard).join("");

      approvalList.querySelectorAll("textarea").forEach(ta => {
        const card = ta.closest(".item-card");
        if (card && drafts[card.dataset.id]) ta.value = drafts[card.dataset.id];
      });

      const pagerHtml = buildPager(_pipelinePage, totalPages, "pipelineGoPage");
      const pp = document.getElementById("pipeline-pager"); if (pp) pp.innerHTML = pagerHtml;
      const ap = document.getElementById("approval-pager"); if (ap) ap.innerHTML = pagerHtml;
    }

    function pipelineGoPage(p) { _pipelinePage = p; renderPipelineLists(); }

    async function decide(id, action, btn) {
      const card = btn.closest(".item-card");
      const draft = card.querySelector("textarea").value;
      btn.disabled = true;
      try {
        const res = await fetch("/api/" + action, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, final_draft: draft })
        });
        if (res.ok) loadItems();
        else alert("Action failed");
      } catch (e) { alert("Error connecting to server"); }
    }

    async function loadMarketingPrompt() {
      try {
        const res = await fetch("/api/marketing-prompt");
        const data = await res.json();
        marketingTextarea.value = data.prompt || "";
      } catch (e) {}
    }

    // Restore the campaign history feed from the server on every refresh /
    // tab activation. Avoids tearing existing live polling — only the
    // not-already-rendered campaigns are added.
    async function loadMarketingHistory() {
      try {
        const res = await fetch("/api/marketing/campaigns");
        if (!res.ok) return;
        const data = await res.json();
        const campaigns = data.campaigns || [];
        const existingIds = new Set(
          [...campaignHistoryFeed.querySelectorAll(".campaign-card")]
            .map(c => c.dataset.jobId)
            .filter(Boolean)
        );
        if (campaigns.length > 0 && feedEmptyState) {
          feedEmptyState.style.display = "none";
        }
        // Server returns newest-first; prepend in reverse so the newest stays on top.
        for (const job of [...campaigns].reverse()) {
          if (existingIds.has(job.job_id)) continue;
          const card = createApolloCampaignCard();
          card.dataset.jobId = job.job_id;
          campaignHistoryFeed.prepend(card);
          updateApolloCampaignCard(card, job);
          // If we just inflated a still-running job, attach a poller so it
          // continues updating until it finishes.
          if (job.status === "running") {
            startMarketingPoll(job.job_id, card);
          }
        }
      } catch (e) {
        console.error("loadMarketingHistory:", e);
      }
    }

    saveMarketingBtn.addEventListener("click", async () => {
      saveMarketingBtn.disabled = true;
      marketingStatus.textContent = "Saving...";
      marketingStatus.className = "status-msg";
      marketingStatus.style.display = "block";
      try {
        const res = await fetch("/api/marketing-prompt", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ prompt: marketingTextarea.value })
        });
        if (res.ok) {
          marketingStatus.textContent = "✓ Prompt saved successfully";
          marketingStatus.className = "status-msg success";
        } else {
          throw new Error();
        }
      } catch (e) {
        marketingStatus.textContent = "✗ Failed to save prompt";
        marketingStatus.className = "status-msg error";
      } finally {
        saveMarketingBtn.disabled = false;
        setTimeout(() => marketingStatus.style.display = "none", 3000);
      }
    });

    const campaignHistoryFeed = document.getElementById("campaign-history-feed");
    const feedEmptyState = document.getElementById("feed-empty-state");
    let _activePoll = null;

    function createApolloCampaignCard() {
      const card = document.createElement("div");
      card.className = "campaign-card glass-card";
      card.innerHTML = `
        <div class="card-header">
          <span class="card-tag">DriverBook Campaign</span>
          <span class="card-progress" style="font-size:0.75rem; color:#888;">Starting...</span>
        </div>
        <div class="card-body-content" style="text-align:center; padding:24px; color:var(--muted);">
          <i class="fas fa-spinner fa-spin" style="font-size:1.5rem; margin-bottom:10px;"></i>
          <p style="margin:0; font-size:0.9rem;">Fetching leads & generating campaign…</p>
        </div>
      `;
      return card;
    }

    function updateApolloCampaignCard(card, job) {
      const progressEl = card.querySelector(".card-progress");
      const bodyEl = card.querySelector(".card-body-content");
      const tagEl = card.querySelector(".card-tag");
      const phase = card.dataset.phase || "";

      if (job.status === "running") {
        if (progressEl) progressEl.textContent = job.progress_msg || "Processing…";

        // If we just transitioned from preview_ready → running, swap the body
        // into a live "sending" view so the user can watch DMs go out.
        if (phase === "preview") {
          card.dataset.phase = "sending";
          tagEl.textContent = "Sending…";
          bodyEl.innerHTML = `
            <div style="margin-bottom:12px;">
              <label class="input-label" style="display:block; margin-bottom:6px;">Sending LinkedIn Campaign</label>
              <textarea readonly style="min-height:120px;">${escapeHtml(job.message || "")}</textarea>
            </div>
            <div class="live-progress" style="font-size:0.85rem; color:var(--muted); padding:8px 0;">
              <i class="fas fa-spinner fa-spin" style="margin-right:6px;"></i>
              <span class="live-progress-text">${escapeHtml(job.progress_msg || "Sending…")}</span>
            </div>
            <div class="live-summary" style="font-size:0.78rem; color:var(--muted); padding-top:4px; border-top:1px solid var(--border);">
              Sent ${job.sent || 0} · Failed ${job.failed || 0} of ${job.total || 0}
            </div>
          `;
        } else if (phase === "sending") {
          const lp = card.querySelector(".live-progress-text");
          if (lp) lp.textContent = job.progress_msg || "Sending…";
          const ls = card.querySelector(".live-summary");
          if (ls) ls.textContent = `Sent ${job.sent || 0} · Failed ${job.failed || 0} of ${job.total || 0}`;
        }
        return;
      }

      if (job.status === "preview_ready") {
        card.dataset.phase = "preview";
        tagEl.textContent = "Preview";
        if (progressEl) progressEl.textContent = `${job.total || 0} contact(s)`;
        const total = job.total || 0;
        bodyEl.innerHTML = `
          <div style="margin-bottom:14px;">
            <label class="input-label" style="display:block; margin-bottom:6px;">Generated LinkedIn Message (editable)</label>
            <textarea class="preview-message" style="min-height:160px;">${escapeHtml(job.message || "")}</textarea>
          </div>
          <div style="margin-top:12px; padding:9px 12px; background:rgba(47,129,247,.05); border:1px solid rgba(47,129,247,.15); border-radius:6px; font-size:0.74rem; color:var(--muted);">
            <i class="fas fa-info-circle" style="color:var(--accent); margin-right:6px;"></i>
            Preview ready — review/edit the message above. Click below to send to <strong>${total}</strong> LinkedIn contact(s).
          </div>
          <div style="margin-top:14px;">
            <button class="btn btn-primary send-preview-btn" ${total === 0 ? "disabled" : ""} style="width:100%;">
              <i class="fas fa-paper-plane"></i>&nbsp; Send Campaign to All ${total} Contact(s)
            </button>
          </div>
        `;
        return;
      }

      if (job.status === "error") {
        tagEl.textContent = "❌ Error";
        if (progressEl) progressEl.textContent = "";
        bodyEl.innerHTML = `<div style="color:var(--danger); padding:12px; font-size:0.9rem;">${escapeHtml(job.error || "An error occurred")}</div>`;
        card.style.borderLeftColor = "var(--danger)";
        return;
      }

      // done
      card.dataset.phase = "done";
      const results = job.results || [];
      const message = job.message || "";
      const sent = job.sent || 0;
      const total = job.total || 0;

      tagEl.textContent = sent > 0 ? "✓ Sent" : "Done";
      if (progressEl) progressEl.textContent = `${sent}/${total} sent`;
      if (sent > 0) card.classList.add("sent");

      const rowsHtml = results.map(r => `
        <div style="display:flex; justify-content:space-between; align-items:center; padding:8px 0; border-bottom:1px solid var(--border);">
          <div>
            <div style="font-size:0.85rem; font-weight:600; color:var(--text);">${escapeHtml(r.name)}</div>
            <a href="${escapeHtml(r.linkedin)}" target="_blank" style="font-size:0.75rem; color:var(--accent); text-decoration:none; word-break:break-all;">${escapeHtml(r.linkedin)}</a>
          </div>
          <span style="flex-shrink:0; margin-left:12px; font-size:0.75rem; font-weight:700; padding:2px 8px; border-radius:4px;
            background:${r.sent ? 'rgba(35,134,54,0.15)' : 'rgba(218,54,51,0.15)'};
            color:${r.sent ? 'var(--success)' : 'var(--danger)'}; border:1px solid ${r.sent ? 'rgba(35,134,54,0.3)' : 'rgba(218,54,51,0.3)'};">
            ${r.sent ? '✓ Sent' : '✗ Failed'}
          </span>
        </div>
      `).join('');

      bodyEl.innerHTML = `
        <div style="margin-bottom:14px;">
          <label class="input-label" style="display:block; margin-bottom:6px;">Generated LinkedIn Message</label>
          <textarea style="min-height:140px;" readonly>${escapeHtml(message)}</textarea>
        </div>
        <div>
          <label class="input-label" style="display:block; margin-bottom:8px;">LinkedIn DM Results (${total} contacts)</label>
          ${rowsHtml || '<div style="color:var(--muted); font-size:0.85rem; padding:12px 0;">No LinkedIn contacts found with valid profiles.</div>'}
        </div>
      `;
    }

    function startMarketingPoll(jobId, card) {
      if (_activePoll) clearInterval(_activePoll);
      _activePoll = setInterval(async () => {
        try {
          const sRes = await fetch("/api/marketing/apollo-campaign/status?job_id=" + jobId);
          const job = await sRes.json();
          updateApolloCampaignCard(card, job);
          manualMarketingStatus.textContent = "⌛ " + (job.progress_msg || "Processing…");
          manualMarketingStatus.style.display = "block";
          if (job.status !== "running") {
            clearInterval(_activePoll);
            _activePoll = null;
            manualMarketingStatus.style.display = "none";
            generateManualMarketingBtn.disabled = false;
          }
        } catch (e) { console.error("Poll error:", e); }
      }, 3000);
    }

    // Delegated handler: when user clicks "Send Campaign to All …" inside a preview card
    campaignHistoryFeed.addEventListener("click", async (e) => {
      const btn = e.target.closest(".send-preview-btn");
      if (!btn) return;
      const card = btn.closest(".campaign-card");
      if (!card) return;
      const jobId = card.dataset.jobId;
      if (!jobId) return;
      const msgEl = card.querySelector(".preview-message");
      const message = (msgEl && msgEl.value) || "";

      btn.disabled = true;
      btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Starting send…';

      try {
        const res = await fetch("/api/marketing/apollo-campaign/send", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ job_id: jobId, message })
        });
        const data = await res.json();
        if (!res.ok) {
          btn.disabled = false;
          btn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; Retry Send';
          manualMarketingStatus.textContent = "✗ " + (data.error || "Failed to start send");
          manualMarketingStatus.className = "status-msg error";
          manualMarketingStatus.style.display = "block";
          return;
        }
        generateManualMarketingBtn.disabled = true;
        startMarketingPoll(jobId, card);
      } catch (err) {
        btn.disabled = false;
        btn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; Retry Send';
        manualMarketingStatus.textContent = "✗ Network error during send";
        manualMarketingStatus.className = "status-msg error";
        manualMarketingStatus.style.display = "block";
      }
    });

    generateManualMarketingBtn.addEventListener("click", async () => {
      const description = manualMarketingDescription.value.trim();
      if (!description) {
        manualMarketingStatus.textContent = "✗ Please enter a product description";
        manualMarketingStatus.className = "status-msg error";
        manualMarketingStatus.style.display = "block";
        return;
      }

      const keyword = (document.getElementById("apollo-mkt-keyword").value || "trucking").trim();
      const roles = document.getElementById("apollo-mkt-roles").value.trim();
      const fetchCount = parseInt(document.getElementById("apollo-mkt-fetch-count").value) || 10;

      generateManualMarketingBtn.disabled = true;
      manualMarketingStatus.textContent = "⌛ Starting Apify fetch & campaign…";
      manualMarketingStatus.className = "status-msg";
      manualMarketingStatus.style.display = "block";

      try {
        const res = await fetch("/api/marketing/apollo-campaign", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ description, keyword, roles, fetch_count: fetchCount })
        });
        const data = await res.json();
        if (!res.ok) {
          manualMarketingStatus.textContent = "✗ " + (data.error || "Failed to start campaign");
          manualMarketingStatus.className = "status-msg error";
          generateManualMarketingBtn.disabled = false;
          return;
        }

        const jobId = data.job_id;
        const card = createApolloCampaignCard();
        card.dataset.jobId = jobId;
        if (feedEmptyState) feedEmptyState.style.display = "none";
        campaignHistoryFeed.prepend(card);
        manualMarketingDescription.value = "";

        startMarketingPoll(jobId, card);

      } catch (e) {
        manualMarketingStatus.textContent = "✗ Network error";
        manualMarketingStatus.className = "status-msg error";
        generateManualMarketingBtn.disabled = false;
      }
    });

    // Apollo CRM Logic
    const apolloContactsList = document.getElementById("apollo-contacts-list");
    const apolloContactsCount = document.getElementById("apollo-contacts-count");
    const fetchApolloBtn = document.getElementById("fetch-apollo-btn");
    const apolloFetchStatus = document.getElementById("apollo-fetch-status");

    // HubSpot "Sync now" — pulls the next 10 contacts + drafts them (no send).
    const hubspotSyncBtn = document.getElementById("hubspot-sync-btn");
    if (hubspotSyncBtn) {
      hubspotSyncBtn.addEventListener("click", async () => {
        hubspotSyncBtn.disabled = true;
        const toast = showToast("Syncing leads from HubSpot…", "loading");
        try {
          const res = await fetch("/api/hubspot/sync", {
            method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"
          });
          const data = await res.json().catch(() => ({}));

          if (!res.ok || data.status === "error" || data.status === "disabled") {
            toast.error(data.message || data.error || "Sync failed.");
            return;
          }
          if (data.status === "no_new_data" || (data.imported || 0) === 0) {
            loadApolloContacts();
            toast.info(data.message || "No new data available in HubSpot — you're all caught up.");
            return;
          }
          // New leads imported -> keep loading while the campaign message (draft) generates.
          loadApolloContacts();
          toast.update(`Imported ${data.imported} new lead(s). Generating campaign message…`, "loading");
          await loadCampaignPreview();   // generates the draft (the "until draft generated" step)
          toast.success(`Synced ${data.imported} new lead(s). Campaign message ready below.`);
        } catch (e) {
          toast.error("Sync error: " + e);
        } finally {
          hubspotSyncBtn.disabled = false;
        }
      });
    }

    // Shows the most recent HubSpot sync outcome (incl. the daily auto-sync) on
    // the HubSpot card, e.g. "Last sync: No new data available".
    async function loadHubspotStatus() {
      try {
        const res = await fetch("/api/hubspot/status");
        const r = await res.json();
        const st = document.getElementById("hubspot-sync-status");
        if (!st) return;
        if (r && r.message) {
          st.style.display = "block";
          st.textContent = "Last sync: " + r.message + (r.at ? "  (" + r.at + " UTC)" : "");
        }
      } catch (e) {}
    }

    // ── Campaign Builder (form + documents + system prompt → campaign) ──
    async function loadCampaignBuilder() {
      try {
        const res = await fetch("/api/campaign/state");
        const d = await res.json();
        const f = d.form || {};
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.value = v || ""; };
        set("cb-company", f.company); set("cb-product", f.product); set("cb-sender", f.sender_name);
        set("cb-goal", f.goal); set("cb-valueprops", f.value_props);
        set("cb-prompt", d.system_prompt);
        renderCbDocs(d.documents || []);
        const camp = d.campaign || {};
        if ((camp.subject || "").trim() || (camp.body || "").trim()) {
          set("cb-subject", camp.subject); set("cb-body", camp.body);
          document.getElementById("cb-result").style.display = "block";
        }
      } catch (e) { console.error("campaign builder load error", e); }
    }

    let _cbDocs = [];
    function renderCbDocs(docs) {
      _cbDocs = docs || [];
      const el = document.getElementById("cb-docs");
      if (!el) return;
      if (!_cbDocs.length) {
        el.innerHTML = '<div style="color:var(--muted); font-size:0.82rem;">No documents or links yet.</div>';
        return;
      }
      el.innerHTML = _cbDocs.map(function (d, i) {
        const pps = (d.proof_points || []).map(p => '<li>' + escapeHtml(p) + '</li>').join("");
        const kws = (d.keywords || []).map(k => '<span class="fu-chip" style="cursor:default; padding:3px 9px; font-size:0.7rem;">' + escapeHtml(k) + '</span>').join(" ");
        const isLink = d.type === "link";
        const icon = isLink ? "fa-link" : "fa-file-lines";
        const pages = d.pages || 1;
        const sub = isLink ? ' <span style="font-size:0.72rem; color:var(--muted); font-weight:500;">(crawled ' + pages + ' page' + (pages === 1 ? '' : 's') + ')</span>' : '';
        return '<div style="border:1px solid var(--border); border-radius:8px; padding:12px; margin-bottom:10px;">'
          + '<div style="display:flex; justify-content:space-between; align-items:center; gap:10px;">'
          + '<b style="font-size:0.85rem;"><i class="fas ' + icon + '" style="color:var(--accent); margin-right:6px;"></i>' + escapeHtml(d.filename || "") + sub + '</b>'
          + '<button class="btn btn-secondary btn-sm" style="font-size:0.72rem;" onclick="cbDeleteDoc(' + i + ')">Delete</button>'
          + '</div>'
          + (pps ? '<div style="font-size:0.72rem; color:var(--muted); margin-top:8px; text-transform:uppercase; letter-spacing:.04em;">Proof points</div><ul style="margin:4px 0 0 18px; font-size:0.82rem; line-height:1.5;">' + pps + '</ul>' : '')
          + (kws ? '<div style="margin-top:8px; display:flex; gap:6px; flex-wrap:wrap;">' + kws + '</div>' : '')
          + '</div>';
      }).join("");
    }

    async function cbUpload(input) {
      const file = input.files && input.files[0];
      if (!file) return;
      const status = document.getElementById("cb-upload-status");
      status.style.display = "block"; status.className = "status-msg";
      status.textContent = "Reading & indexing " + file.name + "…";
      try {
        const b64 = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onload = () => resolve(String(r.result).split(",")[1] || "");
          r.onerror = reject;
          r.readAsDataURL(file);
        });
        const res = await fetch("/api/campaign/upload", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ filename: file.name, content_b64: b64, content_type: file.type || "" })
        });
        const d = await res.json();
        if (res.ok) {
          status.textContent = "✓ Indexed " + file.name + " (" + (d.proof_points || []).length + " proof points)";
          status.className = "status-msg success";
          loadCampaignBuilder();
        } else {
          status.textContent = "✗ " + (d.error || "Upload failed");
          status.className = "status-msg error";
        }
      } catch (e) {
        status.textContent = "✗ Upload error"; status.className = "status-msg error";
      } finally {
        input.value = "";
        setTimeout(() => { status.style.display = "none"; }, 4000);
      }
    }

    async function cbDeleteDoc(i) {
      const d = _cbDocs[i];
      if (!d) return;
      try {
        await fetch("/api/campaign/doc/delete", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ filename: d.filename })
        });
        loadCampaignBuilder();
      } catch (e) {}
    }

    async function cbAddLink() {
      const inp = document.getElementById("cb-link");
      const url = (inp.value || "").trim();
      const status = document.getElementById("cb-link-status");
      if (!url) return;
      status.style.display = "block"; status.className = "status-msg";
      status.textContent = "Fetching & crawling " + url + " …";
      try {
        const res = await fetch("/api/campaign/link", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url })
        });
        const d = await res.json();
        if (res.ok) {
          status.textContent = "✓ Indexed " + (d.filename || url) + " — crawled " + (d.pages_crawled || 1) + " page(s), " + (d.proof_points || []).length + " proof points";
          status.className = "status-msg success";
          inp.value = "";
          loadCampaignBuilder();
        } else {
          status.textContent = "✗ " + (d.error || "Could not add link");
          status.className = "status-msg error";
        }
      } catch (e) {
        status.textContent = "✗ Link error"; status.className = "status-msg error";
      } finally {
        setTimeout(() => { status.style.display = "none"; }, 6000);
      }
    }

    function _cbForm() {
      const g = id => (document.getElementById(id) || {}).value || "";
      return { company: g("cb-company"), product: g("cb-product"), sender_name: g("cb-sender"),
               goal: g("cb-goal"), value_props: g("cb-valueprops") };
    }

    async function cbClearForm() {
      ["cb-company", "cb-product", "cb-sender", "cb-goal", "cb-valueprops"].forEach(id => {
        const e = document.getElementById(id); if (e) e.value = "";
      });
      try {
        await fetch("/api/campaign/form", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ form: {} })
        });
      } catch (e) {}
    }

    async function cbGenerate() {
      const btn = document.getElementById("cb-generate-btn");
      const status = document.getElementById("cb-generate-status");
      btn.disabled = true;
      status.style.display = "block"; status.className = "status-msg";
      status.textContent = "Saving inputs & generating…";
      try {
        // Persist form + system prompt first so generation uses the latest inputs.
        await fetch("/api/campaign/form", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ form: _cbForm() }) });
        await fetch("/api/campaign/prompt", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ prompt: (document.getElementById("cb-prompt") || {}).value || "" }) });
        const res = await fetch("/api/campaign/generate", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        const d = await res.json();
        if (res.ok) {
          document.getElementById("cb-subject").value = d.subject || "";
          document.getElementById("cb-body").value = d.body || "";
          document.getElementById("cb-result").style.display = "block";
          status.textContent = "✓ Campaign generated — review, edit, then Save.";
          status.className = "status-msg success";
        } else {
          status.textContent = "✗ " + (d.error || "Generation failed");
          status.className = "status-msg error";
        }
      } catch (e) {
        status.textContent = "✗ Generation error"; status.className = "status-msg error";
      } finally {
        btn.disabled = false;
        setTimeout(() => { status.style.display = "none"; }, 6000);
      }
    }

    async function cbSaveCampaign() {
      const status = document.getElementById("cb-generate-status");
      status.style.display = "block"; status.className = "status-msg"; status.textContent = "Saving…";
      try {
        const res = await fetch("/api/campaign/save", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ subject: document.getElementById("cb-subject").value, body: document.getElementById("cb-body").value })
        });
        if (res.ok) { status.textContent = "✓ Saved — used by 'Send Campaign to All' on the Email Agent tab."; status.className = "status-msg success"; }
        else { status.textContent = "✗ Save failed"; status.className = "status-msg error"; }
      } catch (e) { status.textContent = "✗ Save error"; status.className = "status-msg error"; }
      setTimeout(() => { status.style.display = "none"; }, 6000);
    }

    // ── Follow-up visibility: cache + filter state ──
    let _apolloContacts = [];
    let _apolloFilter = "all";
    let _apolloPage = 1;

    // Format a "YYYY-MM-DD HH:MM:SS" stamp to "Jun 22, 2026" (no Date()/TZ pitfalls).
    function fmtDate(ts) {
      if (!ts) return "";
      const m = String(ts).match(/^(\d{4})-(\d{2})-(\d{2})/);
      if (!m) return String(ts);
      const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
      return months[+m[2]-1] + " " + (+m[3]) + ", " + m[1];
    }

    function matchApolloFilter(c, f) {
      const fu = c.followup_count || 0;
      const hist = Array.isArray(c.followup_history) ? c.followup_history.length : 0;
      if (f === "all") return true;
      if (f === "followed") return hist > 0 || fu > 1;            // got at least one follow-up nudge
      if (f === "scheduled") return c.status === "Sent" && !!c.next_followup_at;  // a nudge is queued
      if (f === "replied") return c.status === "Replied";
      if (f === "opened") return !!c.opened;                       // opened the tracked email
      return true;
    }

    function setApolloFilter(f, btn) {
      _apolloFilter = f;
      _apolloPage = 1;   // jump back to the first page when the filter changes
      document.querySelectorAll("#apollo-filter-bar .fu-chip").forEach(x => x.classList.remove("active"));
      if (btn) btn.classList.add("active");
      renderApolloContacts();
    }

    function toggleFuHistory(btn) {
      const strip = btn.closest(".fu-strip");
      if (!strip) return;
      const h = strip.querySelector(".fu-history");
      if (!h) return;
      const open = h.style.display === "block";
      h.style.display = open ? "none" : "block";
      const n = h.querySelectorAll(".fu-hist-item").length;
      btn.innerHTML = open
        ? '<i class="fas fa-chevron-down"></i> View history (' + n + ')'
        : '<i class="fas fa-chevron-up"></i> Hide history';
    }

    function renderApolloContacts() {
      const cards = apolloContactsList.querySelectorAll(".apollo-lead-card");
      cards.forEach(c => c.remove());
      const empty = document.getElementById("apollo-empty-state");
      const emptyText = document.getElementById("apollo-empty-text");
      const pager = document.getElementById("apollo-pager");
      const filtered = _apolloContacts.filter(c => matchApolloFilter(c, _apolloFilter));
      if (filtered.length === 0) {
        if (empty) empty.style.display = "block";
        if (emptyText) emptyText.innerHTML = _apolloContacts.length === 0
          ? 'No leads yet.<br>Use "Sync 500 from HubSpot now" (left) to pull contacts.'
          : "No contacts match this view.";
        if (pager) pager.innerHTML = "";
        return;
      }
      if (empty) empty.style.display = "none";
      const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
      if (_apolloPage > totalPages) _apolloPage = totalPages;
      if (_apolloPage < 1) _apolloPage = 1;
      const start = (_apolloPage - 1) * PAGE_SIZE;
      filtered.slice(start, start + PAGE_SIZE).forEach(c => apolloContactsList.appendChild(createApolloLeadCard(c)));
      if (pager) pager.innerHTML = buildPager(_apolloPage, totalPages, "apolloGoPage");
    }

    function apolloGoPage(p) {
      _apolloPage = p;
      renderApolloContacts();
      if (apolloContactsList && apolloContactsList.scrollIntoView) {
        apolloContactsList.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }

    async function loadApolloContacts() {
      try {
        const res = await fetch("/api/apollo/contacts");
        const data = await res.json();
        const contacts = data.contacts || [];
        _apolloContacts = contacts;

        // Scorecard stats
        const total = contacts.length;
        const sent = contacts.filter(c => c.status === "Sent").length;
        const discarded = contacts.filter(c => c.status === "Discarded").length;
        const totalEl = document.getElementById("apollo-stat-total");
        const sentEl = document.getElementById("apollo-stat-sent");
        const discardedEl = document.getElementById("apollo-stat-discarded");
        if (totalEl) totalEl.textContent = total;
        if (sentEl) sentEl.textContent = sent;
        if (discardedEl) discardedEl.textContent = discarded;
        apolloContactsCount.textContent = total + " Leads";

        // Filter-chip counts
        const setCount = (id, n) => { const el = document.getElementById(id); if (el) el.textContent = n; };
        setCount("fc-all", total);
        setCount("fc-followed", contacts.filter(c => matchApolloFilter(c, "followed")).length);
        setCount("fc-scheduled", contacts.filter(c => matchApolloFilter(c, "scheduled")).length);
        setCount("fc-replied", contacts.filter(c => matchApolloFilter(c, "replied")).length);
        setCount("fc-opened", contacts.filter(c => matchApolloFilter(c, "opened")).length);

        renderApolloContacts();
      } catch (e) {
        console.error("Error loading Apollo contacts:", e);
      }
    }

    function createApolloLeadCard(c) {
      const card = document.createElement("div");
      card.className = "apollo-lead-card";
      card.dataset.email = c.email;
      
      let statusClass = "status-fetched";
      if (c.status === "Draft Generated") statusClass = "status-drafted";
      if (c.status === "Sent") statusClass = "status-sent";
      if (c.status === "Discarded") statusClass = "status-discarded";

      // "Opened" pill (shown when the recipient opened the tracked email).
      const openedBadge = c.opened
        ? '<div style="margin-top:6px;"><span style="display:inline-block; padding:2px 8px; border-radius:999px; font-size:0.7rem; font-weight:700; background:rgba(22,163,74,.12); color:var(--success);" title="' + escapeHtml(fmtDate(c.last_opened_at) || "") + '"><i class="fas fa-eye"></i> Opened</span></div>'
        : '';
      
      const linkedinHtml = c.linkedin ? `<a href="${escapeHtml(c.linkedin)}" target="_blank" style="color:var(--accent); font-size:0.75rem; text-decoration:none;"><i class="fab fa-linkedin"></i> LinkedIn Profile</a>` : `<span style="color:var(--muted); font-size:0.75rem;"><i class="fab fa-linkedin"></i> No LinkedIn</span>`;
      
      let actionHtml = "";
      if (c.status === "Lead Fetched") {
        actionHtml = `
          <button class="btn btn-primary btn-sm" onclick="generateLeadDraft('${escapeHtml(c.email)}', this)">
            <i class="fas fa-magic"></i> Generate AI Campaign
          </button>
          <button class="btn btn-secondary btn-sm" onclick="discardLead('${escapeHtml(c.email)}', this)">
            Discard
          </button>
        `;
      } else if (c.status === "Draft Generated") {
        actionHtml = `
          <div class="lead-draft-box" style="width: 100%;">
            <div>
              <label class="input-label">Subject</label>
              <input type="text" class="draft-subject" value="${escapeHtml(c.subject || '')}" style="background:var(--input-bg); border:1px solid var(--border); border-radius:4px; padding:6px; color:var(--text); width:100%; box-sizing:border-box; font-size:0.85rem; font-weight:600; margin-top:4px;">
            </div>
            <div>
              <label class="input-label">Email Draft Body</label>
              <textarea class="draft-body" style="min-height:150px; font-size:0.8rem; margin-top:4px;">${escapeHtml(c.draft || '')}</textarea>
            </div>
            <div class="button-row">
              <button class="btn btn-primary btn-sm" onclick="sendLeadEmail('${escapeHtml(c.email)}', this)">
                <i class="fas fa-paper-plane"></i> Send via Gmail
              </button>
              <button class="btn btn-secondary btn-sm" onclick="generateLeadDraft('${escapeHtml(c.email)}', this)">
                <i class="fas fa-sync"></i> Regenerate
              </button>
              <button class="btn btn-secondary btn-sm" onclick="discardLead('${escapeHtml(c.email)}', this)">
                Discard
              </button>
            </div>
          </div>
        `;
      } else if (c.status === "Sent") {
        actionHtml = `
          <div style="color: var(--success); font-size: 0.85rem; font-weight: 600; display: flex; align-items: center; gap: 6px;">
            <i class="fas fa-check-circle"></i> Campaign Sent via Gmail
          </div>
          <div style="font-size:0.75rem; color: var(--muted); margin-top: 4px; margin-bottom: 8px;">
            <strong>Subject:</strong> ${escapeHtml(c.subject)}
          </div>
          <div style="width: 100%;">
            <label class="input-label" style="font-size: 0.7rem; color: var(--muted); text-transform: uppercase; font-weight: 600;">Sent Campaign Message</label>
            <textarea readonly style="min-height:120px; font-size:0.78rem; margin-top:4px; background: var(--input-bg); border: 1px solid var(--border); border-radius: 4px; padding: 8px; color: var(--text); width: 100%; box-sizing: border-box; resize: vertical; font-family: inherit; line-height: 1.4;">${escapeHtml(c.draft || '')}</textarea>
          </div>
        `;
      } else if (c.status === "Discarded") {
        actionHtml = `
          <div style="color: var(--danger); font-size: 0.8rem; font-weight: 600;">
            Lead Discarded
          </div>
          <button class="btn btn-secondary btn-sm" style="margin-top:4px;" onclick="restoreLead('${escapeHtml(c.email)}', this)">
            Restore Lead
          </button>
        `;
      }

      // ── Follow-up sequence strip (shown for Sent / Replied contacts) ──
      let followupHtml = "";
      if (c.status === "Sent" || c.status === "Replied") {
        const MAX_EMAILS = 5;
        const sent = Math.max(1, c.followup_count || 1);
        const followups = Math.max(0, sent - 1);
        const hist = Array.isArray(c.followup_history) ? c.followup_history : [];
        const replied = c.status === "Replied";
        const done = !replied && !c.next_followup_at && sent >= MAX_EMAILS;

        let badge, badgeClass = "";
        if (replied) { badge = '<i class="fas fa-reply"></i> Replied'; badgeClass = "replied"; }
        else if (done) { badge = '<i class="fas fa-check"></i> Sequence complete'; badgeClass = "done"; }
        else { badge = followups + (followups === 1 ? " follow-up sent" : " follow-ups sent"); }

        let dots = "";
        for (let i = 0; i < MAX_EMAILS; i++) {
          dots += '<span class="fu-dot ' + (i < sent ? "on" : "") + (replied ? " replied" : "") + '"></span>';
        }

        let meta = '<span>Last sent: <b>' + (fmtDate(c.last_sent_at) || "—") + '</b></span>';
        if (replied) meta += '<span>Stopped after reply</span>';
        else if (done) meta += '<span>All ' + MAX_EMAILS + ' emails sent · no reply</span>';
        else if (c.next_followup_at) meta += '<span>Next follow-up: <b>' + fmtDate(c.next_followup_at) + '</b></span>';

        let historyHtml;
        if (hist.length) {
          historyHtml = hist.map((h, idx) =>
            '<div class="fu-hist-item">' +
              '<span class="fu-hist-num">#' + (idx + 1) + '</span>' +
              '<span class="fu-hist-date">' + (fmtDate(h.sent_at) || "—") + '</span>' +
              '<span class="fu-hist-subj">' + escapeHtml(h.subject || "(no subject)") + '</span>' +
            '</div>'
          ).join("");
        } else {
          historyHtml = '<div class="fu-hist-item"><span class="fu-hist-subj">No follow-ups sent yet — first nudge is scheduled.</span></div>';
        }

        followupHtml =
          '<div class="fu-strip">' +
            '<div class="fu-strip-head">' +
              '<span class="fu-strip-title"><i class="fas fa-rotate" style="margin-right:5px;"></i>Follow-up sequence</span>' +
              '<span class="fu-badge ' + badgeClass + '">' + badge + '</span>' +
            '</div>' +
            '<div class="fu-progress"><span class="fu-dots">' + dots + '</span><span>' + sent + ' of ' + MAX_EMAILS + ' emails</span></div>' +
            '<div class="fu-meta">' + meta + '</div>' +
            '<button class="fu-toggle" onclick="toggleFuHistory(this)"><i class="fas fa-chevron-down"></i> View history (' + hist.length + ')</button>' +
            '<div class="fu-history">' + historyHtml + '</div>' +
          '</div>';
      }

      card.innerHTML = `
        <div class="lead-row">
          <div class="lead-details">
            <div class="lead-name">${escapeHtml(c.name || 'Unknown')}</div>
            <div style="font-size:0.8rem; color:var(--muted); font-weight:600;">
              ${escapeHtml(c.title || 'Fleet Contact')}
            </div>
            <div style="display:flex; gap:8px; align-items:center; margin-top:4px;">
              <span class="lead-company-badge">${escapeHtml(c.company || 'Trucking Company')}</span>
              <span style="font-size:0.75rem; color:var(--muted);">${escapeHtml(c.city || '')}${c.city && c.country ? ', ' : ''}${escapeHtml(c.country || '')}</span>
            </div>
            <div style="font-size:0.75rem; color:var(--muted); font-family:monospace; margin-top:2px;">
              ${escapeHtml(c.email)}
            </div>
            <div style="margin-top:6px;">
              ${linkedinHtml}
            </div>
          </div>
          <div style="text-align:right;">
            <span class="status-badge-apollo ${statusClass}">${escapeHtml(c.status)}</span>
            ${openedBadge}
          </div>
        </div>
        ${actionHtml.trim() ? `<div class="lead-actions-container" style="border-top: 1px solid var(--border); padding-top:12px; margin-top:4px;">${actionHtml}</div>` : ""}
        ${followupHtml}
      `;
      return card;
    }

    async function generateLeadDraft(email, btn) {
      btn.disabled = true;
      const originalText = btn.innerHTML;
      btn.innerHTML = `<i class="fas fa-spinner fa-spin"></i> Generating...`;
      try {
        const res = await fetch("/api/apollo/generate-draft", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email })
        });
        if (res.ok) {
          loadApolloContacts();
        } else {
          const data = await res.json();
          alert("Error: " + (data.error || "Failed to generate draft"));
          btn.disabled = false;
          btn.innerHTML = originalText;
        }
      } catch (e) {
        alert("Network error occurred");
        btn.disabled = false;
        btn.innerHTML = originalText;
      }
    }

    async function discardLead(email, btn) {
      btn.disabled = true;
      try {
        const res = await fetch("/api/apollo/discard", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email })
        });
        if (res.ok) {
          loadApolloContacts();
        } else {
          alert("Failed to discard lead");
          btn.disabled = false;
        }
      } catch (e) {
        alert("Network error");
        btn.disabled = false;
      }
    }

    async function restoreLead(email, btn) {
      btn.disabled = true;
      try {
        const res = await fetch("/api/apollo/restore", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email })
        });
        if (res.ok) {
          loadApolloContacts();
        } else {
          alert("Failed to restore lead");
          btn.disabled = false;
        }
      } catch (e) {
        alert("Network error");
        btn.disabled = false;
      }
    }

    async function sendLeadEmail(email, btn) {
      const card = btn.closest(".apollo-lead-card");
      const subject = card.querySelector(".draft-subject").value;
      const body = card.querySelector(".draft-body").value;
      
      btn.disabled = true;
      const originalText = btn.innerHTML;
      btn.innerHTML = `<i class="fas fa-spinner fa-spin"></i> Sending...`;
      
      try {
        const res = await fetch("/api/apollo/send", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email, subject, body })
        });
        if (res.ok) {
          loadApolloContacts();
        } else {
          const data = await res.json();
          alert("Error: " + (data.error || "Failed to send email"));
          btn.disabled = false;
          btn.innerHTML = originalText;
        }
      } catch (e) {
        alert("Network error occurred");
        btn.disabled = false;
        btn.innerHTML = originalText;
      }
    }

    fetchApolloBtn.addEventListener("click", async () => {
      const fetchCount = document.getElementById("apollo-fetch-count").value;
      const keyword    = document.getElementById("apollo-keyword").value.trim();
      const rolesVal   = document.getElementById("apollo-roles").value.trim();

      fetchApolloBtn.disabled = true;
      apolloFetchStatus.textContent = "⌛ Fetching leads via Apify & enriching...";
      apolloFetchStatus.className = "status-msg";
      apolloFetchStatus.style.display = "block";

      // Hide preview while re-fetching
      document.getElementById("campaign-preview-panel").style.display = "none";

      try {
        const res = await fetch("/api/apollo/fetch", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            fetch_count: parseInt(fetchCount),
            keyword:     keyword,
            roles:       rolesVal
          })
        });
        const data = await res.json();
        if (res.ok) {
          apolloFetchStatus.textContent = "✓ " + data.message;
          apolloFetchStatus.className = "status-msg success";
          loadApolloContacts();
          loadCampaignPreview();       // ← show preview panel
        } else {
          apolloFetchStatus.textContent = "✗ " + (data.error || "Fetch failed");
          apolloFetchStatus.className = "status-msg error";
        }
      } catch (e) {
        apolloFetchStatus.textContent = "✗ Network error during Apollo fetch";
        apolloFetchStatus.className = "status-msg error";
      } finally {
        fetchApolloBtn.disabled = false;
        setTimeout(() => { apolloFetchStatus.style.display = "none"; }, 6000);
      }
    });

    // ── Campaign Preview ──────────────────────────────────────────────
    async function loadCampaignPreview() {
      const panel    = document.getElementById("campaign-preview-panel");
      const loading  = document.getElementById("preview-loading");
      const content  = document.getElementById("preview-content");
      const logsSec  = document.getElementById("send-all-logs-section");
      const sendBtn  = document.getElementById("send-all-btn");

      panel.style.display   = "block";
      loading.style.display = "block";
      content.style.display = "none";
      logsSec.style.display = "none";
      document.getElementById("send-all-log-output").innerHTML = "";
      document.getElementById("send-all-summary").textContent  = "";
      sendBtn.disabled = false;
      sendBtn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; <span id="send-all-btn-label">Send Campaign to All Leads</span>';
      sendBtn.style.background = "";

      try {
        const res  = await fetch("/api/apollo/preview-campaign");
        const data = await res.json().catch(() => ({}));
        if (res.status === 404) {
          // No leads yet — hide the panel quietly; the empty state below guides the user.
          panel.style.display = "none";
          return;
        }
        if (!res.ok) {
          loading.innerHTML = '<span style="color:var(--danger); font-size:0.84rem;">✗ '
            + escapeHtml(data.error || "Could not generate the message — try Regenerate.") + '</span>';
          return;
        }
        document.getElementById("preview-subject").value = data.subject || "";
        document.getElementById("preview-body").value    = data.body    || "";
        document.getElementById("preview-lead-count").textContent =
          data.total_unsent + " lead(s) will be contacted (same message, name/company merged per email)";
        document.getElementById("send-all-btn-label").textContent =
          "Send Campaign to All " + data.total_unsent + " Lead(s)";
        loading.style.display = "none";
        content.style.display = "block";
      } catch (e) {
        loading.innerHTML = '<span style="color:var(--danger); font-size:0.84rem;">✗ Network error loading preview.</span>';
      }
    }

    document.getElementById("regenerate-preview-btn").addEventListener("click", loadCampaignPreview);

    // ── Send Campaign to All ──────────────────────────────────────────
    let _sendAllPoll = null;

    document.getElementById("send-all-btn").addEventListener("click", async () => {
      const sendBtn  = document.getElementById("send-all-btn");
      const logsSec  = document.getElementById("send-all-logs-section");
      const logOut   = document.getElementById("send-all-log-output");
      const summary  = document.getElementById("send-all-summary");

      sendBtn.disabled = true;
      sendBtn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Sending…';

      logsSec.style.display = "block";
      logOut.innerHTML = "";
      summary.textContent = "Starting…";

      function appendLog(msg, level) {
        const color = level === "error" ? "var(--danger)"
                    : level === "ok"    ? "var(--success)"
                    : "var(--muted)";
        const line = document.createElement("div");
        line.style.color = color;
        line.textContent = msg;
        logOut.appendChild(line);
        logOut.scrollTop = logOut.scrollHeight;
      }

      try {
        // Send the EDITED message to everyone; {first_name}/{company} merge per email.
        const tmplSubject = document.getElementById("preview-subject").value;
        const tmplBody    = document.getElementById("preview-body").value;
        const startRes = await fetch("/api/apollo/send-all", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ subject: tmplSubject, body: tmplBody })
        });
        const startData = await startRes.json();
        if (!startRes.ok) {
          appendLog("✗ " + (startData.error || "Failed to start"), "error");
          sendBtn.disabled = false;
          sendBtn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; Retry Send';
          return;
        }

        const jobId = startData.job_id;
        let lastIdx = 0;

        if (_sendAllPoll) clearInterval(_sendAllPoll);
        _sendAllPoll = setInterval(async () => {
          try {
            const sRes = await fetch("/api/apollo/send-all/status?job_id=" + jobId);
            const job  = await sRes.json();

            // Drain new log lines
            const newLogs = (job.logs || []).slice(lastIdx);
            lastIdx = (job.logs || []).length;
            newLogs.forEach(e => appendLog(e.msg, e.level));

            if (job.status === "running") {
              summary.textContent = "Running… sent " + (job.sent || 0) + ", failed " + (job.failed || 0);
            } else if (job.status === "done") {
              clearInterval(_sendAllPoll); _sendAllPoll = null;
              summary.textContent = "✓ Done — sent " + job.sent + "/" + job.total + ", failed " + job.failed
                + ((job.deferred || 0) > 0 ? " · " + job.deferred + " deferred to next run (daily cap)" : "");
              sendBtn.disabled = false;
              sendBtn.innerHTML = '<i class="fas fa-check-circle"></i> Campaign Sent';
              sendBtn.style.background = "var(--success)";
              loadApolloContacts();
              // Hide the entire Campaign Preview panel once all sends finish
              setTimeout(() => {
                const panel = document.getElementById("campaign-preview-panel");
                if (panel) panel.style.display = "none";
                // Reset inner state so a fresh preview shows next time
                document.getElementById("preview-content").style.display  = "none";
                document.getElementById("send-all-logs-section").style.display = "none";
                document.getElementById("send-all-log-output").innerHTML = "";
                document.getElementById("send-all-summary").textContent  = "";
                sendBtn.style.background = "";
                sendBtn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; <span id="send-all-btn-label">Send Campaign to All Leads</span>';
              }, 2000);
            } else if (job.status === "error") {
              clearInterval(_sendAllPoll); _sendAllPoll = null;
              summary.textContent = "✗ Error: " + (job.error || "unknown");
              appendLog("✗ " + (job.error || "unknown"), "error");
              sendBtn.disabled = false;
              sendBtn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; Retry Send';
            }
          } catch (e) { console.error("Send-all poll error:", e); }
        }, 2000);

      } catch (e) {
        appendLog("✗ Network error", "error");
        sendBtn.disabled = false;
        sendBtn.innerHTML = '<i class="fas fa-paper-plane"></i>&nbsp; Retry Send';
      }
    });

    // ─── LinkedIn Pipeline ─────────────────────────────────────────────
    const linkedinPipelineList  = document.getElementById("linkedin-pipeline-list");
    const linkedinApprovalList  = document.getElementById("linkedin-approval-list");

    function createLinkedinPipelineCard(item) {
      const snippet = (item.latest_text || "").slice(0, 200);
      return `
        <div class="item-card pipeline">
          <div class="item-badge">LinkedIn DM</div>
          <div class="item-name">${escapeHtml(item.other_name || 'Unknown')}</div>
          <div class="item-sub">${escapeHtml(item.other_profile_url || '')}</div>
          <div class="item-snippet">${escapeHtml(snippet)}</div>
          <div class="item-date">Received: ${escapeHtml(item.latest_ts || '—')} · Last touch ${formatTime(item.created_at)}</div>
        </div>
      `;
    }

    function createLinkedinApprovalCard(item) {
      // Optional original-campaign panel — the DM we originally sent them.
      let originalHtml = "";
      if (item.original_campaign && item.original_campaign.body) {
        const oc = item.original_campaign;
        const tag = oc.name ? `${oc.name}${oc.company ? ' · ' + oc.company : ''}` : (oc.company || '');
        originalHtml = `
          <div class="input-label" style="display:flex; align-items:center; gap:6px;">
            <i class="fab fa-linkedin" style="color:var(--accent);"></i>
            Your original LinkedIn DM${tag ? ' → ' + escapeHtml(tag) : ''}
          </div>
          <div class="msg-box" style="border-left:3px solid var(--accent); white-space:pre-wrap;">${escapeHtml(oc.body)}</div>
        `;
      }

      // Optional conversation history panel — every message in the thread.
      let historyHtml = "";
      if (Array.isArray(item.messages) && item.messages.length > 1) {
        const rows = item.messages.map(m => {
          const ts = m.ts ? ` <span style="color:var(--muted); font-size:0.7rem;">(${escapeHtml(m.ts)})</span>` : '';
          return `<div style="margin-bottom:8px;">
            <div style="font-weight:600; font-size:0.75rem; color:var(--accent);">${escapeHtml(m.sender || '?')}${ts}</div>
            <div style="font-size:0.82rem; white-space:pre-wrap;">${escapeHtml(m.text || '')}</div>
          </div>`;
        }).join("");
        historyHtml = `
          <div class="input-label">Full conversation</div>
          <div class="msg-box" style="max-height: 220px;">${rows}</div>
        `;
      }

      return `
        <div class="item-card approval" data-id="${item.id}">
          <div class="item-name">${escapeHtml(item.other_name || 'Unknown')}</div>
          <div class="item-sub"><a href="${escapeHtml(item.other_profile_url || '#')}" target="_blank" style="color:var(--accent); text-decoration:none;">${escapeHtml(item.other_profile_url || '')}</a></div>
          <div class="approval-form">
            ${originalHtml}
            ${historyHtml}
            <div class="input-label">Most Recent Incoming Message</div>
            <div class="msg-box" style="white-space:pre-wrap;">${escapeHtml(item.latest_text || '')}</div>
            <div class="input-label">AI Draft Reply (editable)</div>
            <textarea data-draft>${escapeHtml(item.draft || '')}</textarea>
            <div class="button-row">
              <button class="btn btn-primary" onclick="decideLinkedin('${item.id}', 'reply', this)">Approve & Send DM</button>
              <button class="btn btn-secondary" onclick="decideLinkedin('${item.id}', 'cancel', this)">Discard</button>
            </div>
          </div>
        </div>
      `;
    }

    async function loadLinkedinItems() {
      try {
        const res = await fetch("/api/linkedin/items");
        if (!res.ok) return;
        const data = await res.json();
        const items = data.items || [];

        document.getElementById("li-stat-queue").textContent = items.length;
        document.getElementById("linkedin-pipeline-count").textContent = items.length + " Items";
        document.getElementById("linkedin-approval-count").textContent = items.length + " Pending";

        // Preserve any in-progress textarea edits across re-renders.
        const drafts = {};
        linkedinApprovalList.querySelectorAll("textarea").forEach(ta => {
          const card = ta.closest(".item-card");
          if (card) drafts[card.dataset.id] = ta.value;
        });

        linkedinPipelineList.innerHTML = items.map(createLinkedinPipelineCard).join("");
        linkedinApprovalList.innerHTML = items.map(createLinkedinApprovalCard).join("");

        linkedinApprovalList.querySelectorAll("textarea").forEach(ta => {
          const card = ta.closest(".item-card");
          if (card && drafts[card.dataset.id]) ta.value = drafts[card.dataset.id];
        });
      } catch (e) { console.error("loadLinkedinItems:", e); }
    }

    async function decideLinkedin(id, action, btn) {
      const card = btn.closest(".item-card");
      const draft = card.querySelector("textarea").value;
      btn.disabled = true;
      try {
        const res = await fetch("/api/linkedin/" + action, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id, final_draft: draft }),
        });
        if (res.ok) loadLinkedinItems();
        else alert("Action failed");
      } catch (e) { alert("Error connecting to server"); }
    }

    // "Awaiting Reply" = leads we've emailed who haven't replied yet
    // (Sent campaigns minus replies). CRM-wide count, so refreshed on a slow
    // 30s poll rather than the 3s items loop.
    async function updateAwaitingReply() {
      try {
        const res = await fetch("/api/analytics");
        if (!res.ok) return;
        const a = await res.json();
        const awaiting = Math.max(0, (a.sent_campaigns || 0) - (a.replied || 0));
        const el = document.getElementById("stat-pending");
        if (el) el.textContent = awaiting;
      } catch (e) { /* keep previous value on error */ }
    }

    loadItems();
    loadLinkedinItems();
    loadMarketingHistory();
    loadStats();                 // Stats is the default landing screen
    updateAwaitingReply();
    setInterval(loadItems, 3000);
    setInterval(loadLinkedinItems, 5000);
    setInterval(updateAwaitingReply, 30000);

    // ── Stats / Analytics ─────────────────────────────────────────────
    function _setText(id, v) { const e = document.getElementById(id); if (e) e.textContent = v; }
    function renderBars(id, items) {
      const el = document.getElementById(id);
      if (!el) return;
      const max = Math.max(1, ...items.map(i => Number(i.val) || 0));
      el.innerHTML = items.map(i => `
        <div class="bar-col">
          <div class="bar-val">${Number(i.val) || 0}</div>
          <div class="bar" style="height:${Math.round((Number(i.val) || 0) / max * 100)}%; background:${i.color};"></div>
          <div class="bar-label">${escapeHtml(i.label)}</div>
        </div>`).join("");
    }
    async function loadStats() {
      try {
        const res = await fetch("/api/analytics");
        const d = await res.json();
        _setText("kpi-total",     d.total_leads || 0);
        _setText("kpi-sent",      d.sent_campaigns || 0);
        _setText("kpi-replied",   d.replied || 0);
        _setText("kpi-replyrate", (d.reply_rate || 0) + "%");
        _setText("kpi-pending",   d.pending_approval || 0);
        _setText("kpi-followups", d.followups_sent || 0);
        _setText("kpi-opens",     d.total_opens || 0);
        _setText("kpi-openrate",  (d.open_rate || 0) + "%");
        renderBars("status-bars", [
          { label: "Not sent",  val: d.not_sent,           color: "var(--warning)" },
          { label: "Sent",      val: d.sent_campaigns,     color: "var(--accent)"  },
          { label: "Opened",    val: d.emails_opened || 0, color: "#7c3aed"        },
          { label: "Replied",   val: d.replied,            color: "var(--success)" },
          { label: "Discarded", val: d.discarded,          color: "var(--danger)"  },
        ]);
        renderBars("day-bars", (d.per_day || []).map(x => ({ label: x.date, val: x.count, color: "var(--accent)" })));
      } catch (e) { console.error("stats load error", e); }
    }
  </script>
</body>
</html>
"""


def _serve_open_pixel(handler):
    """Verify the HMAC, record the open, then ALWAYS write a 1x1 transparent GIF
    (never a broken image), uncached so each open re-fires. Shared by the
    dashboard handler and the standalone public pixel server."""
    import tracking
    q = parse_qs(urlparse(handler.path).query)
    tid = (q.get("t") or [""])[0]
    sig = (q.get("s") or [""])[0]
    try:
        tracking.record_open(tid, sig)
    except Exception as e:
        print(f"[Approval UI] open-tracking record failed: {e}")
    gif = tracking.TRANSPARENT_GIF
    handler.send_response(200)
    handler.send_header("Content-Type", "image/gif")
    handler.send_header("Content-Length", str(len(gif)))
    handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
    handler.send_header("Pragma", "no-cache")
    handler.end_headers()
    handler.wfile.write(gif)


class PixelRequestHandler(BaseHTTPRequestHandler):
    """PUBLIC-facing server that exposes ONLY the open-tracking pixel (plus a
    health check). This is what the Tailscale Funnel points at, so the full
    dashboard (send-all, prompt edit, uploads) is NEVER reachable from outside —
    it stays bound to 127.0.0.1. Any other path returns 404."""

    def log_message(self, format, *args):
        return

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if path == "/track/open.gif":
                _serve_open_pixel(self)
                return
            if path in ("/", "/health"):
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            print(f"[Pixel server] error on {self.path}: {e}")
            try:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception:
                pass

    def do_POST(self):
        # The pixel server accepts no writes/commands — everything else is 404.
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class ApprovalRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send(self, status, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw_body = self.rfile.read(length).decode("utf-8")
        return json.loads(raw_body or "{}")

    def _safe_500(self, method, exc):
        """Last-resort handler so an unexpected error in any endpoint returns a
        clean JSON 500 instead of killing the worker thread / hanging the client."""
        import traceback
        print(f"[Approval UI] Unhandled error in {method} {self.path}: {exc}")
        traceback.print_exc()
        try:
            self._send(500, {"error": "Internal server error"})
        except Exception:
            pass  # response may have been partially sent already

    def do_GET(self):
        try:
            self._dispatch_get()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # Client closed the connection mid-response (tab closed/refreshed, or a
            # 3s poll aborted, common behind a dropped tunnel). Benign — nothing to
            # send and no need to log a scary traceback.
            pass
        except Exception as e:
            self._safe_500("GET", e)

    def _dispatch_get(self):
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, HTML_PAGE, "text/html; charset=utf-8")
            return

        # Open-tracking pixel: recipient's mail client loads this when the email
        # is opened. Verify the HMAC + record the open, then ALWAYS return a 1x1
        # transparent GIF (never a broken image), uncached so each open re-fires.
        if path == "/track/open.gif":
            _serve_open_pixel(self)
            return

        # Open-tracking KPIs + the opened-emails list for the Stats screen.
        if path == "/api/opens":
            import tracking
            data = tracking.open_stats()
            data["items"] = tracking.list_opens()
            self._send(200, data)
            return

        if path == "/api/items":
            with _ITEMS_LOCK:
                items = [
                    {
                        "id": item_id,
                        "sender": item["email_data"].get("sender", "Unknown"),
                        "subject": item["email_data"].get("subject", "No Subject"),
                        "body": clean_email_body(item["email_data"].get("body", "")),
                        "generated_subject": f"Re: {item['email_data'].get('subject', 'No Subject')}",
                        "draft": item["draft"],
                        "original_campaign": item.get("original_campaign"),
                        "created_at": item.get("created_at", 0),
                    }
                    for item_id, item in _ITEMS.items()
                    if item["result"]["status"] == "pending"
                ]
            items.sort(key=lambda x: x.get("created_at", 0))
            self._send(200, {"items": items})
            return

        if path == "/api/stats":
            with _ITEMS_LOCK:
                pending = sum(
                    1
                    for it in _ITEMS.values()
                    if it["result"]["status"] == "pending"
                )
            self._send(200, _stats_snapshot(pending))
            return

        if path == "/api/linkedin/items":
            with _LINKEDIN_ITEMS_LOCK:
                items = [
                    {
                        "id": item_id,
                        "other_name":        (item["linkedin_data"] or {}).get("other_name", "Unknown"),
                        "other_profile_url": (item["linkedin_data"] or {}).get("other_profile_url", ""),
                        "thread_url":        (item["linkedin_data"] or {}).get("thread_url", ""),
                        "latest_text":       (item["linkedin_data"] or {}).get("latest_text", ""),
                        "latest_ts":         (item["linkedin_data"] or {}).get("latest_ts", ""),
                        "messages":          (item["linkedin_data"] or {}).get("messages", []),
                        "draft":             item["draft"],
                        "original_campaign": item.get("original_campaign"),
                        "created_at":        item.get("created_at", 0),
                    }
                    for item_id, item in _LINKEDIN_ITEMS.items()
                    if item["result"]["status"] == "pending"
                ]
            items.sort(key=lambda x: x.get("created_at", 0))
            self._send(200, {"items": items})
            return

        if path == "/api/marketing-prompt":
            prompt = get_marketing_system_prompt()
            self._send(200, {"prompt": prompt})
            return

        if path == "/api/apollo/contacts":
            import apollo_agent
            import tracking
            contacts = apollo_agent.load_contacts()
            # Decorate each contact with open-tracking info (joined by email).
            # This only annotates the response; the CRM file is not modified.
            try:
                omap = tracking.opens_by_email()
                for c in contacts:
                    info = omap.get((c.get("email") or "").strip().lower())
                    c["opened"] = bool(info and info["opened"])
                    c["open_count"] = info["open_count"] if info else 0
                    c["last_opened_at"] = info["last_opened_at"] if info else None
            except Exception as e:
                print(f"[Approval UI] open-info join failed: {e}")
            has_key = bool(apollo_agent.get_apollo_api_key().strip())
            self._send(200, {"contacts": contacts, "has_key": has_key})
            return

        if path == "/api/apollo/prompt":
            import apollo_agent
            prompt = apollo_agent.get_apollo_system_prompt()
            self._send(200, {"prompt": prompt})
            return

        if path == "/api/marketing/apollo-campaign/status":
            job_id = parse_qs(urlparse(self.path).query).get("job_id", [None])[0]
            if not job_id:
                self._send(400, {"error": "Missing job_id"})
                return
            with _APOLLO_CAMPAIGN_JOBS_LOCK:
                job = _APOLLO_CAMPAIGN_JOBS.get(job_id)
            if not job:
                self._send(404, {"error": "Job not found"})
                return
            self._send(200, dict(job))
            return

        if path == "/api/marketing/campaigns":
            # Full campaign history for the Marketing Agent tab. Used by the
            # frontend on page load + tab activation so the feed persists
            # across refreshes (same model as Apollo CRM contacts).
            with _APOLLO_CAMPAIGN_JOBS_LOCK:
                campaigns = [
                    {"job_id": jid, **job}
                    for jid, job in _APOLLO_CAMPAIGN_JOBS.items()
                ]
            campaigns.sort(key=lambda c: c.get("created_at", 0), reverse=True)
            self._send(200, {"campaigns": campaigns})
            return

        if path == "/api/apollo/preview-campaign":
            import apollo_agent
            total = apollo_agent.count_unsent_leads()
            if total == 0:
                self._send(404, {"error": "No leads to send. Sync from HubSpot first."})
                return
            # Prefer the template built on the Campaign Builder page (form + docs +
            # system prompt). Fall back to a quick system-prompt-only template.
            try:
                import campaign_builder
                res = campaign_builder.get_saved_campaign() or apollo_agent.generate_campaign_template()
            except Exception as e:
                print(f"[Approval UI] campaign builder lookup failed: {e}")
                res = apollo_agent.generate_campaign_template()
            if "error" in res:
                self._send(400, res)
            else:
                self._send(200, {
                    "subject": res.get("subject", ""),
                    "body": res.get("body", ""),
                    "total_unsent": total,
                })
            return

        if path == "/api/apollo/send-all/status":
            job_id = parse_qs(urlparse(self.path).query).get("job_id", [None])[0]
            if not job_id:
                self._send(400, {"error": "Missing job_id"})
                return
            with _SEND_ALL_JOBS_LOCK:
                job = _SEND_ALL_JOBS.get(job_id)
            if not job:
                self._send(404, {"error": "Job not found"})
                return
            self._send(200, dict(job))
            return

        if path == "/api/analytics":
            import apollo_agent
            import tracking
            data = apollo_agent.compute_analytics()
            with _ITEMS_LOCK:
                data["pending_approval"] = sum(
                    1 for it in _ITEMS.values() if it["result"]["status"] == "pending"
                )
            # Merge open-tracking KPIs (additive keys; compute_analytics untouched).
            try:
                data.update(tracking.open_stats())
            except Exception as e:
                print(f"[Approval UI] open-tracking stats failed: {e}")
            self._send(200, data)
            return

        if path == "/api/hubspot/status":
            # Last HubSpot sync outcome (set by the daily auto-sync or manual sync)
            # so the dashboard can show "no new data available", etc.
            import apollo_agent
            state = apollo_agent._load_hubspot_state()
            self._send(200, state.get("last_result") or {})
            return

        if path == "/api/campaign/state":
            # Campaign Builder page: form + documents (proof points/keywords) +
            # current system prompt + saved template.
            import campaign_builder
            self._send(200, campaign_builder.get_state())
            return

        self._send(404, {"error": "Not found"})

    def do_POST(self):
        try:
            self._dispatch_post()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # Client closed the connection mid-response. Benign — see do_GET.
            pass
        except Exception as e:
            self._safe_500("POST", e)

    def _dispatch_post(self):
        path = urlparse(self.path).path
        if path not in (
            "/api/reply",
            "/api/cancel",
            "/api/marketing-prompt",
            "/api/manual-marketing",
            "/api/send-manual-marketing",
            "/api/marketing/apollo-campaign",
            "/api/marketing/apollo-campaign/send",
            "/api/apollo/fetch",
            "/api/apollo/send-all",
            "/api/apollo/generate-draft",
            "/api/apollo/send",
            "/api/apollo/discard",
            "/api/apollo/restore",
            "/api/apollo/prompt",
            "/api/hubspot/sync",
            "/api/linkedin/reply",
            "/api/linkedin/cancel",
            "/api/campaign/form",
            "/api/campaign/prompt",
            "/api/campaign/upload",
            "/api/campaign/link",
            "/api/campaign/doc/delete",
            "/api/campaign/generate",
            "/api/campaign/save",
        ):
            self._send(404, {"error": "Not found"})
            return

        try:
            payload = self._read_json()
            item_id = payload.get("id")
            final_draft = payload.get("final_draft", "")
            description = payload.get("description", "")
        except Exception:
            self._send(400, {"error": "Invalid JSON"})
            return

        # ── Campaign Builder endpoints ──────────────────────────────────────
        if path.startswith("/api/campaign/"):
            import campaign_builder
            if path == "/api/campaign/form":
                self._send(200, {"status": "ok", "form": campaign_builder.save_form(payload.get("form") or {})})
                return
            if path == "/api/campaign/prompt":
                campaign_builder.save_system_prompt(payload.get("prompt", ""))
                self._send(200, {"status": "ok"})
                return
            if path == "/api/campaign/upload":
                res = campaign_builder.add_document(
                    payload.get("filename", ""),
                    payload.get("content_b64", ""),
                    payload.get("content_type", ""),
                )
                self._send(400 if "error" in res else 200, res)
                return
            if path == "/api/campaign/link":
                res = campaign_builder.add_link(payload.get("url", ""))
                self._send(400 if "error" in res else 200, res)
                return
            if path == "/api/campaign/doc/delete":
                ok = campaign_builder.delete_document(payload.get("filename", ""))
                self._send(200, {"status": "ok", "deleted": ok})
                return
            if path == "/api/campaign/generate":
                res = campaign_builder.generate()
                self._send(400 if "error" in res else 200, res)
                return
            if path == "/api/campaign/save":
                camp = campaign_builder.save_campaign(payload.get("subject", ""), payload.get("body", ""))
                self._send(200, {"status": "ok", "campaign": camp})
                return

        if path == "/api/manual-marketing":
            if not description:
                self._send(400, {"error": "Missing description"})
                return
            
            print(f"Generating manual marketing campaign for: {description[:100]}...")
            result = generate_campaign_from_text(description)
            # Just return the message for review, don't send yet
            if result and (getattr(result, 'is_marketing_product_document', False) or getattr(result, 'linkedin_message', '')):
                self._send(200, {"status": "ok", "message": result.linkedin_message})
            else:
                print("Failed to generate campaign or document not recognized as marketing.")
                self._send(400, {"error": "Failed to generate campaign or description not recognized as marketing product please give more information related to it"})
            return

        if path == "/api/send-manual-marketing":
            if not LINKEDIN_ENABLED:
                self._send(403, {"error": "LinkedIn flow is disabled (set LINKEDIN_ENABLED=true to re-enable)."})
                return
            message = payload.get("message")
            profile_url = payload.get("profile_url")
            if not message:
                self._send(400, {"error": "Missing message"})
                return

            print(f"Sending manual campaign to LinkedIn ({profile_url or 'default profile'})...")
            success = send_dm.send_dm(message, profile_url=profile_url)
            if success:
                self._send(200, {"status": "ok"})
            else:
                self._send(500, {"error": "Message not send due to no connection with this account"})
            return

        if path == "/api/marketing/apollo-campaign":
            description = payload.get("description", "")
            keyword = payload.get("keyword", "trucking")
            roles_input = payload.get("roles", "")
            fetch_count = int(payload.get("fetch_count", 10))

            if not description:
                self._send(400, {"error": "Missing product description"})
                return

            if isinstance(roles_input, str):
                roles = [r.strip() for r in roles_input.split(",") if r.strip()]
            elif isinstance(roles_input, list):
                roles = [str(r).strip() for r in roles_input if str(r).strip()]
            else:
                roles = None

            job_id = str(uuid.uuid4())
            with _APOLLO_CAMPAIGN_JOBS_LOCK:
                _APOLLO_CAMPAIGN_JOBS[job_id] = {
                    "status": "running",
                    "progress_msg": "Starting...",
                    "description": description,
                    "message": None,
                    "total": 0,
                    "sent": 0,
                    "failed": 0,
                    "results": [],
                    "created_at": time.time(),
                }
            _save_marketing_campaigns_to_disk()

            t = threading.Thread(
                target=_run_apollo_campaign_job,
                args=(job_id, description, keyword, roles, fetch_count),
                daemon=True,
            )
            t.start()
            print(f"[Marketing Apollo] Started background job {job_id}")
            self._send(200, {"status": "started", "job_id": job_id})
            return

        if path == "/api/marketing/apollo-campaign/send":
            if not LINKEDIN_ENABLED:
                self._send(403, {"error": "LinkedIn flow is disabled (set LINKEDIN_ENABLED=true to re-enable)."})
                return
            job_id = payload.get("job_id")
            message = (payload.get("message") or "").strip() or None
            if not job_id:
                self._send(400, {"error": "Missing job_id"})
                return
            with _APOLLO_CAMPAIGN_JOBS_LOCK:
                job = _APOLLO_CAMPAIGN_JOBS.get(job_id)
                if not job:
                    self._send(404, {"error": "Job not found"})
                    return
                if job.get("status") != "preview_ready":
                    self._send(400, {"error": f"Job not in preview_ready state (current: {job.get('status')})"})
                    return
                if message:
                    job["message"] = message

            t = threading.Thread(
                target=_run_apollo_campaign_send_job,
                args=(job_id, message),
                daemon=True,
            )
            t.start()
            print(f"[Marketing Apollo] Send phase started for job {job_id}")
            self._send(200, {"status": "started", "job_id": job_id})
            return

        if path == "/api/marketing-prompt":
            new_prompt = payload.get("prompt")
            if new_prompt is not None:
                set_marketing_system_prompt(new_prompt)
                self._send(200, {"status": "ok", "prompt": new_prompt})
            else:
                self._send(400, {"error": "Missing prompt field"})
            return

        if path == "/api/apollo/prompt":
            import apollo_agent
            new_prompt = payload.get("prompt")
            if new_prompt is not None:
                apollo_agent.set_apollo_system_prompt(new_prompt)
                print(f"[Apollo CRM Server] Custom Apollo System Prompt saved persistently.")
                self._send(200, {"status": "ok", "prompt": new_prompt})
            else:
                self._send(400, {"error": "Missing prompt field"})
            return

        if path == "/api/apollo/send-all":
            # The edited Campaign Preview (one message for everyone). When present,
            # it's sent to all leads with {first_name}/{company} merged per email.
            subject_template = (payload.get("subject") or "").strip() or None
            body_template = (payload.get("body") or "").strip() or None
            job_id = str(uuid.uuid4())
            # Single-flight guard: refuse a second campaign while one is already
            # running, so a rapid double-click can't email some contacts twice.
            # Check-and-register atomically under the lock.
            with _SEND_ALL_JOBS_LOCK:
                busy = any(j.get("status") == "running" for j in _SEND_ALL_JOBS.values())
                if not busy:
                    _SEND_ALL_JOBS[job_id] = {"status": "running", "logs": [], "total": 0, "sent": 0, "failed": 0}
            if busy:
                self._send(409, {"status": "busy",
                                 "error": "A campaign send is already in progress — please wait for it to finish."})
                return
            t = threading.Thread(
                target=_run_send_all_job,
                args=(job_id, subject_template, body_template),
                daemon=True,
            )
            t.start()
            print(f"[Send-All] Started background job {job_id}")
            self._send(200, {"status": "started", "job_id": job_id})
            return

        if path == "/api/hubspot/sync":
            import apollo_agent
            from config import HUBSPOT_SYNC_ENABLED
            if not HUBSPOT_SYNC_ENABLED:
                self._send(403, {"status": "disabled", "imported": 0,
                                 "message": "HubSpot sync is disabled (set HUBSPOT_SYNC_ENABLED=true)."})
                return
            # Synchronous: the sync only fetches + imports (no per-contact AI
            # drafts), so it's fast. Return the real outcome for the UI toast.
            summary = apollo_agent.sync_hubspot_contacts(force=True)
            print(f"[HubSpot Sync now] {summary}")
            self._send(200, summary)
            return

        if path == "/api/apollo/fetch":
            import apollo_agent
            fetch_count = payload.get("fetch_count", 100)
            keyword = payload.get("keyword", "trucking")
            roles_input = payload.get("roles", [])

            # clean up roles if it's a list or parse comma-separated values
            if isinstance(roles_input, str):
                roles = [r.strip() for r in roles_input.split(",") if r.strip()]
            elif isinstance(roles_input, list):
                roles = [str(r).strip() for r in roles_input if str(r).strip()]
            else:
                roles = None

            print(f"[Apollo CRM Server] Request to fetch leads via Apify. fetch_count={fetch_count}, keyword='{keyword}', roles={roles}")
            result_msg = apollo_agent.fetch_apollo_leads(fetch_count=fetch_count, keyword=keyword, roles=roles)
            print(f"[Apollo CRM Server] Lead fetch completed. Outcome: {result_msg}")
            self._send(200, {"status": "ok", "message": result_msg})
            return

        if path == "/api/apollo/generate-draft":
            import apollo_agent
            email = payload.get("email")
            if not email:
                print("[Apollo CRM Server] ERROR: generate-draft missing email parameter")
                self._send(400, {"error": "Missing email"})
                return
            print(f"[Apollo CRM Server] Generating personalized OpenAI marketing draft for: {email}")
            res = apollo_agent.generate_campaign_draft(email)
            if "error" in res:
                print(f"[Apollo CRM Server] ERROR: Draft generation failed: {res['error']}")
                self._send(400, res)
            else:
                print(f"[Apollo CRM Server] Draft generated successfully for: {email}")
                self._send(200, res)
            return

        if path == "/api/apollo/send":
            import apollo_agent
            import tracking
            from gmail import Gmail

            email = payload.get("email")
            subject = payload.get("subject")
            body = payload.get("body")
            
            if not email or not subject or not body:
                print(f"[Apollo CRM Server] ERROR: send outbound missing fields. email={email}, subject={subject is not None}")
                self._send(400, {"error": "Missing email, subject, or body"})
                return
                
            try:
                print(f"[Apollo CRM Server] Dispatching outbound Gmail email to {email} (Subject: {subject[:50]}...)")
                g = Gmail()
                success = tracking.tracked_send(
                    g, email, subject, body,
                    contact_id=email, name=payload.get("name") or "", kind="campaign",
                )
                if success:
                    print(f"[Apollo CRM Server] Outbound email successfully sent to {email} and saved in Sent Items.")
                    # Update CRM state + arm the follow-up scheduler (1st email
                    # of up to MAX_TOTAL_EMAILS; next attempt in 3 days).
                    with apollo_agent.CRM_LOCK:
                        contacts = apollo_agent.load_contacts()
                        contact = next((c for c in contacts if c["email"] == email), None)
                        if contact:
                            apollo_agent._init_followup_state(contact, subject, body)
                            apollo_agent.save_contacts(contacts)
                    self._send(200, {"status": "ok"})
                else:
                    print(f"[Apollo CRM Server] ERROR: Gmail API returned failure when sending email to {email}")
                    self._send(500, {"error": "Failed to send email via Gmail. Check server console/token cache."})
            except Exception as e:
                print(f"[Apollo CRM Server] EXCEPTION: Outbound Graph send error for {email}: {e}")
                self._send(500, {"error": f"Error sending email: {str(e)}"})
            return

        if path == "/api/apollo/discard":
            import apollo_agent
            email = payload.get("email")
            if not email:
                print("[Apollo CRM Server] ERROR: discard missing email parameter")
                self._send(400, {"error": "Missing email"})
                return
            print(f"[Apollo CRM Server] Discarding lead in database: {email}")
            with apollo_agent.CRM_LOCK:
                contacts = apollo_agent.load_contacts()
                contact = next((c for c in contacts if c["email"] == email), None)
                if contact:
                    contact["status"] = "Discarded"
                    apollo_agent.save_contacts(contacts)
                    print(f"[Apollo CRM Server] Lead {email} successfully marked as Discarded")
                    self._send(200, {"status": "ok"})
                else:
                    print(f"[Apollo CRM Server] ERROR: Lead not found for discard: {email}")
                    self._send(404, {"error": "Lead not found"})
            return

        if path == "/api/apollo/restore":
            import apollo_agent
            email = payload.get("email")
            if not email:
                print("[Apollo CRM Server] ERROR: restore missing email parameter")
                self._send(400, {"error": "Missing email"})
                return
            print(f"[Apollo CRM Server] Restoring lead in database: {email}")
            with apollo_agent.CRM_LOCK:
                contacts = apollo_agent.load_contacts()
                contact = next((c for c in contacts if c["email"] == email), None)
                if contact:
                    contact["status"] = "Lead Fetched"
                    contact["subject"] = None
                    contact["draft"] = None
                    apollo_agent.save_contacts(contacts)
                    # Clear the idempotency log so a restored lead can be
                    # re-sent by "Send Campaign to All" (else it's silently skipped).
                    apollo_agent._unrecord_campaign_sent(email)
                    print(f"[Apollo CRM Server] Lead {email} successfully restored to Fetched status.")
                    self._send(200, {"status": "ok"})
                else:
                    print(f"[Apollo CRM Server] ERROR: Lead not found for restore: {email}")
                    self._send(404, {"error": "Lead not found"})
            return


        if path in ("/api/linkedin/reply", "/api/linkedin/cancel"):
            with _LINKEDIN_ITEMS_LOCK:
                li_item = _LINKEDIN_ITEMS.get(item_id)
                if not li_item:
                    self._send(404, {"error": "LinkedIn approval item not found"})
                    return
                if li_item["result"]["status"] != "pending":
                    self._send(400, {"error": "Already decided"})
                    return
                if path == "/api/linkedin/reply":
                    li_item["result"]["status"] = "approved"
                    li_item["result"]["final_draft"] = final_draft
                else:
                    li_item["result"]["status"] = "cancelled"
                    li_item["result"]["final_draft"] = None
            self._send(200, {"status": "ok"})
            return

        with _ITEMS_LOCK:
            item = _ITEMS.get(item_id)
            if not item:
                self._send(404, {"error": "Approval item not found"})
                return

            if item["result"]["status"] != "pending":
                self._send(400, {"error": "Already decided"})
                return

            if path == "/api/reply":
                item["result"]["status"] = "approved"
                item["result"]["final_draft"] = final_draft
                decision = "reply"
            else:
                item["result"]["status"] = "cancelled"
                item["result"]["final_draft"] = None
                decision = "cancel"

            ev = item.get("event")
            if ev is not None:
                ev.set()

        # "cancelled" is final at click time. "replied" is NOT counted here —
        # it's incremented only after the main loop CONFIRMS the send
        # (record_reply_sent), so the KPI reflects real sends, not approvals
        # that might still fail to send.
        if decision == "cancel":
            with _STATS_LOCK:
                _STATS["cancelled"] += 1
        _save_items_to_disk()   # persist the decision so it survives a restart

        self._send(200, {"status": "ok"})


def _start_pixel_server_once():
    """Start the tiny PUBLIC tracking-pixel server once (non-blocking). Bound to
    PIXEL_HOST:PIXEL_PORT (default 127.0.0.1:8788 — the Tailscale Funnel forwards
    its public URL to this local port). Serves ONLY /track/open.gif. Must be
    called while holding _SERVER_LOCK (it's invoked from _start_server_once)."""
    global _PIXEL_SERVER
    if _PIXEL_SERVER:
        return
    try:
        _PIXEL_SERVER = ThreadingHTTPServer((PIXEL_HOST, PIXEL_PORT), PixelRequestHandler)
    except OSError as e:
        _PIXEL_SERVER = None
        print(
            f"Could not start the tracking-pixel server on {PIXEL_HOST}:{PIXEL_PORT}: {e}. "
            f"Set PIXEL_PORT to a free port. (Open-tracking via the funnel won't work "
            f"until this starts; the dashboard is unaffected.)"
        )
        return
    threading.Thread(target=_PIXEL_SERVER.serve_forever, daemon=True).start()
    print(
        f"Tracking-pixel server running at http://{PIXEL_HOST}:{PIXEL_PORT}/track/open.gif "
        f"— point your Tailscale Funnel at port {PIXEL_PORT} (NOT {APPROVAL_PORT})."
    )


def _start_server_once():
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER:
            return

        # Restore previous Marketing Agent campaign history from disk so the
        # feed survives process restarts (parallels how Apollo CRM contacts
        # persist via Email_contacts.json).
        _load_marketing_campaigns_from_disk()
        # Restore any approved/pending replies queued before a restart so they
        # aren't silently lost (the main loop will send the approved ones).
        _load_items_from_disk()

        try:
            _SERVER = ThreadingHTTPServer(
                (APPROVAL_HOST, APPROVAL_PORT), ApprovalRequestHandler
            )
        except OSError as e:
            _SERVER = None
            print(
                f"Could not start the approval web UI on {APPROVAL_URL}: {e}. "
                f"Port {APPROVAL_PORT} may already be in use (another instance running?). "
                "Set APPROVAL_PORT/PORT to a free port and restart."
            )
            raise
        thread = threading.Thread(target=_SERVER.serve_forever, daemon=True)
        thread.start()
        print(f"Approval web UI running at {APPROVAL_URL}")

        # Public tracking-pixel server (non-fatal: open-tracking degrades, the
        # dashboard does not). Point the Tailscale Funnel at PIXEL_PORT.
        try:
            _start_pixel_server_once()
        except Exception as e:
            print(f"Could not start the tracking-pixel server: {e}")

        # Background schedulers (non-fatal: the UI is already serving above, so a
        # scheduler-start hiccup must not bring down the whole dashboard).
        # Email follow-up scheduler — sends 2nd..5th emails 3 days apart to any
        # 'Sent' contact who hasn't replied. Daily HubSpot lead sync pulls leads.
        try:
            _start_followup_scheduler()
        except Exception as e:
            print(f"Could not start the follow-up scheduler: {e}")
        try:
            _start_hubspot_sync_scheduler()
        except Exception as e:
            print(f"Could not start the HubSpot sync scheduler: {e}")

        try:
            webbrowser.open(APPROVAL_URL)
        except Exception:
            pass


def ensure_approval_server():
    """Start the HTTP UI once (non-blocking). Safe to call from main loop."""
    _start_server_once()


def enqueue_approval(email_data, draft, original_campaign=None):
    """
    Add an email + draft to the approval queue without blocking the agent loop.
    The UI updates via polling; the main process should call pop_completed_approvals()
    periodically to send replies and clear completed items.

    original_campaign: optional {"subject": str, "body": str, "company": str, "name": str}
    describing the outbound campaign this inbound email is a reply to. Surfaced in
    the approval card so the human reviewer sees what was originally sent.
    """
    _start_server_once()
    item_id = str(uuid.uuid4())
    item = {
        "email_data": email_data,
        "draft": draft,
        "original_campaign": original_campaign,
        "event": None,
        "result": {"status": "pending", "final_draft": None},
        "created_at": time.time(),
    }
    with _ITEMS_LOCK:
        _ITEMS[item_id] = item
    with _STATS_LOCK:
        _STATS["total_queued"] += 1
    _save_items_to_disk()
    print(f"Queued for approval: {email_data.get('subject')} → open {APPROVAL_URL}")
    return item_id


def pop_completed_approvals():
    """
    Return and remove all items that were approved or cancelled in the UI.
    Each entry: {"email_data", "approved": bool, "final_draft": str|None}.
    """
    done = []
    with _ITEMS_LOCK:
        to_pop = []
        for item_id, item in list(_ITEMS.items()):
            status = item["result"]["status"]
            if status == "pending":
                continue
            done.append(
                {
                    "id": item_id,
                    "email_data": item["email_data"],
                    "approved": status == "approved",
                    "final_draft": item["result"].get("final_draft"),
                }
            )
            to_pop.append(item_id)
        for item_id in to_pop:
            _ITEMS.pop(item_id, None)
    if to_pop:
        _save_items_to_disk()   # persist the removals so they don't reload
    return done


def record_reply_sent():
    """Called by the main loop AFTER an approved reply is confirmed sent, so the
    'Replies Sent' KPI counts actual sends — not approvals that may fail to send."""
    with _STATS_LOCK:
        _STATS["replied"] += 1


# ───────────────────────────────────────────────────────────────────────────
# LinkedIn DM approval queue (parallel to the email queue above)
# ───────────────────────────────────────────────────────────────────────────

def enqueue_linkedin_approval(linkedin_data, draft, original_campaign=None):
    """Queue an inbound LinkedIn DM + its AI-drafted reply for human approval.

    linkedin_data: {
        "thread_url":        str,
        "other_profile_url": str,    # used as the send target when approved
        "other_name":        str,
        "latest_text":       str,    # the incoming message that triggered this
        "latest_ts":         str,
        "latest_id":         str,    # stable hash, used for dedupe
        "messages":          list[{sender, text, ts}],  # full thread chronological
    }
    draft: AI-generated reply text
    original_campaign: {"body": str, "name": str, "company": str} for the UI card
    """
    _start_server_once()
    item_id = str(uuid.uuid4())
    item = {
        "linkedin_data": linkedin_data,
        "draft": draft,
        "original_campaign": original_campaign,
        "result": {"status": "pending", "final_draft": None},
        "created_at": time.time(),
    }
    with _LINKEDIN_ITEMS_LOCK:
        _LINKEDIN_ITEMS[item_id] = item
    print(f"Queued LinkedIn DM for approval: from {linkedin_data.get('other_name')!r}"
          f" via {linkedin_data.get('other_profile_url')} -> open {APPROVAL_URL}")
    return item_id


def pop_completed_linkedin_approvals():
    """Return and remove LinkedIn items that were approved or cancelled in the UI.
    Each entry: {"linkedin_data", "approved": bool, "final_draft": str|None}."""
    done = []
    with _LINKEDIN_ITEMS_LOCK:
        to_pop = []
        for item_id, item in list(_LINKEDIN_ITEMS.items()):
            status = item["result"]["status"]
            if status == "pending":
                continue
            done.append({
                "id": item_id,
                "linkedin_data": item["linkedin_data"],
                "approved": status == "approved",
                "final_draft": item["result"].get("final_draft"),
            })
            to_pop.append(item_id)
        for item_id in to_pop:
            _LINKEDIN_ITEMS.pop(item_id, None)
    return done


def linkedin_queue_has_message_id(message_id: str) -> bool:
    """Check if a given inbound LinkedIn message ID is already pending in the
    approval queue. Used by main1.py to avoid re-queueing the same message on
    every poll while it's awaiting human action."""
    if not message_id:
        return False
    with _LINKEDIN_ITEMS_LOCK:
        for item in _LINKEDIN_ITEMS.values():
            if item["result"]["status"] != "pending":
                continue
            if (item.get("linkedin_data") or {}).get("latest_id") == message_id:
                return True
    return False


def _add_approval_item(email_data, draft):
    item_id = str(uuid.uuid4())
    event = threading.Event()
    item = {
        "email_data": email_data,
        "draft": draft,
        "event": event,
        "result": {"status": "pending", "final_draft": None},
        "created_at": time.time(),
    }
    with _ITEMS_LOCK:
        _ITEMS[item_id] = item
    with _STATS_LOCK:
        _STATS["total_queued"] += 1
    return item_id, item


def _remove_approval_item(item_id):
    with _ITEMS_LOCK:
        _ITEMS.pop(item_id, None)


def get_approval(email_data, draft, ai_agent_module, history=None, attachment_context=None):
    """Blocking approval (legacy). Prefer enqueue_approval + pop_completed_approvals in new code."""
    _start_server_once()
    item_id, item = _add_approval_item(email_data, draft)
    print(f"Open {APPROVAL_URL} to approve or cancel the pending reply.")

    item["event"].wait()
    result = item["result"]
    _remove_approval_item(item_id)

    if result["status"] == "approved":
        return True, result["final_draft"]
    return False, None
