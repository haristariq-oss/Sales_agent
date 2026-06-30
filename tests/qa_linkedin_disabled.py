"""Verify the LinkedIn flow is DISABLED by default and email is untouched.
Nothing is deleted — gating is via the LINKEDIN_ENABLED flag.
"""
import sys, inspect
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import config, main, approval_ui

results=[]
def ck(n,c,e=""):
    c=bool(c); results.append(c); print(f"[{'PASS' if c else '**FAIL**'}] {n}")
    if e: print(f"        {e}")

print("="*68); print("LINKEDIN DISABLED — verification"); print("="*68)

# Flag default
ck("config.LINKEDIN_ENABLED defaults to False", config.LINKEDIN_ENABLED is False)
ck("main imported the flag (False)", main.LINKEDIN_ENABLED is False)
ck("approval_ui imported the flag (False)", approval_ui.LINKEDIN_ENABLED is False)

# main runtime gating present in source
msrc = inspect.getsource(main)
ck("inbox poll gated by LINKEDIN_ENABLED",
   "if LINKEDIN_ENABLED and now - last_linkedin_poll" in msrc)
ck("approved-DM send loop gated (queue not drained when off)",
   "pop_completed_linkedin_approvals() if LINKEDIN_ENABLED else []" in msrc)
ck("attachment-triggered DM gated",
   "if linkedin_message and LINKEDIN_ENABLED:" in msrc)

# approval_ui send endpoints + UI tabs
psrc = inspect.getsource(approval_ui.ApprovalRequestHandler._dispatch_post)
ck("manual-DM + campaign-send endpoints guard on the flag",
   psrc.count("LinkedIn flow is disabled") >= 2 and "if not LINKEDIN_ENABLED:" in psrc)
H = approval_ui.HTML_PAGE
ck("LinkedIn nav tabs hidden (display:none x2)",
   'data-target="linkedin-pipeline-view" style="display:none;"' in H and
   'data-target="marketing-view" style="display:none;"' in H)

# Email surfaces are NOT gated (must still be reachable)
ck("Email Pipeline + Email Agent tabs still visible",
   'data-target="dashboard-view"' in H and 'data-target="apollo-view"' in H and
   'data-target="apollo-view" style="display:none' not in H)
ck("email send paths (send_reply/send_new_email) NOT flag-gated",
   "LINKEDIN_ENABLED" not in inspect.getsource(main._try_send_reply))

print("="*68); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*68)
