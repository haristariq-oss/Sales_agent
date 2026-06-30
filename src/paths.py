"""Central filesystem layout for the app.

Every module resolves its data / config / log files through here, so paths are
correct no matter what directory the process is launched from. Code lives in
src/; runtime state in data/; secrets + prompts in config/; logs in logs/.
"""
import os

_SRC = os.path.dirname(os.path.abspath(__file__))   # .../src
ROOT = os.path.dirname(_SRC)                          # project root

DATA_DIR   = os.path.join(ROOT, "data")
CONFIG_DIR = os.path.join(ROOT, "config")
LOGS_DIR   = os.path.join(ROOT, "logs")

for _d in (DATA_DIR, CONFIG_DIR, LOGS_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass


def data(name: str) -> str:
    """Absolute path to a runtime-state file under data/."""
    return os.path.join(DATA_DIR, name)


def config(name: str) -> str:
    """Absolute path to a config/secret/prompt file under config/."""
    return os.path.join(CONFIG_DIR, name)


def logs(name: str) -> str:
    """Absolute path to a log file under logs/."""
    return os.path.join(LOGS_DIR, name)


ENV_FILE = os.path.join(CONFIG_DIR, ".env")
