# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An autonomous AI sales/outreach agent for "Galaxy Pharma" (sender identity: Dalbir Bains). It runs two channels — **Outlook email** and **LinkedIn DMs** — with a **human-in-the-loop web dashboard** for approving every AI-drafted reply before it sends. It also does lead-finding (Apify), cold outreach, and automated multi-step follow-ups.

## Repo layout

Code lives in `src/`; secrets + prompts in `config/`; runtime state in `data/`;
logs in `logs/`; QA harness in `tests/`; superseded Outlook add-in in `legacy/`.
Every file path resolves via `src/paths.py` (cwd-independent). Entry point is the
root `run.py` (it puts `src/` on the path and calls `src/main.py:main()`).

## Running the app

```bash
pip install -r requirements.txt
python -m playwright install chromium   # only if LINKEDIN_ENABLED=true (Playwright)
cp .env.example config/.env             # then fill in real keys
# place the Google OAuth client JSON at  config/credentials.json
python run.py                            # THE live entry point (root launcher)
```

- First run prints a **Google OAuth URL** — sign in once; the token caches to `config/gmail_token_cache.json`.
- The dashboard auto-opens at `http://127.0.0.1:8787` (override with `APPROVAL_PORT`/`PORT` and `APPROVAL_HOST`).
- LinkedIn (disabled by default) needs a saved Playwright session: `python src/login.py` once → writes `data/linkedin_state.json` (expires ~every 30 days).

The repo has an **automated QA suite** in `tests/` — each `qa_*.py` prints `RESULT: N/N checks passed` (run with the project `.venv`). Selector-debug entry points still exist: `python src/linkedin_inbox.py`, `python src/send_dm.py`.

## Configuration (.env / App Settings)

All config flows through [config.py](config.py) + `os.getenv` calls scattered in [apollo_agent.py](apollo_agent.py), [approval_ui.py](approval_ui.py), [linkedin_inbox.py](linkedin_inbox.py). Key vars: `CLIENT_ID`, `TENANT_ID`, `OPENAI_API_KEY`, `APIFY_API_TOKEN` (the active lead source; `APOLLO_API_KEY` is legacy), `LINKEDIN_PROFILE_URL`, `POLL_INTERVAL`, `MARKETING_FOLDER_PATH`. Follow-up cadence: `FOLLOWUP_MIN_DAYS`/`FOLLOWUP_MAX_DAYS`/`FOLLOWUP_MAX_TOTAL`/`FOLLOWUP_TICK_SECONDS`. LinkedIn debug: `LINKEDIN_INBOX_HEADLESS=0`, `LINKEDIN_INBOX_DEBUG=1`.

## Deploy (Azure App Service, Linux)

> NOTE: the `package_for_azure.ps1`, `startup.sh`, and `AZURE_DEPLOY.md` files described below are **not currently in the repo** (removed/never committed). The deploy steps are documented for reference; recreate the scripts if/when deploying. The App Service startup command should `python -u main1.py` bound to `$PORT` (and background-install Chromium only if LinkedIn is enabled). Auth state now lives in `credentials.json` + `gmail_token_cache.json` (Gmail), not the old `outlook_token_cache.bin`; `linkedin_state.json` only matters when LinkedIn is enabled.

```powershell
# (script not present — illustrative)
az webapp deploy --resource-group $RG --name $APP --src-path deploy.zip --type zip
```

**State-file pairing (important):** `Email_contacts.json` (the CRM) and `hubspot_sync_state.json` (the HubSpot paging cursor) are coupled — the cursor only moves forward. If you ever reset/restore one, **reset both together**, otherwise the sync will park past contacts that the CRM no longer has and report "all caught up" while importing nobody. To re-import from the start, delete `hubspot_sync_state.json` (and clear `Email_contacts.json` if you want a clean slate); dedup makes a from-start re-walk safe.

## Architecture — the big picture

### One process, one polling loop
[main1.py](main1.py) `main()` is a single infinite loop (every `POLL_INTERVAL`s) that does five things per tick: (1) drain approved/cancelled items from both approval queues and actually send them; (2) scan the Outlook inbox; (3) process attachments; (4) poll OneDrive; (5) poll the LinkedIn inbox (throttled to ~10 min via `LINKEDIN_POLL_EVERY_SECONDS`). All web traffic is handled by a **separate daemon thread** started inside [approval_ui.py](approval_ui.py).

### The human-in-the-loop bridge (most important pattern)
[approval_ui.py](approval_ui.py) holds two in-memory dicts, `_ITEMS` (email) and `_LINKEDIN_ITEMS` (LinkedIn), each guarded by a lock. The flow is asynchronous and decoupled:
- The main loop calls `enqueue_approval()` / `enqueue_linkedin_approval()` to add a pending item.
- The browser polls `/api/items` + `/api/linkedin/items`, renders approval cards, and POSTs the human's decision (`/api/reply`, `/api/cancel`, `/api/linkedin/*`), which flips the item's `result.status`.
- The main loop calls `pop_completed_approvals()` / `pop_completed_linkedin_approvals()` next tick to send approved drafts (Graph `send_reply` for email, Playwright `send_dm` for LinkedIn) and remove the item.

There is a `get_approval()` (blocking) variant — that is **legacy**, used only by `main.py`. New code must use the enqueue/pop pair.

### The frontend lives inside approval_ui.py
The entire UI is one embedded `HTML_PAGE` string ([approval_ui.py](approval_ui.py) ~line 337), served by stdlib `http.server.ThreadingHTTPServer` — **not** a framework, and **not** from the `static/` folder. It is a single-page app with four tabs: **Email Pipeline**, **LinkedIn Pipeline**, **LinkedIn Agent** (`marketing-view` — generate+send DM campaigns) and **Email Agent** (`apollo-view` — the CRM). When editing the UI, edit this HTML string; CSS/JS are inline. There are ~25 JSON endpoints in `do_GET`/`do_POST`.

### JSON files ARE the database
There is no real DB. State persists in flat JSON files in the project root, mutated with a load → modify → save pattern (no locking across processes):
- `Email_contacts.json` — email CRM. Lifecycle `status`: `Lead Fetched → Draft Generated → Sent → Replied` (or `Discarded`), plus follow-up fields (`followup_count`, `next_followup_at`, `followup_history`).
- `marketing_contacts.json` — LinkedIn CRM, same lifecycle, keyed by LinkedIn URL.
- `marketing_campaigns.json` — Marketing-tab campaign job history (survives restarts).
- `processed_*_ids.json` / `processed_marketing_onedrive_files.json` — dedupe sets so the same email/DM/file isn't re-processed each poll.

### Campaign-scoping filter (why most mail is ignored)
The agent only drafts replies to people it has already campaigned. Email: `apollo_agent.get_sent_campaign_emails()` returns contacts with `status` in (`Sent`,`Replied`); inbound mail from anyone else is left untouched. LinkedIn: `match_marketing_contact()` matches incoming DMs against `marketing_contacts.json` by URL or by name (LinkedIn's messaging UI exposes URN-form URLs like `/in/ACoAA...` that don't string-match the stored vanity URLs, hence the name fallback in `_name_key()`).

### Follow-up scheduler
A daemon thread in [approval_ui.py](approval_ui.py) (`_followup_scheduler_loop`) ticks every `FOLLOWUP_TICK_SECONDS` (default 30 min) and calls `apollo_agent.process_due_followups()`, which sends the next email (up to `MAX_TOTAL_EMAILS`, 3–5 days apart, randomized) to any `Sent` contact who hasn't replied. It re-reads contacts before bookkeeping so a reply that arrives mid-send aborts the follow-up.

### Two AI surfaces
- [ai_agent.py](ai_agent.py) — reply drafting (email replies with fintech guardrails; LinkedIn DM replies). GPT-4o, plain chat completions.
- [apollo_agent.py](apollo_agent.py) + [marketing_campaign_agent.py](marketing_campaign_agent.py) — campaign/follow-up generation and document analysis. `marketing_campaign_agent` uses GPT-4o **structured output** (`openai.beta.chat.completions.parse` with a Pydantic `MarketingCampaignData`) to decide if a doc is a marketing product and emit a LinkedIn message.

System prompts are editable from the UI and persisted: `apollo_system_prompt.txt`, `marketing_campaign_system_prompt.json`. Anti-placeholder/anti-signature rules are appended in code so user-saved prompts can't reintroduce `[Your Name]`-style output.

### LinkedIn is screen-scraping, not API
LinkedIn has no API for reading/sending personal DMs, so [linkedin_inbox.py](linkedin_inbox.py) (read) and [send_dm.py](send_dm.py) (send) drive the real website with Playwright. Selectors are brittle and listed in preference order with fallbacks — expect breakage every few months; the fix is usually a one-line selector update. Both never raise on selector misses (return `[]`/`False`). Scraping from datacenter IPs (Azure) can trigger LinkedIn checkpoints.

## Legacy / inactive files — do NOT edit these expecting the live app to change

These are an older alternate architecture (an Outlook **Add-in**) and are excluded from the Azure deploy zip by [package_for_azure.ps1](package_for_azure.ps1):
- [main.py](main.py) — older blocking-approval polling loop, superseded by `main1.py`.
- [server.py](server.py) (FastAPI, port 8000) + [static/](static/) `index.html`/`app*.js` + [manifest.xml](manifest.xml) — the Outlook Add-in UI path. Not used.
- [login.py](login.py) is the exception: still the way to (re)generate `linkedin_state.json`.

Note: [README.md](README.md) is stale — it describes a "Tkinter GUI" and `python main.py`, neither of which matches the live app (web UI + `main1.py`).



Test:
After each implementation will be run smoke test and check everything will be run correctly.


Full test:
you will be test the full current flow and code like a expert QA Engineer and run all test usecases that perform a tester and return list any error and bugs get in code and flow.