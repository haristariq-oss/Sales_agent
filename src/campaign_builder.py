"""
campaign_builder.py
-----------------------------------------------------------------
Document-grounded campaign generator for the "Campaign Builder" page.

The operator builds the outbound campaign template from any combination of three
inputs (AT LEAST ONE required):
  1. Form         — company/product, sender name, goal, value props
  2. Documents    — PDF / DOCX / TXT / MD uploaded; GPT-4o extracts proof points + keywords
  3. System Prompt — editable rules (shared with apollo_agent's prompt file)

Priority when several are present: **Form + Documents lead** the content; the
System Prompt supplies tone/rules on top. With only the System Prompt it behaves
like the existing template generator.

State persists in flat JSON (no DB), matching the rest of the app:
  data/campaign_builder.json   — form, documents (proof points/keywords), saved template
  data/campaign_docs/<file>    — the uploaded source files
"""
from __future__ import annotations

import base64
import html as _htmlmod
import ipaddress
import json
import os
import re
import socket
import threading
from datetime import datetime, timezone
from urllib.parse import urldefrag, urljoin, urlparse

import openai
import requests

import paths
from config import OPENAI_API_KEY
from marketing_campaign_agent import extract_text
from apollo_agent import (
    PROMPT_FILE,
    get_apollo_system_prompt,
    set_apollo_system_prompt,
)

openai.api_key = OPENAI_API_KEY

_LOCK = threading.RLock()
STATE_FILE = paths.data("campaign_builder.json")
DOCS_DIR = paths.data("campaign_docs")

# Cap per-document text fed to the model (cost control).
MAX_DOC_CHARS = 12000
FORM_FIELDS = ("company", "product", "sender_name", "goal", "value_props")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty_state() -> dict:
    return {"form": {k: "" for k in FORM_FIELDS}, "documents": [], "campaign": {"subject": "", "body": ""}}


def _load() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return _empty_state()
        data.setdefault("form", {k: "" for k in FORM_FIELDS})
        data.setdefault("documents", [])
        data.setdefault("campaign", {"subject": "", "body": ""})
        return data
    except (OSError, ValueError):
        return _empty_state()


def _save(data: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, STATE_FILE)
        return True
    except OSError:
        return False


def _strip_json_fences(content: str) -> str:
    content = (content or "").strip()
    if content.lower().startswith("```json"):
        content = content[7:]
    elif content.startswith("```"):
        content = content[3:]
    if content.endswith("```"):
        content = content[:-3]
    return content.strip()


NEUTRAL_PERSONA = (
    "You are an expert B2B sales copywriter. Write a concise, warm, professional "
    "cold-outreach email grounded only in the material the user provides."
)

# Brand-NEUTRAL output rules for the Campaign Builder. (Unlike apollo_agent's
# SYSTEM_PROMPT_RULES, this never hard-codes a 'DriverBook Team' sign-off — the
# sign-off comes from the form's sender name or the campaign's own company, so a
# Pizza campaign isn't signed 'DriverBook Team'.)
CAMPAIGN_RULES = """
You MUST return STRICT JSON with exactly two keys: "subject" and "body". No markdown code fences.

RULES:
1. The subject line must be professional, natural, and click-worthy.
2. Use the {first_name} and {company} merge tokens (they are filled in per recipient).
3. Keep it warm, concise, and focused on the value to the recipient.
4. NEVER use bracketed placeholders like [Your Name], [Your Company], [Your Position], or [Date]. The email must be 100% ready to send with no blanks to fill in.
5. End with a polite, low-pressure call to action.
6. Sign off and refer to the sender using the SENDER's real identity: the given sender name if provided, otherwise the actual company/brand name found in the brief, documents, or links. NEVER write "[Your Company]" or any bracketed placeholder, and never invent an unrelated brand.
"""


def _raw_system_prompt() -> str:
    """The exact saved system prompt, or '' if the user cleared it. Unlike
    get_apollo_system_prompt() this does NOT fall back to the DriverBook default,
    so a cleared prompt truly means 'no system prompt' (form + docs then drive)."""
    try:
        with open(PROMPT_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _parse_campaign_json(content: str) -> dict | None:
    """Parse {subject, body} from a model response, tolerating prose/markdown
    around the JSON. Returns a dict or None."""
    s = _strip_json_fences(content)
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        m = re.search(r"\{.*\}", s, re.S)  # fall back to the first {...} block
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------
# State accessors (used by the UI)
# ---------------------------------------------------------------------------

def get_state() -> dict:
    """Full builder state for the page: form, documents (proof points/keywords,
    no raw text), the current + default system prompt, and the saved template."""
    with _LOCK:
        data = _load()
    docs = [
        {
            "filename": d.get("filename"),
            "type": d.get("type", "file"),
            "url": d.get("url"),
            "pages": len(d.get("pages") or []),
            "char_count": d.get("char_count", 0),
            "proof_points": d.get("proof_points", []),
            "keywords": d.get("keywords", []),
            "indexed_at": d.get("indexed_at"),
        }
        for d in data.get("documents", [])
    ]
    return {
        "form": data.get("form", {k: "" for k in FORM_FIELDS}),
        "documents": docs,
        "system_prompt": get_apollo_system_prompt(),
        "campaign": data.get("campaign", {"subject": "", "body": ""}),
    }


def save_form(form: dict) -> dict:
    with _LOCK:
        data = _load()
        data["form"] = {k: str((form or {}).get(k, "") or "").strip() for k in FORM_FIELDS}
        _save(data)
    return data["form"]


def save_system_prompt(text: str) -> None:
    """Persist the editable system prompt (shared with the email-agent prompt)."""
    set_apollo_system_prompt(text or "")


def get_saved_campaign() -> dict | None:
    """Saved template, or None when nothing built yet — used by the send page."""
    with _LOCK:
        data = _load()
    camp = data.get("campaign") or {}
    if (camp.get("subject") or "").strip() and (camp.get("body") or "").strip():
        return {"subject": camp["subject"], "body": camp["body"]}
    return None


def save_campaign(subject: str, body: str) -> dict:
    with _LOCK:
        data = _load()
        data["campaign"] = {"subject": (subject or "").strip(), "body": (body or "").strip()}
        _save(data)
    return data["campaign"]


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

def _safe_name(filename: str) -> str:
    base = os.path.basename(filename or "document")
    return re.sub(r"[^A-Za-z0-9._-]", "_", base) or "document"


def _extract_proof_points(text: str, filename: str) -> dict:
    """GPT-4o → {proof_points: [...], keywords: [...]} for outreach grounding."""
    snippet = (text or "")[:MAX_DOC_CHARS]
    if not snippet.strip():
        return {"proof_points": [], "keywords": []}
    system = (
        "You extract sales-outreach material from a company/product document. "
        'Return STRICT JSON with two keys: "proof_points" (up to 10 short, factual '
        "feature/benefit bullets, faithful to the document) and \"keywords\" (up to "
        "12 short topic tags). No markdown, no commentary."
    )
    try:
        resp = openai.chat.completions.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": f"Document: {filename}\n\n{snippet}"},
            ],
            temperature=0.2,
            max_tokens=700,
        )
        data = json.loads(_strip_json_fences(resp.choices[0].message.content))
        pps = [str(p).strip() for p in (data.get("proof_points") or []) if str(p).strip()][:10]
        kws = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()][:12]
        return {"proof_points": pps, "keywords": kws}
    except Exception as e:  # noqa: BLE001
        print(f"[campaign_builder] proof-point extraction failed for {filename}: {e}")
        return {"proof_points": [], "keywords": []}


def add_document(filename: str, content_b64: str, content_type: str = "") -> dict:
    """Decode an uploaded file, extract its text + proof points, and store it.
    Returns the stored document record (or {"error": ...})."""
    if not filename:
        return {"error": "Missing filename"}
    try:
        raw = base64.b64decode(content_b64 or "", validate=False)
    except Exception:
        return {"error": "Could not decode file content"}
    if not raw:
        return {"error": "Empty file"}

    text = extract_text(raw, filename, content_type or "")
    if not (text or "").strip():
        return {"error": "Could not read any text from this file (unsupported or empty)."}

    try:
        os.makedirs(DOCS_DIR, exist_ok=True)
        stored_as = _safe_name(filename)
        with open(os.path.join(DOCS_DIR, stored_as), "wb") as fh:
            fh.write(raw)
    except OSError as e:
        print(f"[campaign_builder] could not save doc {filename}: {e}")
        stored_as = _safe_name(filename)

    extracted = _extract_proof_points(text, filename)
    record = {
        "filename": filename,
        "stored_as": stored_as,
        "char_count": len(text),
        "proof_points": extracted["proof_points"],
        "keywords": extracted["keywords"],
        "indexed_at": _now(),
    }
    with _LOCK:
        data = _load()
        # Replace any existing doc with the same filename.
        data["documents"] = [d for d in data.get("documents", []) if d.get("filename") != filename]
        data["documents"].append(record)
        _save(data)
    return {k: record[k] for k in ("filename", "char_count", "proof_points", "keywords", "indexed_at")}


def delete_document(filename: str) -> bool:
    with _LOCK:
        data = _load()
        before = len(data.get("documents", []))
        kept, removed = [], []
        for d in data.get("documents", []):
            (removed if d.get("filename") == filename else kept).append(d)
        data["documents"] = kept
        _save(data)
    for d in removed:
        stored = d.get("stored_as")
        if stored:                       # link entries have no file to remove
            try:
                os.remove(os.path.join(DOCS_DIR, stored))
            except OSError:
                pass
    return len(kept) < before


# ---------------------------------------------------------------------------
# Links (nested / same-domain crawl, depth 1)
# ---------------------------------------------------------------------------

CRAWL_MAX_PAGES = 8          # seed + up to this many same-domain pages
CRAWL_TIMEOUT = 20           # seconds per page fetch
CRAWL_MAX_REDIRECTS = 5      # redirect hops to follow (each re-validated, SSRF guard)
MAX_LINK_CHARS = 16000       # combined crawled text fed to the model (cost control)
_BROWSER_UA = {"User-Agent": "Mozilla/5.0 (compatible; AI-Email-Agent link extractor)"}
_SKIP_EXT = (
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
    ".zip", ".mp4", ".mp3", ".css", ".js", ".woff", ".woff2",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
)


def _link_html_to_text(raw_html: str) -> str:
    """Stdlib HTML -> readable text: drop script/style, tags to breaks, unescape."""
    if not raw_html:
        return ""
    t = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1>", " ", raw_html)
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|section|article|header|footer|table|ul|ol)\s*>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = _htmlmod.unescape(t).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(ln for ln in lines if ln)).strip()


def _same_domain_links(raw_html: str, base_url: str) -> list:
    """Absolute, same-domain, fragment-stripped page links from <a href>."""
    base_host = urlparse(base_url).netloc.lower()
    out, seen = [], set()
    for m in re.finditer(r'(?is)<a\s[^>]*href\s*=\s*["\']([^"\']+)["\']', raw_html):
        href = (m.group(1) or "").strip()
        if not href or href.lower().startswith(("mailto:", "tel:", "javascript:", "data:", "#")):
            continue
        absu = urldefrag(urljoin(base_url, href))[0]   # resolve relative + drop #fragment
        p = urlparse(absu)
        if p.scheme not in ("http", "https") or p.netloc.lower() != base_host:
            continue
        if absu.lower().endswith(_SKIP_EXT) or absu in seen:
            continue
        seen.add(absu)
        out.append(absu)
    return out


# --- SSRF guard --------------------------------------------------------------
# The crawler fetches operator-supplied URLs, so a malicious/typo URL must not be
# allowed to reach internal services (localhost, RFC1918 LANs, the cloud metadata
# endpoint 169.254.169.254, etc.). We resolve the host and reject any IP that is
# private/loopback/link-local/reserved/multicast — and we re-check on every
# redirect hop, because a public page can 30x-redirect to an internal target.

def _host_ips(host: str) -> list:
    """Resolve a hostname to its IP strings (IPv4 + IPv6). [] on failure.
    Wrapped so tests can stub DNS without real network access."""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return []
    return [info[4][0].split("%")[0] for info in infos]   # drop IPv6 scope id


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")   # RFC 6598 shared space (Tailscale / carrier NAT)


def _is_blocked_ip(ip: str) -> bool:
    """True if the address is not a normal public host (SSRF target)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True   # unparseable -> refuse
    # IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) is a classic bypass — judge the
    # embedded IPv4 instead.
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    if (
        addr.is_private or addr.is_loopback or addr.is_link_local
        or addr.is_reserved or addr.is_multicast or addr.is_unspecified
    ):
        return True
    # RFC 6598 CGNAT range isn't flagged by is_private on some Python versions.
    if addr.version == 4 and addr in _CGNAT_NET:
        return True
    return False


def _url_is_safe(url: str) -> tuple:
    """(ok, reason). Rejects non-http(s) URLs and hosts that resolve to a
    private/internal address. Public sites pass unchanged."""
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return False, "only http(s) URLs are allowed"
    host = p.hostname
    if not host:
        return False, "URL has no host"
    ips = _host_ips(host)
    if not ips:
        return False, "could not resolve host"
    for ip in ips:
        if _is_blocked_ip(ip):
            return False, f"host resolves to a private/internal address ({ip})"
    return True, ""


def _fetch_html(url: str) -> str:
    """GET a URL and return HTML text ('' on any error/non-HTML/blocked address).
    Never raises. Follows redirects manually, re-validating each hop against the
    SSRF guard so a public seed can't be 30x-redirected to an internal host."""
    current = url
    try:
        for _ in range(CRAWL_MAX_REDIRECTS + 1):
            ok, reason = _url_is_safe(current)
            if not ok:
                print(f"[campaign_builder] blocked link fetch {current}: {reason}")
                return ""
            resp = requests.get(
                current, headers=_BROWSER_UA, timeout=CRAWL_TIMEOUT,
                allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    return ""
                current = urljoin(current, loc)   # resolve relative redirects
                continue
            break
        else:
            print(f"[campaign_builder] too many redirects for {url}")
            return ""
    except Exception as e:  # noqa: BLE001
        print(f"[campaign_builder] link fetch failed {url}: {e}")
        return ""
    if resp.status_code != 200:
        return ""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if ctype and "html" not in ctype and "text" not in ctype:
        return ""   # skip binaries / non-HTML
    return resp.text or ""


def add_link(url: str) -> dict:
    """Crawl a seed URL + its same-domain links (depth 1, capped), combine the
    text, extract proof points, and store as one 'link' source. Returns the stored
    summary or {"error": ...}."""
    url = (url or "").strip()
    if not url:
        return {"error": "Missing URL"}
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"error": "Enter a valid http(s) URL."}

    seed_url = urldefrag(url)[0]
    seed_html = _fetch_html(seed_url)
    if not seed_html:
        return {"error": "Could not fetch that URL (unreachable or not an HTML page)."}

    pages = {seed_url: _link_html_to_text(seed_html)}   # url -> text (insertion order)
    for link in _same_domain_links(seed_html, seed_url):
        if len(pages) >= CRAWL_MAX_PAGES:
            break
        if link in pages:
            continue
        txt = _link_html_to_text(_fetch_html(link))
        if txt:
            pages[link] = txt

    combined = ""
    for u, t in pages.items():
        combined += f"\n\n# Source: {u}\n{t}"
        if len(combined) >= MAX_LINK_CHARS:
            combined = combined[:MAX_LINK_CHARS]
            break
    if not combined.strip():
        return {"error": "No readable text found at that link."}

    display = parsed.netloc or seed_url
    extracted = _extract_proof_points(combined, display)
    record = {
        "filename": display,
        "type": "link",
        "url": seed_url,
        "pages": list(pages.keys()),
        "char_count": len(combined),
        "proof_points": extracted["proof_points"],
        "keywords": extracted["keywords"],
        "indexed_at": _now(),
    }
    with _LOCK:
        data = _load()
        data["documents"] = [
            d for d in data.get("documents", [])
            if d.get("url") != seed_url and d.get("filename") != display
        ]
        data["documents"].append(record)
        _save(data)
    return {
        "filename": display, "url": seed_url, "pages_crawled": len(pages),
        "proof_points": extracted["proof_points"], "keywords": extracted["keywords"],
        "char_count": len(combined), "indexed_at": record["indexed_at"],
    }


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def _form_lines(form: dict) -> list[str]:
    labels = {
        "company": "Company / Product",
        "product": "Product / Offering",
        "sender_name": "Sender name",
        "goal": "Campaign goal",
        "value_props": "Value propositions",
    }
    out = []
    for key in FORM_FIELDS:
        val = (form.get(key) or "").strip()
        if val:
            out.append(f"- {labels[key]}: {val}")
    return out


def generate() -> dict:
    """Generate ONE reusable campaign template ({first_name}/{company} tokens)
    from whatever inputs are present. Priority: Form + Documents lead; System
    Prompt adds tone/rules. Returns {"subject","body"} or {"error": ...}."""
    with _LOCK:
        data = _load()
    form = data.get("form") or {}
    docs = data.get("documents") or []
    system_prompt = _raw_system_prompt()   # '' if the user cleared it (no default fallback)

    form_lines = _form_lines(form)
    proof_points: list[str] = []
    for d in docs:
        for pp in (d.get("proof_points") or [])[:10]:
            proof_points.append(str(pp).strip())

    has_form = bool(form_lines)
    has_docs = bool(proof_points)
    has_prompt = bool(system_prompt)
    if not (has_form or has_docs or has_prompt):
        return {"error": "Add at least one of: form details, an uploaded document, or a system prompt."}

    # System message = persona/tone + the strict-JSON + anti-placeholder rules.
    # If the prompt was cleared, use a neutral persona so Form + Docs fully drive
    # the email (no conflicting hard-coded persona).
    persona = system_prompt if has_prompt else NEUTRAL_PERSONA
    system_msg = persona + "\n\n" + CAMPAIGN_RULES

    if has_form or has_docs:
        # Form + Documents are the PRIMARY source.
        sender = (form.get("sender_name") or "").strip()
        parts = [
            "Write ONE reusable cold-outreach email TEMPLATE for a B2B campaign.",
            "Use the {first_name} and {company} merge tokens (they are filled per recipient).",
            "Use the material below as the PRIMARY source of facts; the system rules set the tone.",
            "",
        ]
        if has_form:
            parts.append("CAMPAIGN BRIEF:")
            parts.extend(form_lines)
            parts.append("")
        if has_docs:
            parts.append("PROOF POINTS FROM UPLOADED DOCUMENTS (ground the email in these):")
            parts.extend(f"- {pp}" for pp in proof_points[:25])
            parts.append("")
        if sender:
            parts.append(f'Sign off as "{sender}".')
        else:
            parts.append(
                "This email is sent ON BEHALF OF the company/brand the material above "
                "is about. Refer to the sender and sign off using THAT real name (the "
                "brand named in the brief, documents, or links) — never write "
                "\"[Your Company]\", \"[Your Name]\", or any bracketed placeholder, and "
                "never invent an unrelated brand."
            )
        parts.append('Output STRICT JSON {"subject": "...", "body": "..."}.')
        user_prompt = "\n".join(parts)
    else:
        # Only the system prompt is present → behave like the legacy generator.
        user_prompt = (
            "Write the reusable outreach email template now. Use the {first_name} "
            'and {company} tokens. Output STRICT JSON {"subject": "...", "body": "..."}.'
        )

    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_prompt},
    ]
    parsed = None
    last_err = "no response"
    for attempt in range(2):  # one retry — models occasionally return prose/empty
        try:
            resp = openai.chat.completions.create(
                model="gpt-4o", messages=messages, temperature=0.7, max_tokens=800,
            )
            content = resp.choices[0].message.content if resp.choices else ""
            parsed = _parse_campaign_json(content)
            if parsed:
                break
            last_err = "model returned no valid JSON"
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
            print(f"[campaign_builder] generation attempt {attempt + 1} failed: {e}")

    if not parsed:
        return {"error": f"Could not generate a valid template ({last_err}). Please try again."}

    subject = (parsed.get("subject") or "").strip()
    body = (parsed.get("body") or "").strip()
    if not body:
        return {"error": "The model returned an empty email body. Please try again."}
    with _LOCK:
        data = _load()
        data["campaign"] = {"subject": subject, "body": body}
        _save(data)
    return {"subject": subject, "body": body}
