import os
import platform
from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# --- API / SERVICE ---
VERSION = "1.0.0"
PORT = _int("PORT", 8080)
SOLVER_API_KEY = (os.getenv("SOLVER_API_KEY") or os.getenv("SOLVER_SERVICE_API_KEY") or "").strip()
SOLVER_MAX_RETRIES = _int("SOLVER_MAX_RETRIES", 2)
SOLVER_MAX_WAIT = _int("SOLVER_MAX_WAIT", 180)
SOLVER_HEADLESS = _bool("SOLVER_HEADLESS", False)
SOLVER_PUBLIC_URL = os.getenv("SOLVER_PUBLIC_URL", "").strip()

# --- TARGETS ---
DEFAULT_SITEKEY = os.getenv("DEFAULT_SITEKEY", "0x4AAAAAADuXG2nt8DMgL_NF")
DEFAULT_PAGEURL = os.getenv("DEFAULT_PAGEURL", "https://tma.foxigrow.com")
SOCPUBLIC_SITEKEY = os.getenv("SOCPUBLIC_SITEKEY", "0x4AAAAAAAufaStIBeFnOKze")
SOCPUBLIC_PAGEURL = os.getenv(
    "SOCPUBLIC_PAGEURL",
    "https://socpublic.com/auth/login",
)

# --- NETWORK ---
PROXY_URL = (os.getenv("PROXY_URL") or os.getenv("PROXY_URI") or "").strip()

NETWORK_MODE = os.getenv("SOLVER_NETWORK_MODE", "direct").strip().lower()
if not NETWORK_MODE or NETWORK_MODE == "xray":
    NETWORK_MODE = "direct"

# --- BROWSER ---
BROWSER_IDLE_TIMEOUT = _int("BROWSER_IDLE_TIMEOUT", 900)
BROWSER_MAX_SOLVES = _int("BROWSER_MAX_SOLVES", 250)
BROWSER_MAX_FAILURES = _int("BROWSER_MAX_FAILURES", 3)

# --- MONGO HEARTBEAT & DB RPC QUEUE ---
MONGO_URI = (os.getenv("MONGO_URI") or os.getenv("MONGO_URL") or "").strip()
MONGO_DB = os.getenv("MONGO_DB", "socpublic_db")
SOLVER_STATUS_COLLECTION = os.getenv("SOLVER_STATUS_COLLECTION", "solver_status")
SOLVER_REQUESTS_COLLECTION = os.getenv("SOLVER_REQUESTS_COLLECTION", "solver_requests")
HEARTBEAT_INTERVAL = _int("HEARTBEAT_INTERVAL", 60)

# --- PROXY SCANNER CREDENTIALS (for /loginProxy) ---
SP_USERNAME_PROXY = os.getenv("SP_USERNAME_PROXY", os.getenv("SP_USERNAME", "")).strip()
SP_PASSWORD_PROXY = os.getenv("SP_PASSWORD_PROXY", os.getenv("SP_PASSWORD", "")).strip()

# --- AUTO-SHUTDOWN (On-Demand Mode) ---
AUTO_SHUTDOWN_ENABLED = _bool("AUTO_SHUTDOWN_ENABLED", True)
AUTO_SHUTDOWN_INITIAL_TIMEOUT = _int("AUTO_SHUTDOWN_INITIAL_TIMEOUT", 180)  # Shut down if no requests in 3 mins
AUTO_SHUTDOWN_IDLE_TIMEOUT = _int("AUTO_SHUTDOWN_IDLE_TIMEOUT", 60)        # Shut down after 60s idle following a solve

