# Solver-Service

Self-hosted Cloudflare Turnstile solver and Socpublic proxy login service. Runs SeleniumBase UC (`uc=True`) through the same Xray/VLESS VPN as the scanners and serves both HTTP endpoints and a MongoDB RPC worker (`solver_requests`) on demand.

## Architecture & Lifecycle

- **On-Demand Processes**: Xray starts on the first solve/login request and stops after `XRAY_IDLE_TIMEOUT` seconds idle (synchronized by `_lock`); the browser restarts after `BROWSER_MAX_SOLVES` solves or stops after `BROWSER_IDLE_TIMEOUT` seconds idle.
- **Targeted Turnstile Clicking**: Wraps only `#__cf_turnstile_solver` (without hijacking `.cf-turnstile`) and targets `#__cf_turnstile_solver iframe` when clicking Turnstile widgets.
- **Dual Transport**: Supports direct HTTP API calls (local, Docker, or Cloudflare Quick Tunnel) **and** serverless MongoDB RPC (`solver_status._id='active'` with `db_queue: true` + `solver_requests` claimed atomically).
- **Security Hardening**:
  - Reads `SOLVER_API_KEY` (falling back to `SOLVER_SERVICE_API_KEY`); fails closed for non-loopback requests when no API key is configured, using UTF-8 constant-time comparison (`secrets.compare_digest`).
  - Validates Turnstile `sitekey` format and blocks SSRF/non-public IP targets on `/solve`.
  - `.dockerignore` excludes `.env*`, `.git`, `.venv`, `__pycache__`, logs, and downloaded driver artifacts from container builds.

## API Endpoints

| Method & Path | Auth | Purpose |
|---|---|---|
| `GET /` | Public | Basic liveness probe (`status`, `browser_alive`, `total_solves`) |
| `GET /health` | `X-API-Key` | Xray/browser status, active jobs, idle timers |
| `GET /getSocpublicToken` | `X-API-Key` | Acquire Turnstile token for `socpublic.com/auth/login` |
| `GET /getToken` | `X-API-Key` | Legacy target token solve |
| `GET /solve?sitekey=&pageurl=` | `X-API-Key` | Generic Turnstile token solve (SSRF & sitekey validated) |
| `GET /warmup` | `X-API-Key` | Pre-start Xray + Chromium UC browser |
| `POST /loginProxy` | `X-API-Key` | Solve Turnstile, log into Socpublic via proxy, strictly verify `/account/tasks` Inertia payload (no 409/CF/auth redirects), save valid cookie to `session_cookies._id='proxy'`, and reset `bot_data._id='settings'` `reboot_count_proxy` |
| `POST /shutdown` | `X-API-Key` | Gracefully close browser, stop Xray, mark solver offline, and exit |

## Local & Docker Setup

```bash
cd Solver-Service
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env
```

```bash
python test_xray.py      # Test Xray tunnel connectivity
python local_test.py     # Test standalone Turnstile solve
python main.py           # Start FastAPI + MongoDB RPC worker
python test_api.py --url http://127.0.0.1:8080 --key <your-key> --solve
```

> On Linux / Docker, the image (`python:3.13-bookworm`) installs `xvfb`, system deps, `python-xlib`, `pymongo[srv]`, pre-downloads `sbase get chromium`, `chromedriver`, and `uc_driver`, and bundles Xray (`TARGETARCH` aware).

## Key Environment Variables

| Variable | Default | Description |
|---|---|---|
| `SOLVER_API_KEY` / `SOLVER_SERVICE_API_KEY` | empty | Shared API key (`X-API-Key` header; remote requests fail closed if unset) |
| `SOLVER_NETWORK_MODE` | `auto` | `xray`, `proxy`, or `direct` |
| `XRAY_VLESS_CONFIG` / `XRAY_SUBSCRIPTION_URL` | empty | VLESS tunnel config or subscription URL |
| `PROXY_URL` | empty | Optional HTTP/SOCKS proxy fallback |
| `MONGO_URI` | empty | Enables `solver_status` heartbeat & `solver_requests` DB-RPC worker |
| `SP_USERNAME_PROXY`, `SP_PASSWORD_PROXY` | empty | Socpublic proxy account credentials for `POST /loginProxy` |
| `XRAY_IDLE_TIMEOUT`, `BROWSER_IDLE_TIMEOUT`, `BROWSER_MAX_SOLVES` | `600` / `900` / `250` | Resource lifecycle limits |
| `SOLVER_MAX_RETRIES`, `SOLVER_MAX_WAIT`, `AUTO_SHUTDOWN_ENABLED` | `2` / `180` / env | Retry, lock wait (`s`), and auto-shutdown behavior |
| `PORT` | `8080` | Uvicorn port |

## GitHub Actions Workflows

- Repo workflow: `Solver-Service/.github/workflows/solver.yml` (and monorepo workflow `.github/workflows/solver-service.yml`), with `cancel-in-progress: false` so concurrent bot solve dispatches don't abort active runs, and diagnostics artifact upload placed after the solver wait step.
- Configure GitHub secrets: `SOLVER_API_KEY`, `XRAY_VLESS_CONFIG`, `MONGO_URI` (plus optional `PROXY_URL`, `SP_USERNAME_PROXY`, `SP_PASSWORD_PROXY`).
