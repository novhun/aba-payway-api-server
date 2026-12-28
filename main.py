import sys
import os
import re
import sqlite3
import urllib.parse
import asyncio
import ipaddress
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
import httpx
from sqlalchemy import text

from model.database import engine, Base, async_session
from model.order import OrderTracking
from model.merchant import Merchant
from model.setting import Setting
from model.api_key import ApiKey
from model.api_log import ApiLog
from model.banned_ip import BannedIp
from model.admin_user import AdminUser
from router.system import router as system_router
from router.payment import router as payment_router
from router.admin import router as admin_router
from service.playwright_worker import init_browser, close_browser
from service.fast_cache import (
    is_ip_banned,
    get_api_key_name,
    get_cached_ip_country,
    set_cached_ip_country,
    get_security_policy,
)

# Shared HTTP client for IP geolocation lookups
_geo_client: Optional[httpx.AsyncClient] = None

_SKIP_LOG_PREFIXES = (
    "/assets",
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/manifest.webmanifest",
    "/manifest.json",
    "/sw.js",
    "/health",
    "/status",
    "/api/v1/admin/live-status",
    "/api/v1/admin/analytics",
)

def _is_private_ip(ip: str) -> bool:
    if ip in ("127.0.0.1", "::1", "Localhost", "localhost", "Unknown"):
        return True
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_private or addr.is_loopback or addr.is_reserved
    except ValueError:
        return True

async def log_request(path: str, method: str, ip: str, token_name: str = None):
    country = "Local" if _is_private_ip(ip) else (get_cached_ip_country(ip) or "Unknown")
    if not _is_private_ip(ip) and country == "Unknown" and _geo_client is not None:
        try:
            res = await _geo_client.get(f"http://ip-api.com/json/{ip}?fields=status,country", timeout=1.5)
            if res.status_code == 200:
                data = res.json()
                if data.get("status") == "success":
                    country = data.get("country", "Unknown")
                    set_cached_ip_country(ip, country)
                else:
                    set_cached_ip_country(ip, "Unknown")
        except Exception:
            pass

    try:
        async with async_session() as db:
            db.add(ApiLog(endpoint=path, method=method, ip_address=ip, country=country, token_name=token_name))
            await db.commit()
    except Exception:
        pass

_SENSITIVE_PATH_RE = re.compile(
    r"(?i)(?:^|/)\.(?:env|git|htaccess|htpasswd|svn|hg)(?:[/.]|$)"
    r"|\.(?:db|sqlite|sqlite3|db-wal|db-shm|sql|bak|py|pyc|sh|ini|log)$"
    r"|(?:^|/)(?:wp-login\.php|wp-admin|xmlrpc\.php|phpmyadmin)(?:/|$)"
    r"|\.\."
)
_SQLI_PROBE_RE = re.compile(
    r"(?i)(?:\bunion\b[\s/*+]+\bselect\b"
    r"|\bselect\b[\s/*+]+.+\bfrom\b[\s/*+]+(?:information_schema|sqlite_master|pg_catalog|mysql\.)"
    r"|\bdrop\b[\s/*+]+(?:table|database)\b"
    r"|\b(?:sleep|benchmark|pg_sleep)\s*\("
    r"|\bxp_cmdshell\b"
    r"|\bor\b\s+['\"]?\d+['\"]?\s*=\s*['\"]?\d+"
    r"|;\s*--)"
)


def _is_blocked_probe(raw_path: str, raw_query: str) -> Optional[str]:
    decoded_path = urllib.parse.unquote(raw_path or "")
    decoded_query = urllib.parse.unquote(raw_query or "")
    if _SENSITIVE_PATH_RE.search(decoded_path):
        return "Access to sensitive file or path is blocked."
    if _SQLI_PROBE_RE.search(decoded_path) or _SQLI_PROBE_RE.search(decoded_query):
        return "Suspicious query pattern blocked."
    return None


class APILoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        ip = request.client.host if request.client else "Unknown"

        # Ultra-fast in-memory banned IP check
        if ip != "Unknown" and await is_ip_banned(ip):
            return JSONResponse(status_code=403, content={"detail": "Your IP has been banned."})

        # Enforce configurable HTTP method allowlist + .env/SQLi probe shield
        policy = await get_security_policy()
        path = request.url.path
        if policy.get("sec_block_sensitive"):
            reason = _is_blocked_probe(path, request.url.query)
            if reason:
                return JSONResponse(status_code=403, content={"detail": reason})
        if policy.get("sec_block_methods") and request.method.upper() not in policy.get("sec_allowed_methods", ()):
            return JSONResponse(
                status_code=405,
                content={"detail": f"HTTP method '{request.method.upper()}' is not allowed."},
                headers={"Allow": ", ".join(policy.get("sec_allowed_methods", ()))},
            )

        response = await call_next(request)

        # Apply configurable security headers
        if policy.get("sec_headers_enabled"):
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            response.headers.setdefault("X-XSS-Protection", "1; mode=block")
            # Keep checkout QR iframe embeddable on merchant sites
            if not path.startswith("/api/v1/payment/qr-code/verify/"):
                response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if policy.get("sec_hsts_enabled"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if policy.get("sec_hide_server") and "server" in response.headers:
            del response.headers["server"]

        if not path.startswith(_SKIP_LOG_PREFIXES):
            api_key = request.headers.get("x-api-key")
            token_name = await get_api_key_name(api_key) if api_key else None
            asyncio.create_task(log_request(path, request.method, ip, token_name))

        return response

_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_status ON order_tracking (status)",
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_updated_at ON order_tracking (updated_at)",
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_status_updated ON order_tracking (status, updated_at)",
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_merchant_name ON order_tracking (merchant_name)",
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_code_merchant ON order_tracking (code_merchant)",
    "CREATE INDEX IF NOT EXISTS ix_order_tracking_tran_id ON order_tracking (tran_id)",
    "CREATE INDEX IF NOT EXISTS ix_api_log_created_at ON api_log (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_api_log_method ON api_log (method)",
    "CREATE INDEX IF NOT EXISTS ix_api_log_country ON api_log (country)",
    "CREATE INDEX IF NOT EXISTS ix_api_log_ip_address ON api_log (ip_address)",
    "CREATE INDEX IF NOT EXISTS ix_api_log_token_name ON api_log (token_name)",
    "CREATE INDEX IF NOT EXISTS ix_merchant_status ON merchant (status)",
    "CREATE INDEX IF NOT EXISTS ix_merchant_created_at ON merchant (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_api_key_status ON api_key (status)",
    "CREATE INDEX IF NOT EXISTS ix_api_key_created_at ON api_key (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_admin_user_username ON admin_user (username)",
    "CREATE INDEX IF NOT EXISTS ix_admin_user_status ON admin_user (status)",
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _geo_client
    _geo_client = httpx.AsyncClient(timeout=2.0)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    migrations = (
        "ALTER TABLE merchant ADD COLUMN telegram_chat_id VARCHAR(255) DEFAULT ''",
        "ALTER TABLE order_tracking DROP COLUMN IF EXISTS qr_base64",
        "ALTER TABLE merchant ADD COLUMN webhook_url TEXT",
        "ALTER TABLE merchant ADD COLUMN timezone VARCHAR(64) DEFAULT ''",
        "ALTER TABLE order_tracking ADD COLUMN callback_url TEXT",
        "ALTER TABLE order_tracking ADD COLUMN webhook_status VARCHAR(32) DEFAULT 'PENDING'",
        "ALTER TABLE admin_user ADD COLUMN assigned_merchants TEXT",
        "ALTER TABLE admin_user ADD COLUMN assigned_api_keys TEXT",
        "ALTER TABLE admin_user ADD COLUMN is_weak_password INTEGER DEFAULT 0",
        "ALTER TABLE admin_user ADD COLUMN totp_secret VARCHAR(128) DEFAULT ''",
        "ALTER TABLE admin_user ADD COLUMN totp_enabled INTEGER DEFAULT 0",
        "ALTER TABLE api_key ADD COLUMN allowed_merchants TEXT",
        "ALTER TABLE api_key ADD COLUMN owner_username VARCHAR(100) DEFAULT ''",
    )
    # Run each migration and index in its own transaction so an already-existing
    # column never aborts the PostgreSQL/Supabase transaction.
    for stmt in migrations:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(stmt))
        except Exception:
            pass
    for idx_stmt in _INDEX_STATEMENTS:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(idx_stmt))
        except Exception:
            pass

    print("LOG: [Database] Storage tables & performance indexes verified clean.")
    from service.admin_auth import seed_default_admin_if_empty
    await seed_default_admin_if_empty()
    from service.fast_cache import get_admin_login_path
    _lp = await get_admin_login_path()
    print(f"LOG: [Auth] Active Admin UI login path: {_lp if _lp else '/login (default)'}")
    await init_browser()
    from service.telegram_service import start_telegram_poller
    poller_task = asyncio.create_task(start_telegram_poller())
    yield
    if poller_task:
        poller_task.cancel()
    await close_browser()
    if _geo_client:
        await _geo_client.aclose()

cors_origins = ["*"]
try:
    if os.path.exists("aba_automation.db"):
        conn = sqlite3.connect("aba_automation.db")
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM setting WHERE key='cors_origins'")
        row = cursor.fetchone()
        if row and row[0] and row[0] != "*":
            cors_origins = [o.strip() for o in row[0].split('\n') if o.strip()]
        conn.close()
except Exception:
    pass

OPENAPI_TAGS = [
    {"name": "Payments", "description": "Create, verify, and render KHQR payment invoices (X-API-Key auth)."},
    {"name": "System", "description": "Health and operational status checks."},
    {"name": "Admin — Auth & Security", "description": "Login with optional 2FA, password strength, and TOTP 2FA setup."},
    {"name": "Admin — Dashboard", "description": "Bootstrap, dashboard KPIs, live status, ledger, and scoped data."},
    {"name": "Admin — Merchants", "description": "Create and update merchants and payment links."},
    {"name": "Admin — API Keys", "description": "Manage API keys (SUPERADMIN only)."},
    {"name": "Admin — Users", "description": "Manage admin accounts, passwords, and assignments (SUPERADMIN only)."},
    {"name": "Admin — Analytics & Security", "description": "API traffic logs and banned IPs (SUPERADMIN only)."},
    {"name": "Admin — Settings & Integrations", "description": "CORS, Telegram bot, and webhook testing (SUPERADMIN only)."},
    {"name": "Admin — Updates", "description": "Version info, update checks, and 1-click updates (SUPERADMIN only)."},
]

app = FastAPI(
    title="KHQR PAY API",
    description="KHQR PAY Web-Automation Engine — grouped & cleaned API documentation.",
    version="2.0.0",
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)

# Compress HTML, JSON, JS, and CSS responses for instant page loads
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(APILoggingMiddleware)

app.mount("/assets", StaticFiles(directory="static/assets"), name="assets")

app.include_router(system_router)
app.include_router(payment_router)
app.include_router(admin_router)

if __name__ == "__main__":
    import uvicorn
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    uvicorn.run(app, host="0.0.0.0", port=8001)
