import os
import sys
import time

# Make all console/log output UTF-8 safe so emoji/arrows in print() and the
# logging handlers can't raise UnicodeEncodeError on a non-UTF-8 stdout (e.g. a
# Windows cp1252 console or redirected logs). Mutates the existing streams in
# place before the other modules are imported, so their prints are covered too.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import ai_agent
import apollo_agent
import linkedin_inbox
import marketing_campaign_agent
import send_dm
from approval_ui import (
    enqueue_approval,
    enqueue_linkedin_approval,
    ensure_approval_server,
    linkedin_queue_has_message_id,
    pop_completed_approvals,
    pop_completed_linkedin_approvals,
    record_reply_sent,
    update_inbox_stats,
)
from config import POLL_INTERVAL, LINKEDIN_ENABLED
from gmail import Gmail

# State files live under data/ (cwd-independent via paths.py).
import paths
PROCESSED_EMAILS_JSON           = paths.data("processed_email_ids.json")
PROCESSED_LINKEDIN_IDS_JSON     = paths.data("processed_linkedin_message_ids.json")
# Inbound emails we've already successfully replied to. Idempotency guard so a
# retry / re-queue / restart can never send a second reply to the same message.
REPLIED_EMAILS_JSON             = paths.data("replied_email_ids.json")
# Approved replies whose send failed transiently and are awaiting a retry.
# Persisted so a restart mid-retry doesn't silently lose a human-approved reply.
SEND_RETRIES_JSON               = paths.data("send_retries.json")

# LinkedIn polling is much heavier than Outlook (launches headless Chromium,
# navigates LinkedIn's web UI, scrapes the DOM). We can't poll every 30 sec
# like email. This counter throttles it to roughly every 10 minutes regardless
# of POLL_INTERVAL.
LINKEDIN_POLL_EVERY_SECONDS = 600  # 10 minutes

# Cap the dedupe-id files so they don't grow unbounded over a long-running deploy
# (each save rewrites the whole file). Gmail message ids are fixed-length and
# increase over time, so sorted()[-N:] keeps the NEWEST ids — far more than the
# recent-scan window, so an email we could re-encounter is always still covered.
MAX_PERSISTED_IDS = 10000


def _load_processed_email_ids():
    try:
        import json
        import os

        if os.path.exists(PROCESSED_EMAILS_JSON):
            with open(PROCESSED_EMAILS_JSON, "r", encoding="utf-8") as f:
                return set(json.load(f) or [])
    except Exception as e:
        print(f"Could not load processed email IDs: {e}")
    return set()


def _save_processed_email_ids(processed_ids):
    try:
        import json

        with open(PROCESSED_EMAILS_JSON, "w", encoding="utf-8") as f:
            json.dump(sorted(processed_ids)[-MAX_PERSISTED_IDS:], f)
    except Exception as e:
        print(f"Could not save processed email IDs: {e}")


def _load_replied_email_ids():
    try:
        import json
        import os

        if os.path.exists(REPLIED_EMAILS_JSON):
            with open(REPLIED_EMAILS_JSON, "r", encoding="utf-8") as f:
                return set(json.load(f) or [])
    except Exception as e:
        print(f"Could not load replied email IDs: {e}")
    return set()


def _save_replied_email_ids(replied_ids):
    try:
        import json

        with open(REPLIED_EMAILS_JSON, "w", encoding="utf-8") as f:
            json.dump(sorted(replied_ids)[-MAX_PERSISTED_IDS:], f)
    except Exception as e:
        print(f"Could not save replied email IDs: {e}")


def _load_send_retries():
    """Approved-but-unsent replies awaiting a retry. Restored on startup so a
    restart mid-retry doesn't drop a human-approved reply."""
    try:
        import json
        import os

        if os.path.exists(SEND_RETRIES_JSON):
            with open(SEND_RETRIES_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
    except Exception as e:
        print(f"Could not load send retries: {e}")
    return []


def _save_send_retries(retries):
    try:
        import json

        with open(SEND_RETRIES_JSON, "w", encoding="utf-8") as f:
            json.dump(retries, f)
    except Exception as e:
        print(f"Could not save send retries: {e}")


def _load_processed_linkedin_ids():
    try:
        import json
        import os
        if os.path.exists(PROCESSED_LINKEDIN_IDS_JSON):
            with open(PROCESSED_LINKEDIN_IDS_JSON, "r", encoding="utf-8") as f:
                return set(json.load(f) or [])
    except Exception as e:
        print(f"Could not load processed LinkedIn IDs: {e}")
    return set()


def _save_processed_linkedin_ids(processed_ids):
    try:
        import json
        with open(PROCESSED_LINKEDIN_IDS_JSON, "w", encoding="utf-8") as f:
            json.dump(sorted(processed_ids), f)
    except Exception as e:
        print(f"Could not save processed LinkedIn IDs: {e}")


def poll_linkedin_inbox(processed_li_ids):
    """One scrape-and-queue pass for incoming LinkedIn DMs. Only DMs from
    people in marketing_contacts.json with status in ('Sent', 'Replied')
    end up in the approval queue."""
    print("\n📩 Polling LinkedIn inbox (this may take 15–60 sec)…")

    recipients = apollo_agent.get_sent_dm_recipients()
    if not recipients:
        print("   No DM recipients tracked (marketing_contacts.json has no 'Sent' status). Skipping scrape.")
        return processed_li_ids

    try:
        conversations = linkedin_inbox.fetch_recent_conversations(max_conversations=10)
    except Exception as e:
        print(f"   LinkedIn scrape failed: {e}")
        return processed_li_ids

    if not conversations:
        print("   LinkedIn scrape returned no conversations.")
        return processed_li_ids

    new_queued = 0
    ignored = 0

    for convo in conversations:
        other_url    = convo.get("other_profile_url") or ""
        other_name   = convo.get("other_name") or ""
        latest_id    = convo.get("latest_id") or ""
        latest_text  = (convo.get("latest_text") or "").strip()
        latest_sender = convo.get("latest_sender") or other_name

        if not latest_id or not latest_text:
            continue

        # Filter 1: must be a known recipient — match by URL or by name.
        # LinkedIn's messaging UI gives us URN-form URLs (/in/ACoAA...) while
        # our marketing_contacts.json stores vanity URLs (/in/muhammad-haris-...).
        # The name fallback bridges the gap.
        contact = apollo_agent.match_marketing_contact(profile_url=other_url, name=other_name)
        if not contact:
            ignored += 1
            continue

        # Filter 2: dedupe — already queued or already processed
        if latest_id in processed_li_ids or linkedin_queue_has_message_id(latest_id):
            continue

        # Filter 3 (heuristic): skip if the latest message came from US.
        # LinkedIn shows "You" as the sender label on outgoing messages.
        # No point drafting a reply when we're the one who spoke last.
        if latest_sender and latest_sender.lower().startswith("you"):
            print(f"   Skipping {other_name!r}: latest message was from us.")
            continue

        contact_url = contact.get("linkedin") or other_url
        print(f"   New DM from {contact.get('name')!r} ({contact_url})")
        print(f"      Latest: {latest_text[:120]!r}")

        # Mark contact as Replied (idempotent) — use the contact's stored URL
        # so the status flip lands on the right row.
        apollo_agent.mark_marketing_contact_replied(contact_url)

        # Generate AI reply with full thread context
        print("   Generating AI reply with full thread context…")
        draft = ai_agent.generate_linkedin_reply(
            incoming_message=latest_text,
            conversation_history=convo.get("messages") or [],
            contact_metadata=contact,
            original_campaign=contact.get("draft"),  # the DM we originally sent
        )
        print(f"   AI draft: {draft[:140]!r}")

        original_campaign = {
            "body":    contact.get("draft") or "",
            "name":    contact.get("name") or "",
            "company": contact.get("company") or "",
        }

        enqueue_linkedin_approval(convo, draft, original_campaign=original_campaign)
        processed_li_ids.add(latest_id)
        new_queued += 1

    if new_queued:
        _save_processed_linkedin_ids(processed_li_ids)
    print(f"   LinkedIn poll done: {new_queued} new DM(s) queued, {ignored} ignored (not in recipients).")
    return processed_li_ids


def handle_attachments(graph_client, email_data):
    """
    Checks email attachments for marketing product documents.
    Returns attachment text for normal drafting plus LinkedIn campaign messages.
    """
    attachments = graph_client.fetch_email_attachments(email_data["id"])
    if not attachments:
        return "", []

    print(
        f"   Found {len(attachments)} attachment(s). "
        "Scanning for marketing product documents..."
    )
    all_attachment_texts = []
    marketing_messages = []

    for attachment in attachments:
        attachment_id = attachment.get("id")
        attachment_name = attachment.get("name", "unknown")
        content_type = attachment.get("contentType", "")

        print(f"   Analyzing: {attachment_name}")
        file_bytes = graph_client.download_attachment_bytes(
            email_data["id"], attachment_id
        )
        if not file_bytes:
            continue

        attachment_text = marketing_campaign_agent.extract_text(
            file_bytes, attachment_name, content_type
        )
        if attachment_text.strip():
            all_attachment_texts.append(
                f"[Attachment: {attachment_name}]\n{attachment_text.strip()}"
            )

        result = marketing_campaign_agent.analyze_attachment(
            file_bytes, attachment_name, content_type
        )
        if result is None:
            continue

        if result.is_marketing_product_document:
            print(f"   Marketing product document detected in '{attachment_name}'.")
            linkedin_message = result.linkedin_message or ""
            if linkedin_message and LINKEDIN_ENABLED:
                send_dm.send_dm(linkedin_message)
            elif linkedin_message:
                print("   LinkedIn disabled — skipping DM send (message kept for the email draft).")
            marketing_messages.append(linkedin_message)
        else:
            print(f"   '{attachment_name}' is not a marketing product document.")

    return "\n\n".join(all_attachment_texts), marketing_messages


def _process_campaign_email(graph, email_data, processed_ids, draft_attempts, max_attempts):
    """Draft a reply for one inbound campaign email and queue it for approval.

    Per-email isolation (Bug #5 fix): the email is marked processed ONLY after
    it is safely queued for approval, so a mid-processing error leaves it for a
    later poll to retry rather than silently dropping it. After `max_attempts`
    failures it is marked processed anyway so a permanently-broken email can't
    retry forever. Mutates `processed_ids` and `draft_attempts` in place.
    """
    email_id = email_data["id"]
    try:
        sender_email = (email_data.get("sender") or "").lower()
        campaign_contact = apollo_agent.mark_contact_replied(sender_email)

        print(
            "\n📨 Campaign reply from "
            f"{email_data.get('sender')} - Subject: {email_data.get('subject')}"
            f" (is_read={email_data.get('is_read')})"
        )
        print("\n--- Incoming email body ---")
        print(email_data.get("body", "") or "")
        print("--- End incoming email body ---\n")

        attachment_context = ""
        marketing_messages = []
        if email_data.get("has_attachments"):
            attachment_context, marketing_messages = handle_attachments(graph, email_data)
        else:
            print("   No attachments.")

        if marketing_messages:
            draft = "\n\n".join(message for message in marketing_messages if message)
        else:
            print("Fetching full conversation history (no cap)...")
            history = graph.fetch_conversation_history(email_data.get("conversation_id"))
            print(f"   Got {len(history)} message(s) in thread.")

            print("Generating AI draft with full thread context...")
            draft = ai_agent.generate_draft(
                email_data,
                history=history,
                attachment_context=attachment_context,
            )

        print("\n=== AI Generated Draft (full) ===")
        print(draft or "")
        print("=== End Draft ===\n")

        # Build the "original campaign" panel data for the approval card.
        original_campaign = None
        if campaign_contact:
            original_campaign = {
                "subject": campaign_contact.get("subject") or "",
                "body":    campaign_contact.get("draft") or "",
                "name":    campaign_contact.get("name") or "",
                "company": campaign_contact.get("company") or "",
            }

        enqueue_approval(email_data, draft, original_campaign=original_campaign)

        # Success — mark processed now that it's safely in the queue.
        processed_ids.add(email_id)
        _save_processed_email_ids(processed_ids)
        draft_attempts.pop(email_id, None)
    except Exception as e:
        attempts = draft_attempts.get(email_id, 0) + 1
        draft_attempts[email_id] = attempts
        print(
            f"   Error processing email {email_id} "
            f"(attempt {attempts}/{max_attempts}): {e}"
        )
        if attempts >= max_attempts:
            print(
                f"   Giving up on {email_id} after {attempts} attempts; "
                "marking processed so it won't retry forever."
            )
            processed_ids.add(email_id)
            _save_processed_email_ids(processed_ids)
            draft_attempts.pop(email_id, None)
        # else: leave unprocessed → a later poll cycle retries it.


def _try_send_reply(graph, email_data, final_draft, replied_ids=None):
    """Send one approved reply via Gmail. Returns True on success (and marks the
    inbound read). Never raises — a transport error returns False so the caller
    can retry instead of losing the human-approved reply.

    `replied_ids` is a persisted idempotency set: if this inbound email was
    already replied to (retry / re-queue / restart), we skip the send so the
    prospect can never receive the same reply twice."""
    eid = email_data.get("id")
    if replied_ids is not None and eid and eid in replied_ids:
        print("  Reply already sent for this email — skipping (idempotency guard).")
        try:
            graph.mark_as_read(eid)
        except Exception:
            pass
        return True
    try:
        ok = graph.send_reply(eid, final_draft)
    except Exception as e:
        print(f"  send_reply raised: {e}")
        ok = False
    if ok:
        if replied_ids is not None and eid:
            replied_ids.add(eid)
            _save_replied_email_ids(replied_ids)
        record_reply_sent()   # count the KPI only on a CONFIRMED send (Risk 10)
        print("Reply sent successfully!")
        graph.mark_as_read(eid)
    return ok


def main():
    print("Starting AI Email Agent (Gmail API)...")

    # `graph` is now a Gmail client (kept the variable name so the rest of the
    # loop is unchanged — every graph.fetch_*/send_*/mark_as_read call below
    # has an identical signature on the Gmail class).
    graph = Gmail()

    try:
        graph._get_access_token()
        print("Authenticated successfully.")
    except Exception as e:
        print(f"Failed to authenticate: {e}")
        return

    me = graph.get_me()
    if me:
        print(f"✅ Gmail mailbox identity: {me.get('emailAddress')}")

    print(f"Polling INBOX every {POLL_INTERVAL} seconds...")

    processed_ids    = _load_processed_email_ids()
    processed_li_ids = _load_processed_linkedin_ids()
    replied_ids      = _load_replied_email_ids()   # idempotency guard for sent replies
    last_linkedin_poll = 0.0

    # Per-email draft retry budget (in-memory, this run). An email that errors
    # mid-processing is left unprocessed so a later poll retries it instead of
    # silently dropping it; after MAX_DRAFT_ATTEMPTS failures we mark it
    # processed anyway so a permanently-broken email can't loop forever.
    draft_attempts = {}
    MAX_DRAFT_ATTEMPTS = 3

    # Approved replies whose send failed (transient Gmail error). Held here and
    # retried on later cycles instead of being silently lost; given up (with a
    # loud log) after MAX_SEND_ATTEMPTS so a permanently-failing send can't loop.
    send_retries = _load_send_retries()   # restore approved replies awaiting retry across restarts
    MAX_SEND_ATTEMPTS = 3

    try:
        ensure_approval_server()
    except Exception as e:
        print(f"Failed to start the approval web UI: {e}")
        return

    while True:
        try:
            # Retry approved replies whose send failed on an earlier cycle
            # (transient errors) before handling fresh approvals.
            if send_retries:
                still_pending = []
                for r in send_retries:
                    if _try_send_reply(graph, r["email_data"], r["final_draft"], replied_ids):
                        continue
                    r["attempts"] += 1
                    if r["attempts"] >= MAX_SEND_ATTEMPTS:
                        print(
                            f"Giving up on reply to {r['email_data'].get('sender')} "
                            f"after {r['attempts']} failed send attempts."
                        )
                    else:
                        still_pending.append(r)
                send_retries = still_pending
                _save_send_retries(send_retries)

            for action in pop_completed_approvals():
                email_data = action["email_data"]
                if action["approved"] and action.get("final_draft"):
                    print(
                        f"Sending approved reply to {email_data.get('sender')} "
                        f"(subject: {email_data.get('subject')})..."
                    )
                    if not _try_send_reply(graph, email_data, action["final_draft"], replied_ids):
                        print("Failed to send reply — will retry next cycle.")
                        send_retries.append({
                            "email_data": email_data,
                            "final_draft": action["final_draft"],
                            "attempts": 1,
                        })
                        _save_send_retries(send_retries)
                else:
                    print(
                        f"Approval cancelled for {email_data.get('sender')} — "
                        f"{email_data.get('subject')}"
                    )
                    graph.mark_as_read(email_data["id"])

            # ── Approved LinkedIn replies → send via Playwright (send_dm) ──
            # Gated by LINKEDIN_ENABLED (disabled by default). When off, the
            # queue isn't even drained (nothing enqueues LinkedIn items anyway).
            for action in (pop_completed_linkedin_approvals() if LINKEDIN_ENABLED else []):
                li_data = action["linkedin_data"] or {}
                profile_url = li_data.get("other_profile_url")
                other_name  = li_data.get("other_name") or "Unknown"
                if action["approved"] and action.get("final_draft") and profile_url:
                    print(f"Sending approved LinkedIn DM to {other_name} ({profile_url})…")
                    try:
                        ok = send_dm.send_dm(action["final_draft"], profile_url=profile_url)
                    except Exception as e:
                        print(f"  LinkedIn DM send raised: {e}")
                        ok = False
                    if ok:
                        print("  LinkedIn DM sent.")
                    else:
                        print("  LinkedIn DM send returned failure.")
                else:
                    print(f"LinkedIn approval cancelled for {other_name}.")

            print("\nChecking Inbox for recent emails...")
            recent_emails = graph.fetch_recent_emails(top=20)
            print(f"Fetched {len(recent_emails)} recent message(s).")
            unread_count = graph.count_unread()   # accurate (not capped at 10), cheap
            update_inbox_stats(unread_count, len(recent_emails))

            # Pipeline scope: only emails from people we've sent an Apollo CRM
            # campaign to. Everything else (Stripe receipts, marketing blasts,
            # personal mail) is ignored — left untouched in the Inbox.
            campaign_recipients = apollo_agent.get_sent_campaign_emails()
            print(
                f"Pipeline scope: {len(campaign_recipients)} campaign recipient(s)"
                " — only replies from these addresses will be drafted."
            )

            new_emails = [
                email
                for email in recent_emails
                if email.get("id")
                and email.get("id") not in processed_ids
                and (email.get("sender") or "").lower() in campaign_recipients
            ]

            ignored = [
                e for e in recent_emails
                if e.get("id")
                and e.get("id") not in processed_ids
                and (e.get("sender") or "").lower() not in campaign_recipients
            ]
            if ignored:
                print(
                    f"Ignoring {len(ignored)} non-campaign email(s)"
                    f" (e.g. {ignored[0].get('sender')!r})."
                )

            if not new_emails:
                print("No new campaign replies to draft.")

            for email_data in new_emails:
                _process_campaign_email(
                    graph, email_data, processed_ids, draft_attempts, MAX_DRAFT_ATTEMPTS
                )

        except KeyboardInterrupt:
            print("\nShutting down AI Email Agent...")
            break
        except Exception as e:
            print(f"Error in main loop: {e}")

        # ── Throttled LinkedIn inbox scrape (every ~10 min, not every iter) ──
        now = time.time()
        if LINKEDIN_ENABLED and now - last_linkedin_poll >= LINKEDIN_POLL_EVERY_SECONDS:
            try:
                processed_li_ids = poll_linkedin_inbox(processed_li_ids)
            except Exception as e:
                print(f"Error in LinkedIn polling: {e}")
            last_linkedin_poll = now

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    main()
