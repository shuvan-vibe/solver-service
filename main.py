"""Self-hosted Turnstile solver microservice.

FastAPI + SeleniumBase UC browser (direct IP by default, or optional HTTP proxy).

Endpoints
---------
GET /                        - liveness (public)
GET /health                  - detailed status (API key)
GET /getToken                - legacy foxigrow token (API key)
GET /getSocpublicToken       - Socpublic login token (API key)
GET /solve?sitekey=&pageurl= - generic token (API key)
GET /warmup                  - pre-start browser (API key)
"""

import asyncio
import html as html_lib
import ipaddress
import json
import logging
import os
import platform
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import unquote, urlparse

import aiohttp
import config
import yarl
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="Turnstile Solver API", version=config.VERSION)

# One browser, one solve at a time.
solve_lock = threading.Lock()
_mongo_lock = threading.Lock()
_BG_TASKS: set[asyncio.Task] = set()

service_started_at = time.time()
is_shutting_down = False
global_sb_context = None
global_sb = None
_browser_proxy_str: Optional[str] = None
_browser_alive_cached = False
browser_solve_count = 0
total_solves = 0
active_jobs = 0
consecutive_failures = 0
last_solve_at = 0.0
last_solve_success = None


# ---------------------------------------------------------------------------
# Auth & Input Validation
# ---------------------------------------------------------------------------
def _validate_sitekey(sitekey: str) -> str:
    sk = (sitekey or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z_-]{8,100}", sk):
        raise HTTPException(status_code=400, detail="Invalid Turnstile sitekey")
    return sk


def _validate_public_http_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url or len(url) > 2048:
        raise HTTPException(status_code=400, detail="Invalid pageurl length")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="pageurl must be an http(s) URL")
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(status_code=400, detail="Restricted target host")
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise HTTPException(status_code=400, detail="Restricted IP target")
    except ValueError:
        pass
    return url


async def check_api_key(request: Request):
    if not config.SOLVER_API_KEY:
        client_host = request.client.host if request.client else ""
        if client_host in ("127.0.0.1", "::1") and not (
            os.getenv("GITHUB_ACTIONS") or os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RENDER")
        ):
            return
        raise HTTPException(status_code=503, detail="Solver API key is not configured")
    provided = request.headers.get("X-API-Key", "")
    if not secrets.compare_digest(
        provided.encode("utf-8", errors="ignore"),
        config.SOLVER_API_KEY.encode("utf-8"),
    ):
        raise HTTPException(status_code=401, detail="Invalid API key")


# ---------------------------------------------------------------------------
# Proxy helpers
# ---------------------------------------------------------------------------
def parse_proxy(raw_proxy: str) -> Optional[str]:
    """Accept USER:PASS@HOST:PORT or HOST:PORT:USER:PASS."""
    if not raw_proxy or not raw_proxy.strip():
        return None
    raw_proxy = raw_proxy.strip()
    if "@" in raw_proxy:
        return raw_proxy
    try:
        parts = raw_proxy.split(":")
        if len(parts) == 4:
            host, port, user, password = parts
            return f"{user}:{password}@{host}:{port}"
        logger.warning("Unsupported PROXY_URL format: expected 4 parts, got %s", len(parts))
        return None
    except Exception as exc:
        logger.error("Failed to parse proxy: %s", exc)
        return None


def _get_proxy_str() -> Optional[str]:
    if config.NETWORK_MODE == "proxy":
        return parse_proxy(config.PROXY_URL)
    return None


# ---------------------------------------------------------------------------
# Browser lifecycle
# ---------------------------------------------------------------------------
def browser_alive() -> bool:
    """Thread-safe browser liveness check (avoids touching WebDriver while solve_lock is held)."""
    if global_sb is None:
        return False
    if not solve_lock.acquire(blocking=False):
        return _browser_alive_cached
    try:
        if global_sb is None:
            return False
        _ = global_sb.driver.title
        return True
    except Exception:
        return False
    finally:
        solve_lock.release()


def close_browser():
    global global_sb_context, global_sb, browser_solve_count, consecutive_failures, _browser_proxy_str, _browser_alive_cached
    if global_sb_context is not None:
        try:
            global_sb_context.__exit__(None, None, None)
        except Exception:
            pass
    global_sb = None
    global_sb_context = None
    _browser_proxy_str = None
    _browser_alive_cached = False
    browser_solve_count = 0
    consecutive_failures = 0


def _launch_browser(proxy_str: Optional[str], pageurl: str):
    global global_sb_context, global_sb, browser_solve_count, consecutive_failures, _browser_proxy_str, _browser_alive_cached

    from seleniumbase import SB

    is_linux = platform.system() == "Linux"
    is_docker = os.path.exists("/.dockerenv") or bool(
        os.environ.get("RAILWAY_ENVIRONMENT")
    )
    docker_args = (
        "--no-sandbox,--disable-dev-shm-usage,--disable-gpu" if is_docker else None
    )

    kwargs = dict(
        uc=True,
        proxy=proxy_str,
        xvfb=is_linux,
        headless=config.SOLVER_HEADLESS,
        use_chromium=True,
        ad_block=True,
        locale_code="en",
    )
    if docker_args:
        kwargs["chromium_arg"] = docker_args

    logger.info(
        "Launching SeleniumBase UC browser (proxy=%s)",
        "configured" if proxy_str else "none",
    )
    ctx = SB(**kwargs)
    sb = ctx.__enter__()

    try:
        sb.driver.set_page_load_timeout(45)
        logger.info("Opening %s...", pageurl)
        sb.open(pageurl)
        time.sleep(3)
    except Exception:
        try:
            ctx.__exit__(None, None, None)
        except Exception:
            pass
        raise

    global_sb_context = ctx
    global_sb = sb
    _browser_proxy_str = proxy_str
    _browser_alive_cached = True
    browser_solve_count = 0
    consecutive_failures = 0
    return sb


def _ensure_browser(proxy_str: Optional[str], pageurl: str):
    global global_sb, browser_solve_count, consecutive_failures, _browser_alive_cached

    alive = False
    if (
        global_sb is not None
        and proxy_str == _browser_proxy_str
        and browser_solve_count < config.BROWSER_MAX_SOLVES
        and consecutive_failures < config.BROWSER_MAX_FAILURES
    ):
        try:
            _ = global_sb.driver.title
            alive = True
        except Exception:
            alive = False

    if not alive:
        logger.info(
            "Browser state (count=%s, failures=%s, proxy_match=%s). Launching fresh browser.",
            browser_solve_count,
            consecutive_failures,
            proxy_str == _browser_proxy_str,
        )
        close_browser()
        _launch_browser(proxy_str, pageurl)
    else:
        logger.info("Reusing browser (count=%s). Refreshing page...", browser_solve_count)
        global_sb.driver.set_page_load_timeout(45)
        global_sb.open(pageurl)
        time.sleep(2)
        _browser_alive_cached = True

    return global_sb


def stabilize_browser():
    """Reconnect CDP after uc_gui_click_captcha() disconnects it."""
    global global_sb, _browser_alive_cached
    if global_sb is None:
        return
    try:
        try:
            global_sb.reconnect(0.5)
        except Exception:
            pass
        global_sb.driver.get("about:blank")
        time.sleep(0.3)
        _ = global_sb.driver.title
        _browser_alive_cached = True
        logger.info("Browser stabilized for reuse.")
    except Exception as exc:
        _browser_alive_cached = False
        logger.warning("Could not stabilize browser: %s", exc)


def _finish_success(token: str) -> str:
    global consecutive_failures, last_solve_success
    consecutive_failures = 0
    last_solve_success = True
    stabilize_browser()
    return token


def _finish_failure():
    global consecutive_failures, last_solve_success
    last_solve_success = False
    close_browser()
    consecutive_failures = config.BROWSER_MAX_FAILURES


# ---------------------------------------------------------------------------
# Turnstile injection / solve
# ---------------------------------------------------------------------------
def _is_cdp_mode(sb) -> bool:
    try:
        if hasattr(sb, "is_cdp_mode_active"):
            return bool(sb.is_cdp_mode_active())
    except Exception:
        pass
    return bool(getattr(sb, "cdp", None))


def _eval_js(sb, expr: str):
    """Evaluate a JS expression in either SeleniumBase CDP Mode or classic WebDriver mode."""
    if _is_cdp_mode(sb):
        return sb.execute_script(expr)
    return sb.execute_script(f"return ({expr});")


TOKEN_JS = """
(function(){
    // 1. Our injected widget's callback.
    if (window.__turnstileToken) return window.__turnstileToken;
    // 2. The page's own Cloudflare widget writes the token here.
    var inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
    for (var i = 0; i < inputs.length; i++) {
        if (inputs[i].value) return inputs[i].value;
    }
    // 3. Ask the Turnstile API for any rendered widget's response.
    if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
        try {
            var resp = window.turnstile.getResponse();
            if (resp) return resp;
        } catch(e) {}
    }
    return null;
})()
"""

PAGE_STATE_JS = """
(function(){
    var inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
    var values = [];
    for (var i = 0; i < inputs.length; i++) values.push(!!inputs[i].value);
    var iframes = [];
    var frames = document.querySelectorAll('iframe');
    for (var j = 0; j < frames.length; j++) {
        iframes.push({
            src: (frames[j].src || '').slice(0, 120),
            visible: !!(frames[j].offsetWidth || frames[j].offsetHeight)
        });
    }
    return {
        url: location.href,
        title: document.title,
        turnstileExists: typeof window.turnstile !== 'undefined',
        injected: !!window.__turnstileInjected,
        injectedToken: window.__turnstileToken || null,
        injectedError: window.__turnstileError || null,
        cfWidgets: document.querySelectorAll('.cf-turnstile').length,
        responseInputs: inputs.length,
        responseInputsFilled: values,
        iframes: iframes
    };
})()
"""


def _page_has_widget(sb) -> bool:
    """True when the target page renders its own Turnstile iframe (excluding our injected one)."""
    try:
        return bool(
            _eval_js(
                sb,
                """(function(){
                    var frames = document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]');
                    for (var i = 0; i < frames.length; i++) {
                        if (!frames[i].closest('#__cf_turnstile_solver') && (frames[i].offsetWidth || frames[i].offsetHeight)) {
                            return true;
                        }
                    }
                    return false;
                })()""",
            )
        )
    except Exception:
        return False


def _switch_to_turnstile_if_needed(sb) -> None:
    """Click 'Change captcha type' (EN/RU) if the page defaults to another captcha (e.g. reCAPTCHA)."""
    if _page_has_widget(sb):
        return
    try:
        clicked_text = _eval_js(
            sb,
            """(function(){
                var phrases = [
                    'change captcha type',
                    'сменить тип капчи',
                    'изменить тип капчи',
                    'сменить капчу',
                    'другая капча'
                ];
                var hasRecaptcha = !!document.querySelector('iframe[src*="recaptcha"]');
                var candidates = document.querySelectorAll('button, a, [role="button"], span, div, p');
                var exactMatch = null;
                var fuzzyMatch = null;
                for (var i = 0; i < candidates.length; i++) {
                    var el = candidates[i];
                    if (!(el.offsetWidth || el.offsetHeight)) continue;
                    var txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                    if (!txt || txt.length > 60) continue;
                    if (phrases.indexOf(txt) !== -1) {
                        exactMatch = el;
                    } else if (
                        hasRecaptcha
                        && el.matches('button, a, [role="button"]')
                        && (txt.indexOf('captcha') !== -1 || txt.indexOf('капч') !== -1)
                    ) {
                        fuzzyMatch = el;
                    }
                }
                var target = exactMatch || fuzzyMatch;
                if (target) {
                    var label = (target.innerText || target.textContent || '').trim();
                    target.click();
                    return label;
                }
                return null;
            })()""",
        )
    except Exception as exc:
        logger.warning("Failed to check/click 'Change captcha type': %s", exc)
        return

    if not clicked_text:
        logger.info("No 'Change captcha type' button found on page.")
        return

    logger.info("Clicked captcha switch button (%r); waiting for Turnstile iframe...", clicked_text)
    for _ in range(16):  # up to 8s
        time.sleep(0.5)
        if _page_has_widget(sb):
            logger.info("Native Turnstile iframe appeared after switching captcha type.")
            return
    logger.warning("Turnstile iframe did not appear within 8s after clicking %r.", clicked_text)


def _capture_diagnostics(sb, tag: str = "timeout") -> None:
    """Save a screenshot and dump page state so failures are debuggable."""
    try:
        path = os.path.join(os.getcwd(), f"{tag}.png")
        sb.save_screenshot(path)
        logger.info("Diagnostics screenshot: %s", path)
    except Exception as exc:
        logger.warning("Diagnostics screenshot failed: %s", exc)

    try:
        logger.info("Page state: %s", _eval_js(sb, PAGE_STATE_JS))
    except Exception as exc:
        logger.warning("Page state dump failed: %s", exc)

    try:
        logger.info("Current URL: %s | title: %s", sb.get_current_url(), sb.get_page_title())
    except Exception:
        pass


def get_inject_js(sitekey: str) -> str:
    safe_sitekey = json.dumps(sitekey)
    return f"""
(function() {{
    var existing = document.getElementById('__cf_turnstile_solver');
    if (window.__turnstileInjected && existing) return;
    window.__turnstileInjected = true;
    window.__turnstileToken = null;
    window.__turnstileError = null;
    window.__turnstileWidgetId = null;
    if (existing) existing.remove();

    var container = document.createElement('div');
    container.id = '__cf_turnstile_solver';
    container.className = 'cf-turnstile-wrapper';
    container.style.cssText = 'position:fixed;top:50px;left:50px;z-index:2147483647;background:white;padding:10px;';
    document.body.appendChild(container);

    window.__onTurnstileLoad = function() {{
        try {{
            if (window.__turnstileWidgetId !== null) return;
            var widgetId = window.turnstile.render('#__cf_turnstile_solver', {{
                sitekey: {safe_sitekey},
                callback: function(token) {{
                    window.__turnstileToken = token;
                    console.log('[Solver] Token received');
                }},
                'error-callback': function(code) {{
                    window.__turnstileError = String(code);
                    console.log('[Solver] Error: ' + code);
                }},
                'expired-callback': function() {{
                    window.__turnstileToken = null;
                }}
            }});
            window.__turnstileWidgetId = widgetId;
        }} catch(e) {{
            window.__turnstileError = 'render_failed: ' + String(e);
        }}
    }};

    if (typeof window.turnstile !== 'undefined') {{
        window.__onTurnstileLoad();
        return;
    }}

    var script = document.createElement('script');
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=__onTurnstileLoad';
    script.async = true;
    script.defer = true;
    document.head.appendChild(script);
}})();
"""


def solve_turnstile(sitekey: str, pageurl: str) -> Optional[str]:
    """Navigate to target page, inject Turnstile, auto-solve, return token."""
    global global_sb, browser_solve_count, total_solves

    proxy_str = _get_proxy_str()

    try:
        sb = _ensure_browser(proxy_str, pageurl)
        browser_solve_count += 1
        total_solves += 1

        sb.wait_for_element("body", timeout=30)

        _switch_to_turnstile_if_needed(sb)
        native_widget = _page_has_widget(sb)

        if native_widget:
            logger.info("Page already has a native Turnstile widget; skipping injection.")
        else:
            logger.info("Injecting Turnstile widget (sitekey=%s)...", sitekey)
            try:
                sb.execute_script(get_inject_js(sitekey))
            except Exception as exc:
                logger.error("Failed to inject widget: %s", exc)
                _finish_failure()
                return None

        logger.info("Waiting for Turnstile API to load...")
        api_loaded = False
        for attempt in range(40):  # up to 20s
            time.sleep(0.5)
            try:
                status = _eval_js(
                    sb,
                    """(function(){
                        var pageToken = null;
                        var inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
                        for (var i = 0; i < inputs.length; i++) {
                            if (inputs[i].value) { pageToken = inputs[i].value; break; }
                        }
                        if (!pageToken && window.turnstile && typeof window.turnstile.getResponse === 'function') {
                            try { pageToken = window.turnstile.getResponse(); } catch(e) {}
                        }
                        return {
                            turnstileExists: typeof window.turnstile !== 'undefined',
                            injected: !!window.__turnstileInjected,
                            token: window.__turnstileToken || pageToken || null,
                            error: window.__turnstileError || null,
                            cfWidgets: document.querySelectorAll('.cf-turnstile').length,
                            iframes: document.querySelectorAll('iframe').length
                        };
                    })()""",
                )
                if status and status.get("token") and len(str(status["token"])) > 10:
                    logger.info("Token auto-granted during API load wait!")
                    return _finish_success(status["token"])
                if status and status.get("turnstileExists"):
                    api_loaded = True
                    logger.info("Turnstile API loaded after %.1fs", (attempt + 1) * 0.5)
                    time.sleep(3)  # let the iframe render
                    break
                if attempt == 10 and not native_widget and status and not status.get("injected"):
                    logger.warning("Injection lost - re-injecting Turnstile widget...")
                    sb.execute_script(get_inject_js(sitekey))
            except Exception:
                pass

        if not api_loaded:
            logger.warning("Turnstile API slow to load - continuing anyway...")

        token = _eval_js(sb, TOKEN_JS)
        if token and len(str(token)) > 10:
            logger.info("Token auto-granted (invisible solve)!")
            return _finish_success(token)

        click_frame = (
            'iframe[src*="challenges.cloudflare.com"]'
            if _page_has_widget(sb)
            else "#__cf_turnstile_solver iframe"
        )

        # Strategy 1: SeleniumBase's UC GUI click (best on Linux/Xvfb).
        logger.info("Strategy 1: Attempting uc_gui_click_captcha(%s)...", click_frame)
        try:
            sb.uc_gui_click_captcha(frame=click_frame)
            logger.info("uc_gui_click_captcha() completed")
            time.sleep(2)
            token = _eval_js(sb, TOKEN_JS)
            if token and len(str(token)) > 10:
                logger.info("Token obtained via uc_gui_click_captcha!")
                return _finish_success(token)
        except Exception as exc:
            logger.warning("uc_gui_click_captcha() failed: %s", exc)
            try:
                sb.reconnect(0.5)
            except Exception:
                pass

        # Strategy 2: direct iframe click.
        logger.info("Strategy 2: Attempting uc_click(%s)...", click_frame)
        try:
            sb.uc_click(click_frame)
            logger.info("uc_click completed")
        except Exception as exc:
            logger.warning("uc_click failed: %s", exc)

        logger.info("Waiting for Turnstile token (up to 30s)...")
        for i in range(60):
            time.sleep(0.5)
            try:
                token = _eval_js(sb, TOKEN_JS)
                if token and len(str(token)) > 10:
                    logger.info("SUCCESS! Token obtained in %.1fs", (i + 1) * 0.5)
                    return _finish_success(token)

                error = _eval_js(sb, "window.__turnstileError || null")
                if error:
                    logger.warning("Turnstile widget error: %s", error)
                    sb.execute_script(
                        """(function(){
                            window.__turnstileError = null;
                            if (window.turnstile && window.__turnstileWidgetId !== null) {
                                try { window.turnstile.reset(window.__turnstileWidgetId); } catch(e) {}
                            }
                        })();"""
                    )

                if i == 20:
                    logger.info("Retrying click on Turnstile widget...")
                    try:
                        sb.uc_gui_click_captcha(frame=click_frame)
                    except Exception:
                        try:
                            sb.reconnect(0.5)
                            sb.uc_click(click_frame if native_widget else "#__cf_turnstile_solver")
                        except Exception:
                            pass
            except Exception:
                pass

        _capture_diagnostics(sb, tag="timeout")
        logger.error("Timeout: No Turnstile token after 30s")
        raise Exception("Turnstile timeout")

    except Exception as exc:
        logger.error("Error during solve: %s", exc)
        logger.info("Forcing browser restart on next attempt to recover.")
        _finish_failure()
        return None


# ---------------------------------------------------------------------------
# Solve orchestration
# ---------------------------------------------------------------------------
class SolveBusy(Exception):
    pass


def _solve_with_lock(sitekey: str, pageurl: str) -> dict:
    global last_solve_at

    if not solve_lock.acquire(timeout=config.SOLVER_MAX_WAIT):
        raise SolveBusy()

    try:
        last_solve_at = time.time()
        started = time.time()

        for attempt in range(1, config.SOLVER_MAX_RETRIES + 1):
            try:
                logger.info(
                    "Solve attempt %s/%s for %s",
                    attempt,
                    config.SOLVER_MAX_RETRIES,
                    pageurl,
                )
                token = solve_turnstile(sitekey, pageurl)
                if token:
                    return {
                        "success": True,
                        "token": token,
                        "elapsed_s": round(time.time() - started, 2),
                        "attempts": attempt,
                    }
                logger.warning("Attempt %s failed", attempt)
            except Exception as exc:
                logger.error("Attempt %s error: %s", attempt, exc)

        return {
            "success": False,
            "error": "Failed after all retries",
            "elapsed_s": round(time.time() - started, 2),
        }
    finally:
        last_solve_at = time.time()
        solve_lock.release()


def _warmup_browser(pageurl: str) -> None:
    global last_solve_at
    if not solve_lock.acquire(timeout=config.SOLVER_MAX_WAIT):
        raise SolveBusy()
    try:
        last_solve_at = time.time()
        _ensure_browser(_get_proxy_str(), pageurl)
        last_solve_at = time.time()
    finally:
        solve_lock.release()


async def _solve_common(sitekey: str, pageurl: str, label: str):
    status_code, content = await _run_solve_job(sitekey, pageurl, label)
    return JSONResponse(status_code=status_code, content=content)


# ---------------------------------------------------------------------------
# MongoDB shared client + Heartbeat + Direct DB RPC Queue
# ---------------------------------------------------------------------------
_mongo_client = None


def _get_mongo_db():
    global _mongo_client
    if not config.MONGO_URI:
        return None
    if _mongo_client is None:
        with _mongo_lock:
            if _mongo_client is None:
                from pymongo import MongoClient

                _mongo_client = MongoClient(
                    config.MONGO_URI,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                    socketTimeoutMS=10000,
                )
    return _mongo_client[config.MONGO_DB]


def _write_heartbeat():
    db = _get_mongo_db()
    if db is None:
        return
    doc = {
        "healthy": True,
        "db_queue": True,
        "version": config.VERSION,
        "network_mode": config.NETWORK_MODE,
        "browser_alive": browser_alive(),
        "updated_at": datetime.now(timezone.utc),
    }
    if config.SOLVER_PUBLIC_URL:
        doc["url"] = config.SOLVER_PUBLIC_URL
    else:
        doc["url"] = ""
    db[config.SOLVER_STATUS_COLLECTION].update_one(
        {"_id": "active"}, {"$set": doc}, upsert=True
    )


def _mark_offline():
    db = _get_mongo_db()
    if db is None:
        return
    db[config.SOLVER_STATUS_COLLECTION].update_one(
        {"_id": "active"},
        {
            "$set": {
                "healthy": False,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )


async def heartbeat_loop():
    if not config.MONGO_URI:
        return
    while not is_shutting_down:
        try:
            await asyncio.to_thread(_write_heartbeat)
        except Exception as exc:
            logger.warning("Heartbeat failed: %s", exc)
        await asyncio.sleep(config.HEARTBEAT_INTERVAL)


def _init_solver_requests_index():
    db = _get_mongo_db()
    if db is None:
        return
    col = db[config.SOLVER_REQUESTS_COLLECTION]
    try:
        col.create_index([("status", 1), ("created_at", 1)])
        col.create_index("created_at", expireAfterSeconds=1800)
    except Exception as exc:
        logger.debug("Index setup skipped: %s", exc)


def _claim_next_solver_request():
    db = _get_mongo_db()
    if db is None:
        return None
    from pymongo import ReturnDocument

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(seconds=210)
    col = db[config.SOLVER_REQUESTS_COLLECTION]
    # Mark expired pending items failed cleanly before claiming
    try:
        col.update_many(
            {"status": "pending", "created_at": {"$lt": cutoff}},
            {"$set": {"status": "failed", "error": "Request expired before pickup", "completed_at": now_utc}},
        )
    except Exception:
        pass
    return col.find_one_and_update(
        {"status": "pending", "created_at": {"$gte": cutoff}},
        {"$set": {"status": "processing", "started_at": now_utc}},
        sort=[("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def _complete_solver_request(req_id, update_fields: dict):
    db = _get_mongo_db()
    if db is None:
        return
    payload = dict(update_fields)
    payload["completed_at"] = datetime.now(timezone.utc)
    db[config.SOLVER_REQUESTS_COLLECTION].update_one(
        {"_id": req_id},
        {"$set": payload},
    )


async def _run_solve_job(sitekey: str, pageurl: str, label: str) -> tuple[int, dict]:
    global active_jobs
    active_jobs += 1
    try:
        try:
            result = await run_in_threadpool(_solve_with_lock, sitekey, pageurl)
        except SolveBusy:
            return 429, {"success": False, "error": "Solver busy, try again later"}

        logger.info(
            "%s solve finished: success=%s elapsed=%ss",
            label,
            result.get("success"),
            result.get("elapsed_s"),
        )
        return (200 if result.get("success") else 503), result
    finally:
        active_jobs = max(0, active_jobs - 1)


async def db_queue_worker():
    """Poll MongoDB solver_requests queue so bots communicate without any public tunnel."""
    global active_jobs
    if not config.MONGO_URI:
        return
    await asyncio.to_thread(_init_solver_requests_index)
    # Publish healthy status immediately on startup so waiting callers don't wait 60s
    try:
        await asyncio.to_thread(_write_heartbeat)
        logger.info("MongoDB solver_requests RPC queue worker started & status published.")
    except Exception as exc:
        logger.warning("Initial heartbeat write failed: %s", exc)

    while not is_shutting_down:
        try:
            req = await asyncio.to_thread(_claim_next_solver_request)
            if not req:
                await asyncio.sleep(0.5)
                continue

            req_id = req["_id"]
            action = str(req.get("action") or "solve").strip()
            logger.info("Picked up DB RPC job %s (action=%s)", req_id, action)
            active_jobs += 1
            try:
                if action == "loginProxy":
                    user = req.get("username") or config.SP_USERNAME_PROXY
                    pwd = req.get("password") or config.SP_PASSWORD_PROXY
                    status_code, body = await _execute_login_proxy(user, pwd)
                else:
                    raw_sk = req.get("sitekey") or config.SOCPUBLIC_SITEKEY
                    raw_url = req.get("pageurl") or config.SOCPUBLIC_PAGEURL
                    try:
                        sitekey = _validate_sitekey(str(raw_sk))
                        pageurl = _validate_public_http_url(str(raw_url))
                    except HTTPException as exc:
                        status_code, body = exc.status_code, {"success": False, "error": exc.detail}
                    else:
                        status_code, body = await _run_solve_job(sitekey, pageurl, f"db:{action}")

                ok = bool(body.get("success")) and status_code == 200
                final_doc = dict(body)
                final_doc["status"] = "done" if ok else "failed"
                await asyncio.to_thread(_complete_solver_request, req_id, final_doc)
            finally:
                active_jobs = max(0, active_jobs - 1)
        except Exception as exc:
            logger.error("DB queue worker error: %s", exc)
            await asyncio.sleep(1.0)


async def browser_idle_monitor():
    while True:
        await asyncio.sleep(30)
        if not last_solve_at:
            continue
        if time.time() - last_solve_at < config.BROWSER_IDLE_TIMEOUT:
            continue
        if not solve_lock.acquire(blocking=False):
            continue
        try:
            if global_sb is not None:
                logger.info(
                    "Browser idle for %ss - closing browser",
                    config.BROWSER_IDLE_TIMEOUT,
                )
                await run_in_threadpool(close_browser)
        except Exception:
            logger.exception("Browser idle close error")
        finally:
            solve_lock.release()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/")
def root():
    return {
        "status": "ok",
        "service": "Turnstile Solver API",
        "version": config.VERSION,
    }


@app.get("/health")
async def health(_=Depends(check_api_key)):
    return {
        "status": "ok",
        "version": config.VERSION,
        "network_mode": config.NETWORK_MODE,
        "browser_alive": browser_alive(),
        "solve_count": browser_solve_count,
        "total_solves": total_solves,
        "active_jobs": active_jobs,
        "consecutive_failures": consecutive_failures,
        "last_solve_at": last_solve_at,
        "last_solve_success": last_solve_success,
        "public_url": config.SOLVER_PUBLIC_URL or None,
    }


@app.get("/getToken")
async def get_token(_=Depends(check_api_key)):
    return await _solve_common(
        config.DEFAULT_SITEKEY, config.DEFAULT_PAGEURL, "default"
    )


@app.get("/getSocpublicToken")
async def get_socpublic_token(_=Depends(check_api_key)):
    return await _solve_common(
        config.SOCPUBLIC_SITEKEY, config.SOCPUBLIC_PAGEURL, "socpublic"
    )


@app.get("/solve")
async def solve(
    sitekey: str,
    pageurl: str,
    _=Depends(check_api_key),
):
    clean_sitekey = _validate_sitekey(sitekey)
    clean_url = _validate_public_http_url(pageurl)
    return await _solve_common(clean_sitekey, clean_url, "generic")


@app.get("/warmup")
async def warmup(pageurl: Optional[str] = None, _=Depends(check_api_key)):
    global active_jobs
    target = _validate_public_http_url(pageurl) if pageurl else config.SOCPUBLIC_PAGEURL
    active_jobs += 1
    try:
        await run_in_threadpool(_warmup_browser, target)
        return {"success": True, "browser_alive": browser_alive()}
    except SolveBusy:
        return JSONResponse(
            status_code=429,
            content={"success": False, "error": "Solver busy, try again later"},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=503, content={"success": False, "error": str(exc)}
        )
    finally:
        active_jobs = max(0, active_jobs - 1)


async def _submit_socpublic_login(username: str, password: str, token: str) -> dict:
    """Submit credentials and Turnstile token to Socpublic via active proxy/tunnel."""
    login_url = "https://socpublic.com/auth/login"
    sp_url = yarl.URL("https://socpublic.com")

    proxy_url = None
    if config.NETWORK_MODE == "proxy" and config.PROXY_URL:
        parsed = parse_proxy(config.PROXY_URL)
        if parsed:
            proxy_url = f"http://{parsed}"

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    }
    payload = {
        "name": username,
        "password": password,
        "captcha": token,
    }

    def _extract_inertia(body: str) -> Optional[dict]:
        stripped = (body or "").lstrip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and ("props" in parsed or "component" in parsed):
                    return parsed
            except Exception:
                pass
        m = re.search(
            r'<script[^>]*data-page=["\']app["\'][^>]*>(.*?)</script>',
            body or "",
            re.DOTALL | re.IGNORECASE,
        )
        if m:
            raw_script = m.group(1).strip()
            for candidate in (raw_script, html_lib.unescape(raw_script)):
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict) and ("props" in parsed or "component" in parsed):
                        return parsed
                except Exception:
                    pass
        return None

    logger.info(
        "Submitting Socpublic login (user=%s) via proxy %s...",
        username,
        proxy_url or "direct",
    )
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        inertia_version = ""
        try:
            async with session.get(
                login_url,
                headers=base_headers,
                proxy=proxy_url,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as init_resp:
                init_body = await init_resp.text(errors="ignore")
                init_page = _extract_inertia(init_body)
                if init_page and init_page.get("version"):
                    inertia_version = str(init_page["version"])
        except Exception as exc:
            logger.error("GET /auth/login failed: %s", exc)
            return {"success": False, "error": f"Login init GET failed: {exc}"}

        xsrf_morsel = session.cookie_jar.filter_cookies(sp_url).get("XSRF-TOKEN")
        post_headers = dict(base_headers)
        post_headers.update({
            "X-Inertia": "true",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/json",
            "Referer": login_url,
            "Origin": "https://socpublic.com",
        })
        if inertia_version:
            post_headers["X-Inertia-Version"] = inertia_version
        if xsrf_morsel and xsrf_morsel.value:
            post_headers["X-XSRF-TOKEN"] = unquote(xsrf_morsel.value)

        try:
            async with session.post(
                login_url,
                json=payload,
                headers=post_headers,
                proxy=proxy_url,
                timeout=aiohttp.ClientTimeout(total=35),
            ) as resp:
                resp_status = resp.status
                resp_url = str(resp.url)
                resp_text = await resp.text(errors="ignore")
        except Exception as exc:
            logger.error("POST /auth/login failed: %s", exc)
            return {"success": False, "error": f"Login POST failed: {exc}"}

        logger.info("Login response: status=%s, url=%s", resp_status, resp_url)
        resp_page = _extract_inertia(resp_text)
        resp_errors = ((resp_page or {}).get("props") or {}).get("errors") or {}
        if resp_errors or "/auth/" in resp_url:
            err_msg = (
                "; ".join(f"{k}: {v}" for k, v in resp_errors.items() if v)
                if resp_errors
                else f"Redirected to {resp_url}"
            )
            logger.error("Login rejected by Socpublic: %s", err_msg)
            return {"success": False, "error": f"Socpublic login rejected: {err_msg}"}

        cookie_parts = [f"{c.key}={c.value}" for c in session.cookie_jar]
        if not cookie_parts:
            logger.error("No cookies received in response")
            return {"success": False, "error": "No cookies captured from login"}

        # Verify strictly on /account/tasks (reject 409, Cloudflare challenges, non-Inertia HTML, exceptions)
        verify_headers = dict(base_headers)
        verify_headers.update({
            "X-Inertia": "true",
            "X-Requested-With": "XMLHttpRequest",
        })
        if inertia_version:
            verify_headers["X-Inertia-Version"] = inertia_version
        try:
            async with session.get(
                "https://socpublic.com/account/tasks?list=feed&per=20",
                headers=verify_headers,
                proxy=proxy_url,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as v_resp:
                v_url = str(v_resp.url)
                v_body = await v_resp.text(errors="ignore")
                v_low = v_body.lower()
                cf_blocked = any(
                    ind in v_low
                    for ind in ("just a moment", "cf_chl_opt", "challenge-platform", "cf-turnstile-response")
                )
                if v_resp.status != 200 or "/auth/" in v_url or cf_blocked:
                    return {
                        "success": False,
                        "error": f"Verification failed (status={v_resp.status}, url={v_url}, cf={cf_blocked})",
                    }
                v_page = _extract_inertia(v_body)
                v_props = (v_page or {}).get("props") or {}
                if "tasks" not in v_props and not (isinstance(v_props.get("auth"), dict) and v_props["auth"].get("user")):
                    return {
                        "success": False,
                        "error": "Verification failed: authenticated Inertia tasks payload missing",
                    }
        except Exception as exc:
            logger.error("Cookie verification error: %s", exc)
            return {"success": False, "error": f"Cookie verification failed: {exc}"}

        jar_cookies = session.cookie_jar.filter_cookies(sp_url)
        if not jar_cookies or "socpublic-session" not in jar_cookies:
            return {"success": False, "error": "Authenticated socpublic-session cookie missing after login"}
        cookie_str = "; ".join(f"{k}={m.value}" for k, m in jar_cookies.items())
        return {"success": True, "cookie": cookie_str}


async def _execute_login_proxy(user: str, pwd: str) -> tuple[int, dict]:
    global active_jobs, last_solve_at
    if not user or not pwd:
        return 400, {
            "success": False,
            "error": "Missing proxy username or password (pass via POST JSON body or set SP_USERNAME_PROXY/SP_PASSWORD_PROXY)",
        }

    active_jobs += 1
    try:
        last_solve_at = time.time()
        try:
            solve_result = await run_in_threadpool(
                _solve_with_lock, config.SOCPUBLIC_SITEKEY, config.SOCPUBLIC_PAGEURL
            )
        except SolveBusy:
            return 429, {"success": False, "error": "Solver busy, try again later"}

        if not solve_result.get("success") or not solve_result.get("token"):
            return 503, {
                "success": False,
                "error": "Failed to obtain Turnstile token",
                "solve_result": solve_result,
            }

        token = solve_result["token"]
        logger.info("Turnstile token acquired. Submitting proxy login...")

        login_result = await _submit_socpublic_login(user, pwd, token)
        last_solve_at = time.time()
        if not login_result.get("success"):
            return 502, login_result

        cookie_str = login_result["cookie"]
        saved_to_db = False
        if config.MONGO_URI:
            try:
                db = _get_mongo_db()
                now_utc = datetime.now(timezone.utc)
                db["session_cookies"].update_one(
                    {"_id": "proxy"},
                    {
                        "$set": {
                            "cookie": cookie_str,
                            "updated_at": now_utc,
                            "is_expired": False,
                            "source": "solver_loginProxy",
                        }
                    },
                    upsert=True,
                )
                db["bot_data"].update_one(
                    {"_id": "settings"},
                    {"$set": {"reboot_count_proxy": 0, "updated_at": now_utc}},
                    upsert=True,
                )
                saved_to_db = True
                logger.info("Saved proxy cookie to MongoDB (session_cookies._id='proxy').")
            except Exception as db_exc:
                logger.warning("Failed to save proxy cookie to MongoDB: %s", db_exc)

        return 200, {
            "success": True,
            "cookie": cookie_str,
            "saved_to_db": saved_to_db,
            "solve_elapsed_s": solve_result.get("elapsed_s"),
        }
    finally:
        active_jobs = max(0, active_jobs - 1)


@app.post("/loginProxy")
async def login_proxy(request: Request, _=Depends(check_api_key)):
    """Solve Turnstile and log into Socpublic via proxy, saving cookie to DB."""
    user = None
    pwd = None
    try:
        body_json = await request.json()
        if isinstance(body_json, dict):
            user = body_json.get("username")
            pwd = body_json.get("password")
    except Exception:
        pass

    if not user:
        user = config.SP_USERNAME_PROXY
    if not pwd:
        pwd = config.SP_PASSWORD_PROXY

    status_code, body = await _execute_login_proxy(user, pwd)
    if status_code == 400:
        raise HTTPException(status_code=400, detail=body.get("error"))
    return JSONResponse(status_code=status_code, content=body)


async def _trigger_clean_exit(reason: str = "idle"):
    global is_shutting_down
    if is_shutting_down:
        return
    is_shutting_down = True
    logger.info("Initiating graceful auto-shutdown (reason: %s)...", reason)
    if config.MONGO_URI:
        try:
            await asyncio.to_thread(_mark_offline)
            logger.info("Marked solver offline in MongoDB.")
        except Exception as exc:
            logger.warning("Failed to mark offline in MongoDB: %s", exc)
    try:
        await run_in_threadpool(close_browser)
    except Exception:
        pass
    logger.info("Auto-shutdown complete. Exiting runner process cleanly.")
    os._exit(0)


async def auto_shutdown_loop():
    """Monitor runner activity and terminate when idle to save minutes and remain TOS-compliant."""
    if not config.AUTO_SHUTDOWN_ENABLED:
        logger.info("Auto-shutdown is disabled by configuration.")
        return
    logger.info(
        "Auto-shutdown monitor active: initial timeout=%ss, post-solve idle=%ss",
        config.AUTO_SHUTDOWN_INITIAL_TIMEOUT,
        config.AUTO_SHUTDOWN_IDLE_TIMEOUT,
    )
    while not is_shutting_down:
        await asyncio.sleep(10)
        if is_shutting_down:
            break
        if active_jobs > 0 or solve_lock.locked():
            continue

        now = time.time()
        # Case 1: Runner started, but no requests arrived within initial timeout
        if total_solves == 0 and last_solve_at == 0 and (now - service_started_at > config.AUTO_SHUTDOWN_INITIAL_TIMEOUT):
            await _trigger_clean_exit("initial_timeout_no_solves")
            break

        # Case 2: Solved or warmed up at least once, and idle for post-solve timeout
        if (total_solves > 0 or last_solve_at > 0) and last_solve_at > 0 and (now - last_solve_at > config.AUTO_SHUTDOWN_IDLE_TIMEOUT):
            await _trigger_clean_exit("post_solve_idle")
            break


@app.post("/shutdown")
async def shutdown_endpoint(_=Depends(check_api_key)):
    """Explicitly trigger shutdown of solver runner."""
    async def _do():
        await asyncio.sleep(1)
        await _trigger_clean_exit("explicit_shutdown_api")
    t = asyncio.create_task(_do())
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)
    return {"status": "shutting_down"}


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info(
        "Solver service starting (version=%s, network_mode=%s)",
        config.VERSION,
        config.NETWORK_MODE,
    )
    if not config.SOLVER_API_KEY:
        logger.warning(
            "SOLVER_API_KEY is not set - remote requests rejected with 503 (local loopback allowed)"
        )
    bg_coros = [
        browser_idle_monitor(),
        heartbeat_loop(),
        db_queue_worker(),
        auto_shutdown_loop(),
    ]
    for coro in bg_coros:
        task = asyncio.create_task(coro)
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)
    try:
        yield
    finally:
        logger.info("Solver service shutting down")
        for task in list(_BG_TASKS):
            task.cancel()
        try:
            await run_in_threadpool(close_browser)
        except Exception:
            pass
        if config.MONGO_URI:
            try:
                await asyncio.to_thread(_mark_offline)
            except Exception:
                pass


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=config.PORT)
