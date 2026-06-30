"""
gmail.py
-----------------------------------------------------------------
Production Gmail API client. Drop-in replacement for the Outlook
`Graph` class in graph.py: it mirrors the same method names and
return shapes (sender as a bare email address, `conversation_id`,
`is_read`, `has_attachments`, etc.) so the rest of the app
(main1.py, apollo_agent.py, approval_ui.py) is unchanged.

Dependencies:
    pip install google-api-python-client google-auth-oauthlib google-auth-httplib2

Google Cloud Console setup:
    1. Create a project -> Enable "Gmail API"
    2. OAuth consent screen -> External (or Internal for Workspace)
    3. Credentials -> OAuth 2.0 Client ID -> Desktop App
    4. Download JSON -> save as  credentials.json  next to this file
    5. First run opens a browser for consent; token is cached afterwards.

Required OAuth scopes (set in SCOPES below):
    gmail.readonly   - read inbox / messages
    gmail.send       - send & reply
    gmail.modify     - mark as read, labels
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import threading
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from email.utils import parseaddr
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

import paths
CREDENTIALS_FILE = paths.config("credentials.json")        # downloaded from Google Cloud Console
TOKEN_CACHE_FILE = paths.config("gmail_token_cache.json")  # auto-created after first login

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
]


def _b64url_decode(data: str) -> bytes:
    """Decode Gmail's base64url payloads, tolerating missing padding.

    The Gmail API frequently returns message-body and attachment `data`
    without the trailing '=' padding. Python's base64.urlsafe_b64decode is
    strict and raises binascii.Error: Incorrect padding on those, which would
    otherwise crash the whole inbox-poll cycle. Re-adding the correct padding
    reconstructs the exact original bytes, so this is safe for padded input too
    (a correctly-padded string gets 0 extra '=').
    """
    if not data:
        return b""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _html_to_text(raw_html: str) -> str:
    """Best-effort HTML -> readable plain text using only the stdlib.

    Gmail has no equivalent of Outlook's `Prefer: outlook.body-content-type=
    "text"` header, so HTML-only emails arrive as markup. We convert them here
    so the AI prompt and the approval card get readable text instead of tags.
    Drops <script>/<style> blocks, turns block tags into line breaks, strips
    the remaining tags, unescapes entities, and tidies whitespace.
    """
    if not raw_html:
        return ""
    text = raw_html
    # Remove script/style blocks entirely (their contents are not body text).
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    # Turn line/block breaks into newlines so paragraphs survive.
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table|thead|tbody|ul|ol)\s*>", "\n", text)
    # Strip all remaining tags.
    text = re.sub(r"(?s)<[^>]+>", "", text)
    # Decode HTML entities (&amp; &nbsp; &#39; ...).
    text = html.unescape(text).replace("\xa0", " ")
    # Normalise whitespace: collapse spaces per line, trim, squeeze blank runs.
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return text.strip()


# ---------------------------------------------------------------------------
# Gmail Client
# ---------------------------------------------------------------------------

class Gmail:
    """
    Production Gmail API client.

    Usage:
        gmail = Gmail()
        profile = gmail.get_me()
        emails  = gmail.fetch_unread_emails()
        gmail.send_new_email("someone@example.com", "Subject", "Body text")
    """

    def __init__(
        self,
        credentials_file: str = CREDENTIALS_FILE,
        token_cache_file: str = TOKEN_CACHE_FILE,
        scopes: list[str] = SCOPES,
    ):
        self.credentials_file = credentials_file
        self.token_cache_file = token_cache_file
        self.scopes = scopes
        self._service = None  # lazy-initialised

    # -----------------------------------------------------------------
    # Auth & service
    # -----------------------------------------------------------------

    def _get_service(self):
        """Return (and cache) an authorised Gmail API service object."""
        if self._service:
            return self._service

        creds = self._load_or_refresh_credentials()
        self._service = build("gmail", "v1", credentials=creds)
        return self._service

    def _get_access_token(self) -> str:
        """Compatibility shim for the old Graph API surface. Callers
        (main1.py, apollo_agent.py) invoke this to force an auth check at
        startup. Triggers the OAuth flow if needed and returns the bearer
        token string (truthy on success)."""
        creds = self._load_or_refresh_credentials()
        # Make sure the service is built too, so a bad credentials.json fails
        # here at startup rather than on the first email fetch.
        self._get_service()
        return creds.token

    def _interactive_auth_allowed(self) -> bool:
        """Whether we may open a browser for the OAuth consent flow.

        The browser flow can only be completed by a human at an interactive
        local process. We refuse it (and fail fast instead of hanging) when:
          - GMAIL_NONINTERACTIVE is set (explicit server/CI override), or
          - APPROVAL_HOST=0.0.0.0 (how startup.sh marks the headless Azure run), or
          - we're not on the main thread (e.g. the follow-up scheduler or an
            HTTP request handler — these must never block on a browser).
        """
        if os.environ.get("GMAIL_NONINTERACTIVE", "").strip().lower() in ("1", "true", "yes"):
            return False
        if os.environ.get("APPROVAL_HOST", "") == "0.0.0.0":
            return False
        if threading.current_thread() is not threading.main_thread():
            return False
        return True

    def _load_or_refresh_credentials(self) -> Credentials:
        """
        Load credentials from the token cache.
        Refresh silently if expired.
        Run browser-based OAuth flow if no token exists.
        """
        creds: Credentials | None = None

        # 1 - Try cache first (equivalent to MSAL's acquire_token_silent)
        if os.path.exists(self.token_cache_file):
            creds = Credentials.from_authorized_user_file(self.token_cache_file, self.scopes)
            if creds and creds.valid:
                print("Using cached Gmail credentials.")
                return creds
            # 2 - Refresh expired token (silent, no user interaction)
            if creds and creds.expired and creds.refresh_token:
                print("Refreshing expired Gmail token...")
                creds.refresh(Request())
                self._save_token(creds)
                return creds

        # 3 - No usable cached token. A full OAuth consent needs an interactive
        #     browser. On a headless server (Azure) or a background thread that
        #     would block forever, so fail loudly with guidance instead.
        if not self._interactive_auth_allowed():
            raise RuntimeError(
                "Gmail token is missing or expired and cannot be refreshed, and "
                "interactive browser login is not available here (headless server "
                "or background thread). Run `python main1.py` on a machine with a "
                "browser once to complete Google sign-in, then deploy the generated "
                f"'{self.token_cache_file}'."
            )

        # Full OAuth consent flow (opens browser - first run only, interactive).
        print("\nStarting Gmail OAuth login flow (browser will open)...\n")
        if not os.path.exists(self.credentials_file):
            raise FileNotFoundError(
                f"'{self.credentials_file}' not found. "
                "Download it from Google Cloud Console -> Credentials (OAuth Desktop App)."
            )

        flow = InstalledAppFlow.from_client_secrets_file(self.credentials_file, self.scopes)
        creds = flow.run_local_server(port=0)
        self._save_token(creds)
        print("Gmail login successful! Token cached.\n")
        return creds

    def _save_token(self, creds: Credentials) -> None:
        with open(self.token_cache_file, "w") as f:
            f.write(creds.to_json())

    # -----------------------------------------------------------------
    # Profile
    # -----------------------------------------------------------------

    def get_me(self) -> dict | None:
        """Return the signed-in user's Gmail profile. Includes Graph-style
        aliases (mail / displayName / userPrincipalName) so callers written
        against the old Outlook client still print something sensible."""
        try:
            service = self._get_service()
            profile = service.users().getProfile(userId="me").execute()
            address = profile.get("emailAddress")
            return {
                "emailAddress": address,
                "messagesTotal": profile.get("messagesTotal"),
                "threadsTotal": profile.get("threadsTotal"),
                # Graph-compat aliases
                "mail": address,
                "displayName": address,
                "userPrincipalName": address,
            }
        except Exception as e:
            print(f"Error fetching Gmail profile: {e}")
            return None

    # -----------------------------------------------------------------
    # Read helpers
    # -----------------------------------------------------------------

    def fetch_unread_emails(self, max_results: int = 10) -> list[dict]:
        """
        Fetch unread emails from the inbox.
        Return shape mirrors the Outlook implementation.
        """
        try:
            service = self._get_service()
            response = (
                service.users()
                .messages()
                .list(
                    userId="me",
                    labelIds=["INBOX", "UNREAD"],
                    maxResults=max_results,
                )
                .execute()
            )
            messages = response.get("messages", [])
            return self._hydrate_all(service, messages, "fetch_unread_emails")
        except Exception as e:
            print(f"Error fetching unread emails: {e}")
            return []

    def count_unread(self) -> int:
        """Total unread-inbox count for the dashboard stat — cheap (no message
        bodies are fetched) and NOT capped at 10 like fetch_unread_emails().
        Uses Gmail's resultSizeEstimate. Returns 0 on any error."""
        try:
            service = self._get_service()
            response = (
                service.users()
                .messages()
                .list(userId="me", labelIds=["INBOX", "UNREAD"], maxResults=1)
                .execute()
            )
            return int(response.get("resultSizeEstimate", 0) or 0)
        except Exception as e:
            print(f"Error counting unread emails: {e}")
            return 0

    def fetch_recent_emails(self, top: int = 10) -> list[dict]:
        """
        Fetch most-recent inbox emails (any read state).
        Mirrors Graph API's fetch_recent_emails.
        """
        try:
            service = self._get_service()
            response = (
                service.users()
                .messages()
                .list(userId="me", labelIds=["INBOX"], maxResults=top)
                .execute()
            )
            messages = response.get("messages", [])
            return self._hydrate_all(service, messages, "fetch_recent_emails")
        except Exception as e:
            print(f"Error fetching recent emails: {e}")
            return []

    def fetch_conversation_history(self, thread_id: str) -> list[dict]:
        """
        Fetch all messages in a Gmail thread (conversation), oldest-first.
        Mirrors Graph API's fetch_conversation_history (which received a
        conversationId; here that value is the Gmail threadId, carried on
        each parsed message as both `thread_id` and `conversation_id`).
        """
        if not thread_id:
            return []
        try:
            service = self._get_service()
            thread = service.users().threads().get(userId="me", id=thread_id, format="full").execute()
            history = []
            for msg in thread.get("messages", []):
                history.append(self._parse_message(msg))
            # Already in chronological order from Gmail API
            return history
        except Exception as e:
            print(f"Error fetching thread: {e}")
            return []

    # -----------------------------------------------------------------
    # Attachment helpers
    # -----------------------------------------------------------------

    def fetch_email_attachments(self, message_id: str) -> list[dict]:
        """Return list of attachment metadata dicts for a given message."""
        try:
            service = self._get_service()
            msg = service.users().messages().get(userId="me", id=message_id, format="full").execute()
            attachments = []
            for part in self._collect_attachment_parts(msg.get("payload", {})):
                attachments.append({
                    "id": part["body"]["attachmentId"],
                    "name": part["filename"],
                    "contentType": part.get("mimeType", ""),
                    "size": part["body"].get("size", 0),
                })
            return attachments
        except Exception as e:
            print(f"Error fetching attachments: {e}")
            return []

    def download_attachment_bytes(self, message_id: str, attachment_id: str) -> bytes | None:
        """Download and return raw bytes of a specific attachment."""
        try:
            service = self._get_service()
            result = (
                service.users()
                .messages()
                .attachments()
                .get(userId="me", messageId=message_id, id=attachment_id)
                .execute()
            )
            data = result.get("data", "")
            return _b64url_decode(data) if data else None
        except Exception as e:
            print(f"Error downloading attachment: {e}")
            return None

    # -----------------------------------------------------------------
    # State mutations
    # -----------------------------------------------------------------

    def mark_as_read(self, message_id: str) -> bool:
        """Remove the UNREAD label from a message."""
        try:
            service = self._get_service()
            service.users().messages().modify(
                userId="me",
                id=message_id,
                body={"removeLabelIds": ["UNREAD"]},
            ).execute()
            return True
        except Exception as e:
            print(f"Failed to mark as read: {e}")
            return False

    # -----------------------------------------------------------------
    # Send / reply
    # -----------------------------------------------------------------

    def send_reply(self, message_id: str, body_text: str) -> bool:
        """
        Reply to an existing email (preserves thread).
        Mirrors Graph API's send_reply(email_id, body_text).
        """
        try:
            service = self._get_service()

            # Fetch original to get thread_id and headers
            original = service.users().messages().get(
                userId="me", id=message_id, format="metadata",
                metadataHeaders=["Subject", "From", "Message-ID", "References", "In-Reply-To"],
            ).execute()

            thread_id = original.get("threadId")
            headers = {h["name"]: h["value"] for h in original.get("payload", {}).get("headers", [])}

            reply_to = headers.get("From", "")
            subject = headers.get("Subject", "")
            if not subject.lower().startswith("re:"):
                subject = f"Re: {subject}"

            msg = MIMEMultipart()
            msg["To"] = reply_to
            msg["Subject"] = subject
            # Threading headers - critical for Gmail to keep it in the thread
            msg["In-Reply-To"] = headers.get("Message-ID", "")
            msg["References"] = " ".join(
                filter(None, [headers.get("References", ""), headers.get("Message-ID", "")])
            )
            msg.attach(MIMEText(body_text, "plain"))

            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            result = service.users().messages().send(
                userId="me",
                body={"raw": raw, "threadId": thread_id},
            ).execute()
            # Confirm Gmail accepted the reply (returns the new message's id).
            if not (result and result.get("id")):
                print(f"Reply to {message_id} returned no message id — treating as failure.")
                return False
            return True

        except Exception as e:
            print(f"Failed to send reply: {e}")
            return False

    def send_new_email(
        self,
        to_email: str,
        subject: str,
        body_text: str,
        html_body: str | None = None,
        attachments: list[tuple[str, bytes, str]] | None = None,
    ) -> bool:
        """
        Send a fresh outbound email.
        Mirrors Graph API's send_new_email(to_email, subject, body_text).

        Optional:
            html_body    - if provided, sends a multipart/alternative message
            attachments  - list of (filename, bytes, mime_type) tuples
        """
        try:
            service = self._get_service()

            if html_body:
                msg = MIMEMultipart("mixed")
                alt = MIMEMultipart("alternative")
                alt.attach(MIMEText(body_text, "plain"))
                alt.attach(MIMEText(html_body, "html"))
                msg.attach(alt)
            else:
                msg = MIMEMultipart()
                msg.attach(MIMEText(body_text, "plain"))

            msg["To"] = to_email
            msg["Subject"] = subject
            msg["From"] = "me"

            # Attach files if provided
            for filename, file_bytes, mime_type in (attachments or []):
                main_type, sub_type = mime_type.split("/", 1)
                part = MIMEBase(main_type, sub_type)
                part.set_payload(file_bytes)
                encoders.encode_base64(part)
                part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
                msg.attach(part)

            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            result = service.users().messages().send(
                userId="me",
                body={"raw": raw},
            ).execute()
            # Confirm Gmail actually accepted the message (a real send returns the
            # created message's id). Don't blindly trust a non-exception response.
            if not (result and result.get("id")):
                print(f"Send to {to_email} returned no message id — treating as failure.")
                return False
            return True

        except Exception as e:
            print(f"Failed to send email to {to_email}: {e}")
            return False

    def send_new_email_to_multiple(
        self,
        to_emails: list[str],
        subject: str,
        body_text: str,
        cc_emails: list[str] | None = None,
        bcc_emails: list[str] | None = None,
    ) -> bool:
        """Send to multiple recipients with optional CC / BCC."""
        try:
            service = self._get_service()
            msg = MIMEMultipart()
            msg["To"] = ", ".join(to_emails)
            msg["Subject"] = subject
            if cc_emails:
                msg["Cc"] = ", ".join(cc_emails)
            if bcc_emails:
                msg["Bcc"] = ", ".join(bcc_emails)
            msg.attach(MIMEText(body_text, "plain"))

            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
            if not (result and result.get("id")):
                print("Gmail multi-send returned no message id — treating as failure.")
                return False
            return True

        except Exception as e:
            print(f"Failed to send email: {e}")
            return False

    # -----------------------------------------------------------------
    # Internal message parsing
    # -----------------------------------------------------------------

    def _hydrate_all(self, service: Any, messages: list, context: str) -> list[dict]:
        """Hydrate a list of message stubs, isolating per-message failures so a
        single bad message can't drop the whole batch (it would otherwise abort
        the comprehension and lose every email in this poll). Skipped messages
        are logged and simply retried on the next poll."""
        out = []
        for m in messages:
            try:
                out.append(self._hydrate_message(service, m["id"]))
            except Exception as e:
                print(f"   Skipping one message in {context} (id={m.get('id')!r}): {e}")
        return out

    def _hydrate_message(self, service: Any, message_id: str) -> dict:
        """Fetch and parse a full message by ID."""
        msg = service.users().messages().get(
            userId="me", id=message_id, format="full"
        ).execute()
        return self._parse_message(msg)

    def _parse_message(self, msg: dict) -> dict:
        """
        Normalise a Gmail API message object into the same flat dict shape
        used by the Outlook implementation. `sender` is the bare email
        address (not "Name <addr>") to match Graph, because main1.py uses it
        as a lowercase key against the campaign-recipient set.
        """
        headers = {
            h["name"]: h["value"]
            for h in msg.get("payload", {}).get("headers", [])
        }

        body = self._extract_body(msg.get("payload", {}))
        labels = msg.get("labelIds", [])
        thread_id = msg.get("threadId")

        # "Jane Doe <jane@x.com>" -> "jane@x.com" (Graph returned the bare address)
        from_raw = headers.get("From", "Unknown")
        sender = parseaddr(from_raw)[1] or from_raw

        return {
            "id": msg.get("id"),
            "thread_id": thread_id,
            "conversation_id": thread_id,                # Graph-compat alias
            "has_attachments": self._has_attachments(msg.get("payload", {})),
            "sender": sender,
            "sender_name": parseaddr(from_raw)[0] or "",
            "subject": headers.get("Subject", "No Subject"),
            "body": body,
            "is_read": "UNREAD" not in labels,
            "receivedDateTime": headers.get("Date", ""),
            "snippet": msg.get("snippet", ""),
        }

    @staticmethod
    def _extract_body(payload: dict) -> str:
        """
        Walk the MIME tree and return the best plain-text body we can find.
        Falls back to HTML if no plain text is available.
        """
        if not payload:
            return ""

        mime = payload.get("mimeType", "")

        # Simple (non-multipart) message
        if mime == "text/plain":
            data = payload.get("body", {}).get("data", "")
            return _b64url_decode(data).decode("utf-8", errors="replace") if data else ""
        if mime == "text/html":
            data = payload.get("body", {}).get("data", "")
            raw = _b64url_decode(data).decode("utf-8", errors="replace") if data else ""
            return _html_to_text(raw)

        # Prefer text/plain inside multipart
        parts = payload.get("parts", [])
        for part in parts:
            if part.get("mimeType") == "text/plain":
                data = part.get("body", {}).get("data", "")
                if data:  # don't let an empty plain part hide a populated HTML one
                    return _b64url_decode(data).decode("utf-8", errors="replace")

        # Recurse into nested multipart (e.g. multipart/mixed -> multipart/alternative)
        for part in parts:
            if "multipart" in part.get("mimeType", ""):
                result = Gmail._extract_body(part)
                if result:
                    return result

        # Fallback: any HTML part -> convert markup to readable text
        for part in parts:
            if part.get("mimeType") == "text/html":
                data = part.get("body", {}).get("data", "")
                raw = _b64url_decode(data).decode("utf-8", errors="replace") if data else ""
                if raw:
                    return _html_to_text(raw)

        return ""

    @staticmethod
    def _collect_attachment_parts(payload: dict) -> list[dict]:
        """Recursively gather every MIME part that is a real attachment
        (has a filename AND a body.attachmentId), at any nesting depth.
        Gmail nests attachments below multipart/mixed -> multipart/alternative,
        so a one-level scan misses them."""
        found: list[dict] = []

        def walk(node: dict) -> None:
            if not isinstance(node, dict):
                return
            if node.get("filename") and node.get("body", {}).get("attachmentId"):
                found.append(node)
            for child in node.get("parts", []) or []:
                walk(child)

        walk(payload or {})
        return found

    @staticmethod
    def _has_attachments(payload: dict) -> bool:
        return bool(Gmail._collect_attachment_parts(payload))
