"""QA for Bug #4 fix: Gmail auth must NOT hang on a browser in headless/server
or background-thread contexts, while keeping local interactive first-login.
No real Google calls — Credentials/InstalledAppFlow are monkeypatched.
"""
import os, sys, threading, tempfile
import os as _os; sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import gmail
from gmail import Gmail

results = []
def check(name, cond, evidence=""):
    results.append(cond); print(f"[{'PASS' if cond else '**FAIL**'}] {name}")
    if evidence: print(f"        {evidence}")

class FakeCreds:
    def __init__(self, valid=True, expired=False, refresh_token=None):
        self.valid=valid; self.expired=expired; self.refresh_token=refresh_token; self.token="tok123"
    def to_json(self): return '{"token":"tok123"}'
    def refresh(self, req): self.valid=True; self.expired=False

class BrowserCalled(Exception): pass
class FakeFlow:
    @staticmethod
    def from_client_secrets_file(*a, **k):
        raise BrowserCalled("InstalledAppFlow/browser was invoked — would hang on a server!")

# Patch the browser flow everywhere so any attempt to use it is loud, not a hang.
gmail.InstalledAppFlow = FakeFlow

def fresh_env():
    for k in ("GMAIL_NONINTERACTIVE", "APPROVAL_HOST"):
        os.environ.pop(k, None)

print("="*70); print("AUTH / Bug #4 QA"); print("="*70)

# --- A: valid cached token on main thread -> returns creds, no browser ---
fresh_env()
tf = tempfile.NamedTemporaryFile(delete=False, suffix=".json"); tf.write(b'{"token":"x"}'); tf.close()
gmail.Credentials = type("C", (), {"from_authorized_user_file": staticmethod(lambda *a, **k: FakeCreds(valid=True))})
g = Gmail(token_cache_file=tf.name)
try:
    creds = g._load_or_refresh_credentials()
    check("A valid token returns creds, browser NOT opened", creds.token=="tok123")
except BrowserCalled as e:
    check("A valid token returns creds, browser NOT opened", False, str(e))

# --- F: expired but refreshable -> refresh, no browser ---
fresh_env()
gmail.Credentials = type("C", (), {"from_authorized_user_file": staticmethod(lambda *a, **k: FakeCreds(valid=False, expired=True, refresh_token="r"))})
g = Gmail(token_cache_file=tf.name)
try:
    creds = g._load_or_refresh_credentials()
    check("F expired+refreshable refreshes, browser NOT opened", creds.valid is True)
except BrowserCalled as e:
    check("F expired+refreshable refreshes, browser NOT opened", False, str(e))

# For B/C/D/E: no usable token (point at a path that does not exist)
missing = os.path.join(tempfile.gettempdir(), "definitely_no_token_abc123.json")
if os.path.exists(missing): os.remove(missing)
gmail.Credentials = type("C", (), {"from_authorized_user_file": staticmethod(lambda *a, **k: FakeCreds(valid=False))})

# --- E: main thread, no env -> interactive allowed (local first-login preserved) ---
fresh_env()
g = Gmail(token_cache_file=missing)
check("E main-thread interactive auth allowed (local login kept)", g._interactive_auth_allowed() is True)

# --- D: APPROVAL_HOST=0.0.0.0 -> interactive NOT allowed ---
fresh_env(); os.environ["APPROVAL_HOST"]="0.0.0.0"
g = Gmail(token_cache_file=missing)
check("D APPROVAL_HOST=0.0.0.0 -> interactive disallowed", g._interactive_auth_allowed() is False)

# --- C: GMAIL_NONINTERACTIVE=1 main thread, no token -> RuntimeError, no browser ---
fresh_env(); os.environ["GMAIL_NONINTERACTIVE"]="1"
g = Gmail(token_cache_file=missing)
try:
    g._load_or_refresh_credentials()
    check("C NONINTERACTIVE raises (no hang/browser)", False, "did not raise")
except BrowserCalled as e:
    check("C NONINTERACTIVE raises (no hang/browser)", False, "browser opened!")
except RuntimeError as e:
    check("C NONINTERACTIVE raises (no hang/browser)", True, f"RuntimeError raised (good)")

# --- B: background thread, no token -> RuntimeError FAST, no hang, no browser ---
fresh_env()
g = Gmail(token_cache_file=missing)
box = {}
def worker():
    try:
        g._load_or_refresh_credentials()
        box["r"] = "returned (unexpected)"
    except BrowserCalled:
        box["r"] = "browser"
    except RuntimeError:
        box["r"] = "runtime_error"
    except Exception as e:
        box["r"] = f"other:{type(e).__name__}"
t = threading.Thread(target=worker); t.start(); t.join(timeout=5)
if t.is_alive():
    check("B background thread fails fast (no hang)", False, "HUNG > 5s")
else:
    check("B background thread fails fast (no hang)", box.get("r")=="runtime_error", f"outcome={box.get('r')}")

os.remove(tf.name)
print("="*70); print(f"RESULT: {sum(results)}/{len(results)} checks passed"); print("="*70)
