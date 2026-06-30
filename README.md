# DriverBook AI Outreach Agent

An autonomous AI sales/outreach agent for **DriverBook** (AI fleet-management, DOT
compliance & driver-safety platform). It pulls leads from HubSpot, drafts emails
with GPT-4o, sends them via Gmail, and runs automated 3-day follow-ups — with a
**human-in-the-loop web dashboard** for approving every AI-drafted reply before it
sends.

## Quick start

```bash
pip install -r requirements.txt
python -m playwright install chromium      # only needed if LinkedIn is enabled

cp .env.example config/.env                # then fill in real keys
# place your Google OAuth client at        config/credentials.json

python run.py                              # starts the loop + dashboard
```

- First run prints a Google OAuth URL — sign in once; the token caches to
  `config/gmail_token_cache.json`.
- The dashboard opens at **http://127.0.0.1:8787** (override with `APPROVAL_PORT`).

## Project structure

```
.
├── run.py                # entry point  →  python run.py
├── requirements.txt
├── .env.example
├── src/                  # application code
│   ├── main.py           # the live polling loop
│   ├── paths.py          # central data/config/log path resolver
│   ├── config.py         # env/settings
│   ├── gmail.py          # Gmail API (read inbox / send)
│   ├── hubspot.py        # HubSpot lead fetch (list endpoint, token paging)
│   ├── apollo_agent.py   # email CRM, campaigns, follow-ups
│   ├── ai_agent.py       # reply drafting
│   ├── marketing_campaign_agent.py
│   ├── approval_ui.py    # embedded web dashboard (stdlib http.server)
│   └── linkedin_inbox.py / send_dm.py / login.py   # LinkedIn (disabled by default)
├── config/               # .env, credentials.json, token cache, prompts  (git-ignored secrets)
├── data/                 # runtime JSON state — the "database"           (git-ignored)
├── logs/                 # apollo_crm.log                                (git-ignored)
├── tests/                # QA harness (qa_*.py)
├── docs/                 # CLAUDE.md and other docs
└── legacy/               # superseded Outlook add-in code (not used)
```

Every file path resolves through [src/paths.py](src/paths.py), so the app runs
correctly regardless of the working directory it's launched from.

## Tests

```bash
python tests/qa_full_email.py        # one suite
# or run all qa_*.py — each prints "RESULT: N/N checks passed"
```

## Notes

- **`data/` and `config/hubspot_sync_state.json` are coupled** — if you reset the
  CRM (`data/Email_contacts.json`), also delete `data/hubspot_sync_state.json` so
  the HubSpot paging cursor restarts. See [docs/CLAUDE.md](docs/CLAUDE.md).
- LinkedIn and Apify are **disabled by default** (`LINKEDIN_ENABLED`,
  `APIFY_ENABLED`). HubSpot is the active lead source.
