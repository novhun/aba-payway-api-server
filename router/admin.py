import asyncio
import os
import re
import secrets
import socket
import sys
import time
from datetime import datetime, timedelta
from typing import Optional

import httpx
import psutil
import base64
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from sqlalchemy import Float, case, cast, delete, desc, false, func, or_, select

from model.api_key import ApiKey
from model.api_log import ApiLog
from model.admin_user import AdminUser
from model.banned_ip import BannedIp
from model.database import ADMIN_PASSWORD, ADMIN_USERNAME, async_session
from model.merchant import Merchant
from model.order import OrderTracking
from model.setting import Setting
from service.admin_auth import (
    create_session_token,
    evaluate_password_strength,
    generate_totp_secret,
    get_allowed_api_key_ids,
    get_allowed_merchant_codes,
    get_totp_uri,
    hash_password,
    invalidate_admin_cache,
    is_restricted_admin,
    parse_assigned_merchants,
    serialize_assigned_merchants,
    verify_admin_user,
    verify_password,
    verify_session_token,
    verify_totp_code,
)
from service.fast_cache import (
    get_admin_login_path,
    get_cached_dropdown,
    get_security_policy,
    invalidate_admin_login_path,
    invalidate_api_keys,
    invalidate_banned_ips,
    invalidate_dropdown,
    invalidate_security_policy,
    parse_allowed_methods,
    set_cached_dropdown,
)
from service.playwright_worker import get_browser_stats
from service.telegram_service import (
    fetch_telegram_recent_chats,
    send_test_telegram_message,
)

# Prime psutil non-blocking CPU measurement once at import time
try:
    psutil.cpu_percent(interval=None)
except Exception:
    pass

_metrics_cache: Optional[dict] = None
_metrics_cache_at: float = 0.0
_METRICS_TTL = 1.5  # seconds


def _get_db_size_bytes() -> int:
    try:
        if os.path.exists("aba_automation.db"):
            size = os.path.getsize("aba_automation.db")
            wal = "aba_automation.db-wal"
            if os.path.exists(wal):
                size += os.path.getsize(wal)
            return size
    except Exception:
        pass
    return 0


def get_system_metrics(force: bool = False) -> dict:
    """Calculates live host and process metrics without blocking the event loop."""
    global _metrics_cache, _metrics_cache_at
    now = time.monotonic()
    if not force and _metrics_cache is not None and (now - _metrics_cache_at) < _METRICS_TTL:
        return _metrics_cache

    try:
        # Non-blocking CPU reading since last call
        cpu_percent = round(psutil.cpu_percent(interval=None), 1)
        cpu_count = psutil.cpu_count(logical=True) or 1
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage(os.getcwd())
        proc = psutil.Process()
        proc_mem_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
        browser_info = get_browser_stats()

        result = {
            "cpu": {"percent": cpu_percent, "cores": cpu_count},
            "ram": {
                "total_gb": round(mem.total / (1024 ** 3), 2),
                "used_gb": round(mem.used / (1024 ** 3), 2),
                "free_gb": round(mem.available / (1024 ** 3), 2),
                "percent": mem.percent,
            },
            "storage": {
                "total_gb": round(disk.total / (1024 ** 3), 2),
                "used_gb": round(disk.used / (1024 ** 3), 2),
                "free_gb": round(disk.free / (1024 ** 3), 2),
                "percent": disk.percent,
            },
            "process": {"memory_mb": proc_mem_mb},
            "browser": browser_info,
        }
        _metrics_cache = result
        _metrics_cache_at = now
        return result
    except Exception as e:
        return {
            "error": str(e),
            "cpu": {"percent": 0, "cores": 1},
            "ram": {"total_gb": 0, "used_gb": 0, "free_gb": 0, "percent": 0},
            "storage": {"total_gb": 0, "used_gb": 0, "free_gb": 0, "percent": 0},
            "process": {"memory_mb": 0},
            "browser": {"is_running": False, "active_contexts": 0},
        }


def _safe_float(val) -> float:
    try:
        return float(val) if val not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _order_row_to_dict(row, include_extras: bool = False) -> dict:
    item = {
        "id": row.id,
        "code_merchant": row.code_merchant,
        "amount": row.amount,
        "currency": row.currency,
        "merchant_name": row.merchant_name,
        "status": row.status,
        "tran_id": row.tran_id,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if include_extras:
        item["receipt_link"] = row.receipt_link
        item["callback_url"] = row.callback_url or ""
        item["webhook_status"] = row.webhook_status or "NONE"
    return item


def _merchant_to_dict(m) -> dict:
    return {
        "code_merchant": m.code_merchant,
        "name": m.name,
        "description": m.description,
        "merchant_logo_url": m.merchant_logo_url,
        "payment_link_khr": m.payment_link_khr,
        "payment_link_usd": m.payment_link_usd,
        "telegram_chat_id": m.telegram_chat_id or "",
        "webhook_url": getattr(m, "webhook_url", "") or "",
        "timezone": getattr(m, "timezone", "") or "",
        "status": m.status,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _api_key_to_dict(k) -> dict:
    return {
        "id": k.id,
        "key_value": k.key_value,
        "name": k.name,
        "description": k.description,
        "allowed_merchants": parse_assigned_merchants(getattr(k, "allowed_merchants", "")),
        "owner_username": getattr(k, "owner_username", "") or "",
        "status": k.status,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }


def _api_key_visibility_filter(allowed_keys: Optional[list], username: str):
    """SUPERADMIN (allowed_keys=None) sees all. ADMIN sees assigned keys + keys they created."""
    if allowed_keys is None:
        return None
    if allowed_keys:
        return or_(ApiKey.id.in_(allowed_keys), ApiKey.owner_username == username)
    return ApiKey.owner_username == username


async def _fetch_order_summary(db, filters=None) -> dict:
    """Fast single-query SQL aggregation for order counts and revenue."""
    try:
        amount_num = cast(OrderTracking.amount, Float)
        stmt = select(
            func.count(OrderTracking.id).label("total"),
            func.coalesce(func.sum(case((OrderTracking.status == "SUCCESS", 1), else_=0)), 0).label("success"),
            func.coalesce(func.sum(case((OrderTracking.status == "PENDING", 1), else_=0)), 0).label("pending"),
            func.coalesce(func.sum(case((OrderTracking.status == "FAILED", 1), else_=0)), 0).label("failed"),
            func.coalesce(func.sum(case((OrderTracking.status == "EXPIRED", 1), else_=0)), 0).label("expired"),
            func.coalesce(
                func.sum(case(((OrderTracking.status == "SUCCESS") & (OrderTracking.currency == "USD"), amount_num), else_=0.0)),
                0.0,
            ).label("revenue_usd"),
            func.coalesce(
                func.sum(case(((OrderTracking.status == "SUCCESS") & (OrderTracking.currency == "KHR"), amount_num), else_=0.0)),
                0.0,
            ).label("revenue_khr"),
        )
        if filters:
            stmt = stmt.where(*filters)
        row = (await db.execute(stmt)).one()
        return {
            "total": int(row.total or 0),
            "success": int(row.success or 0),
            "pending": int(row.pending or 0),
            "failed": int(row.failed or 0),
            "expired": int(row.expired or 0),
            "revenue_usd": round(float(row.revenue_usd or 0.0), 2),
            "revenue_khr": round(float(row.revenue_khr or 0.0), 2),
        }
    except Exception:
        # Dialect-safe fallback if a row contains a non-numeric amount string
        stmt = select(OrderTracking.status, OrderTracking.amount, OrderTracking.currency)
        if filters:
            stmt = stmt.where(*filters)
        rows = (await db.execute(stmt)).all()
        summary = {
            "total": len(rows),
            "success": 0,
            "pending": 0,
            "failed": 0,
            "expired": 0,
            "revenue_usd": 0.0,
            "revenue_khr": 0.0,
        }
        for st, amt, cur in rows:
            if st == "SUCCESS":
                summary["success"] += 1
                v = _safe_float(amt)
                if cur == "USD":
                    summary["revenue_usd"] += v
                elif cur == "KHR":
                    summary["revenue_khr"] += v
            elif st == "PENDING":
                summary["pending"] += 1
            elif st == "FAILED":
                summary["failed"] += 1
            elif st == "EXPIRED":
                summary["expired"] += 1
        summary["revenue_usd"] = round(summary["revenue_usd"], 2)
        summary["revenue_khr"] = round(summary["revenue_khr"], 2)
        return summary


def _in_or_false(column, values: list):
    """Returns column.in_(values) when non-empty, else SQL false() so empty assignments reveal 0 rows."""
    return column.in_(values) if values else false()


async def _fetch_recent_tasks(db, limit: int = 20, allowed_codes: Optional[list] = None) -> list:
    # Exclude heavy khqr_data column
    stmt = select(
        OrderTracking.id,
        OrderTracking.code_merchant,
        OrderTracking.amount,
        OrderTracking.currency,
        OrderTracking.merchant_name,
        OrderTracking.status,
        OrderTracking.tran_id,
        OrderTracking.receipt_link,
        OrderTracking.callback_url,
        OrderTracking.webhook_status,
        OrderTracking.updated_at,
    )
    if allowed_codes is not None:
        if not allowed_codes:
            return []
        stmt = stmt.where(OrderTracking.code_merchant.in_(allowed_codes))
    stmt = stmt.order_by(desc(OrderTracking.id)).limit(limit)
    rows = (await db.execute(stmt)).all()
    return [_order_row_to_dict(r, include_extras=True) for r in rows]


async def _build_dashboard_payload(
    db,
    allowed_codes: Optional[list] = None,
    allowed_key_ids: Optional[list] = None,
    username: str = "",
) -> dict:
    order_filters = [_in_or_false(OrderTracking.code_merchant, allowed_codes)] if allowed_codes is not None else None
    summary = await _fetch_order_summary(db, filters=order_filters)

    merch_stmt = select(func.count(Merchant.code_merchant)).where(Merchant.status == "ACTIVE")
    if allowed_codes is not None:
        merch_stmt = merch_stmt.where(_in_or_false(Merchant.code_merchant, allowed_codes))
    active_merchants = (await db.execute(merch_stmt)).scalar() or 0

    key_stmt = select(func.count(ApiKey.id)).where(ApiKey.status == "ACTIVE")
    k_filter = _api_key_visibility_filter(allowed_key_ids, username)
    if k_filter is not None:
        key_stmt = key_stmt.where(k_filter)
    active_api_keys = (await db.execute(key_stmt)).scalar() or 0

    # 7-day trend (only 4 light columns within indexed updated_at window)
    now_dt = datetime.now()
    seven_days_ago = now_dt - timedelta(days=6)
    seven_days_start = datetime(seven_days_ago.year, seven_days_ago.month, seven_days_ago.day)

    trend_data = {}
    for i in range(6, -1, -1):
        d = (now_dt - timedelta(days=i)).strftime("%Y-%m-%d")
        trend_data[d] = {"date": d, "total": 0, "success": 0, "amount_usd": 0.0, "amount_khr": 0.0}

    trend_stmt = select(
        OrderTracking.updated_at,
        OrderTracking.status,
        OrderTracking.amount,
        OrderTracking.currency,
    ).where(OrderTracking.updated_at >= seven_days_start)
    if allowed_codes is not None:
        trend_stmt = trend_stmt.where(_in_or_false(OrderTracking.code_merchant, allowed_codes))
    recent_orders = (await db.execute(trend_stmt)).all()

    for updated_at, st, amt, cur in recent_orders:
        if not updated_at:
            continue
        d = updated_at.strftime("%Y-%m-%d")
        bucket = trend_data.get(d)
        if bucket is None:
            continue
        bucket["total"] += 1
        if st == "SUCCESS":
            bucket["success"] += 1
            v = _safe_float(amt)
            if cur == "USD":
                bucket["amount_usd"] += v
            elif cur == "KHR":
                bucket["amount_khr"] += v

    for bucket in trend_data.values():
        bucket["amount_usd"] = round(bucket["amount_usd"], 2)
        bucket["amount_khr"] = round(bucket["amount_khr"], 2)

    recent_tasks = await _fetch_recent_tasks(db, limit=20, allowed_codes=allowed_codes)
    sys_metrics = get_system_metrics()

    return {
        "total_orders": summary["total"],
        "success_orders": summary["success"],
        "pending_orders": summary["pending"],
        "failed_orders": summary["failed"],
        "expired_orders": summary["expired"],
        "active_merchants": int(active_merchants),
        "active_api_keys": int(active_api_keys),
        "total_revenue_usd": summary["revenue_usd"],
        "total_revenue_khr": summary["revenue_khr"],
        "db_size_bytes": _get_db_size_bytes(),
        "trend": list(trend_data.values()),
        "system_metrics": sys_metrics,
        "recent_tasks": recent_tasks,
    }


async def _fetch_settings_payload(db) -> dict:
    settings_rows = (await db.execute(select(Setting))).scalars().all()
    settings_map = {s.key: s.value for s in settings_rows}
    return {
        "cors_origins": settings_map.get("cors_origins", "*"),
        "telegram_bot_token": settings_map.get("telegram_bot_token", ""),
        "telegram_chat_id": settings_map.get("telegram_chat_id", ""),
        "telegram_enabled": settings_map.get("telegram_enabled", "false").lower() == "true",
        "telegram_notify_success": settings_map.get("telegram_notify_success", "true").lower() == "true",
        "telegram_notify_create": settings_map.get("telegram_notify_create", "false").lower() == "true",
        "custom_domain": settings_map.get("custom_domain", ""),
        "server_ip": settings_map.get("server_ip", ""),
        "domain_ssl": settings_map.get("domain_ssl", "true").lower() == "true",
        "system_timezone": settings_map.get("system_timezone", "Asia/Phnom_Penh") or "Asia/Phnom_Penh",
        "db_size_bytes": _get_db_size_bytes(),
    }


class ApiKeyCreateRequest(BaseModel):
    name: str
    description: str = ""
    allowed_merchants: Optional[list] = None


class ApiKeyUpdateRequest(BaseModel):
    name: str
    description: str = ""
    allowed_merchants: Optional[list] = None
    status: str


class MerchantCreateRequest(BaseModel):
    code_merchant: str
    name: str
    description: str = ""
    merchant_logo_url: str = ""
    payment_link_khr: str
    payment_link_usd: str
    telegram_chat_id: Optional[str] = ""
    webhook_url: Optional[str] = ""
    timezone: Optional[str] = ""
    status: str = "ACTIVE"


class MerchantUpdateRequest(BaseModel):
    name: str
    description: str = ""
    merchant_logo_url: str = ""
    payment_link_khr: str
    payment_link_usd: str
    telegram_chat_id: Optional[str] = ""
    webhook_url: Optional[str] = ""
    timezone: Optional[str] = ""
    status: str


class BanIpRequest(BaseModel):
    ip_address: str
    reason: str = ""


class SettingsUpdateRequest(BaseModel):
    cors_origins: Optional[str] = "*"
    telegram_bot_token: Optional[str] = ""
    telegram_chat_id: Optional[str] = ""
    telegram_enabled: Optional[bool] = False
    telegram_notify_success: Optional[bool] = True
    telegram_notify_create: Optional[bool] = False
    custom_domain: Optional[str] = None
    server_ip: Optional[str] = None
    domain_ssl: Optional[bool] = None
    system_timezone: Optional[str] = None


class DomainCheckRequest(BaseModel):
    domain: str
    server_ip: Optional[str] = ""


class DomainSaveRequest(BaseModel):
    custom_domain: str = ""
    server_ip: str = ""
    domain_ssl: bool = True
    add_to_cors: bool = True


class DomainInstallSslRequest(BaseModel):
    domain: str
    email: Optional[str] = ""
    port: Optional[int] = None
    install_ssl: bool = True


class SecurityPolicyUpdateRequest(BaseModel):
    sec_headers_enabled: bool = True
    sec_hsts_enabled: bool = False
    sec_hide_server: bool = True
    sec_block_methods: bool = True
    sec_block_sensitive: bool = True
    sec_allowed_methods: list = ["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"]
    sec_disable_right_click: bool = False
    sec_block_devtools: bool = False


_ssl_lock = asyncio.Lock()


class TelegramGetChatsRequest(BaseModel):
    bot_token: str


class TelegramTestRequest(BaseModel):
    bot_token: str
    chat_id: str


class WebhookTestRequest(BaseModel):
    webhook_url: str


router = APIRouter()
security = HTTPBasic(auto_error=False)


class AdminLoginRequest(BaseModel):
    username: str
    password: str
    otp_code: str = ""


class TwoFactorCodeRequest(BaseModel):
    code: str


class TwoFactorDisableRequest(BaseModel):
    password: str
    code: str = ""


async def get_current_admin_user(request: Request) -> dict:
    auth_header = request.headers.get("authorization") or ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        user = await verify_session_token(token)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session expired or invalid",
            )
        return user

    if auth_header.startswith("Basic "):
        try:
            raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            username, password = raw.split(":", 1)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication header",
            )
        otp_code = (request.headers.get("x-otp-code") or "").strip()
        user = await verify_admin_user(username, password, check_totp=True, otp_code=otp_code)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
            )
        if user.get("_totp_status") == "required":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="2FA code required",
            )
        if user.get("_totp_status") == "invalid":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid 2FA code",
            )
        user.pop("_totp_status", None)
        return user

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
    )


async def get_current_admin(user: dict = Depends(get_current_admin_user)) -> str:
    return user["username"]


def _require_full_access(user: dict):
    if is_restricted_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Restricted admin user cannot perform this action.",
        )


@router.post("/api/v1/admin/login", tags=["Admin — Auth & Security"])
async def admin_login(payload: AdminLoginRequest):
    user = await verify_admin_user(
        payload.username,
        payload.password,
        check_totp=True,
        otp_code=(payload.otp_code or "").strip(),
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    totp_status = user.pop("_totp_status", "ok")
    if totp_status == "required":
        return {"requires_2fa": True, "username": user["username"]}
    if totp_status == "invalid":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid 2FA code. Please try again.",
        )
    token = await create_session_token(user["username"])
    return {
        "requires_2fa": False,
        "token": token,
        "token_type": "bearer",
        "user": {k: v for k, v in user.items() if k != "password_strength"},
        "password_strength": user.get("password_strength"),
    }


@router.get("/api/v1/admin/security/me", tags=["Admin — Auth & Security"])
async def get_my_security(user: dict = Depends(get_current_admin_user)):
    return {
        "username": user["username"],
        "role": user["role"],
        "is_weak_password": bool(user.get("is_weak_password", False)),
        "totp_enabled": bool(user.get("totp_enabled", False)),
    }


@router.post("/api/v1/admin/2fa/setup", tags=["Admin — Auth & Security"])
async def setup_2fa(user: dict = Depends(get_current_admin_user)):
    from service.qr_generator import generate_qr_base64

    uname = user["username"]
    secret = generate_totp_secret()
    uri = get_totp_uri(secret, uname, issuer="KHQR PAY")
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail="Admin user not found.")
        if target.totp_enabled:
            raise HTTPException(status_code=400, detail="2FA is already enabled. Disable it first to reconfigure.")
        target.totp_secret = secret
        await db.commit()
    invalidate_admin_cache()
    qr_b64 = generate_qr_base64(uri)
    return {"secret": secret, "otpauth_uri": uri, "qr_base64": qr_b64}


@router.post("/api/v1/admin/2fa/enable", tags=["Admin — Auth & Security"])
async def enable_2fa(payload: TwoFactorCodeRequest, user: dict = Depends(get_current_admin_user)):
    uname = user["username"]
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target or not target.totp_secret:
            raise HTTPException(status_code=400, detail="Run 2FA setup first.")
        if not verify_totp_code(target.totp_secret, payload.code):
            raise HTTPException(status_code=400, detail="Invalid 6-digit authenticator code.")
        target.totp_enabled = 1
        await db.commit()
    invalidate_admin_cache()
    new_token = await create_session_token(uname)
    return {"ok": True, "totp_enabled": True, "token": new_token, "message": "2FA enabled successfully!"}


@router.post("/api/v1/admin/2fa/disable", tags=["Admin — Auth & Security"])
async def disable_2fa(payload: TwoFactorDisableRequest, user: dict = Depends(get_current_admin_user)):
    uname = user["username"]
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail="Admin user not found.")
        if not verify_password(payload.password, target.password_hash):
            raise HTTPException(status_code=401, detail="Incorrect password.")
        if target.totp_enabled and not verify_totp_code(target.totp_secret or "", payload.code):
            raise HTTPException(status_code=400, detail="Invalid 6-digit authenticator code.")
        target.totp_enabled = 0
        target.totp_secret = ""
        await db.commit()
    invalidate_admin_cache()
    new_token = await create_session_token(uname)
    return {"ok": True, "totp_enabled": False, "token": new_token, "message": "2FA disabled."}


_RESERVED_PATH_PREFIXES = {
    "api", "assets", "docs", "redoc", "openapi.json", "health", "status",
    "sw.js", "manifest.webmanifest", "manifest.json", "favicon.ico", "apple-touch-icon.png",
}


def normalize_login_path(raw: str) -> str:
    """
    Returns "" for default (/ and /login), or a validated multi-segment path like "/a7k9m2/x4q8p1".
    Raises HTTPException(400) if invalid or reserved.
    """
    p = (raw or "").strip().split("?", 1)[0].split("#", 1)[0].strip("/")
    if not p or p.lower() == "login":
        return ""
    segments = [seg for seg in p.split("/") if seg]
    if len(segments) > 4:
        raise HTTPException(status_code=400, detail="Login path supports at most 4 segments (e.g. /sec/portal).")
    if segments[0].lower() in _RESERVED_PATH_PREFIXES:
        raise HTTPException(status_code=400, detail=f"Path prefix '/{segments[0]}' is reserved.")
    for seg in segments:
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", seg):
            raise HTTPException(
                status_code=400,
                detail="Each path segment must be 2–32 chars using letters, numbers, '-' or '_'.",
            )
    return "/" + "/".join(segments)


def generate_random_login_path() -> str:
    seg1 = secrets.token_hex(4)
    seg2 = secrets.token_urlsafe(6).replace("_", "x").replace("-", "z")[:8]
    return f"/p-{seg1}/{seg2}"


def pick_random_free_port(low: int = 10000, high: int = 59999) -> int:
    for _ in range(40):
        candidate = secrets.randbelow(high - low + 1) + low
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("0.0.0.0", candidate))
                return candidate
        except OSError:
            continue
    return 18080


class LoginPathUpdateRequest(BaseModel):
    admin_login_path: str = ""


@router.get("/api/v1/admin/login-path", tags=["Admin — Auth & Security"])
async def get_admin_login_path_setting(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    cur = await get_admin_login_path()
    port = int(os.getenv("PORT", "8000") or 8000)
    return {
        "admin_login_path": cur,
        "display_path": cur if cur else "/login",
        "is_custom": bool(cur),
        "port": port,
        "suggested_random_path": generate_random_login_path(),
    }


@router.put("/api/v1/admin/login-path", tags=["Admin — Auth & Security"])
async def update_admin_login_path_setting(payload: LoginPathUpdateRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    normalized = normalize_login_path(payload.admin_login_path)
    async with async_session() as db:
        row = (await db.execute(select(Setting).where(Setting.key == "admin_login_path"))).scalar_one_or_none()
        if row:
            row.value = normalized
        else:
            db.add(Setting(key="admin_login_path", value=normalized))
        await db.commit()
    invalidate_admin_login_path()
    return {
        "ok": True,
        "admin_login_path": normalized,
        "display_path": normalized if normalized else "/login",
        "is_custom": bool(normalized),
        "message": (
            f"Secure login path updated to {normalized}! Default / and /login are now hidden (404)."
            if normalized
            else "Login path reset to default (/ and /login)."
        ),
    }


@router.post("/api/v1/admin/login-path/random", tags=["Admin — Auth & Security"])
async def generate_admin_login_path_api(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    return {"random_path": generate_random_login_path()}


class PortFirewallRequest(BaseModel):
    port: Optional[int] = None


@router.post("/api/v1/admin/port/random", tags=["Admin — Auth & Security"])
async def generate_random_host_port(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    p = pick_random_free_port()
    return {"port": p, "command": f"sudo khqr port {p}"}


@router.post("/api/v1/admin/port/open-firewall", tags=["Admin — Auth & Security"])
async def open_firewall_port_api(payload: PortFirewallRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    port = int(payload.port or os.getenv("PORT", "8000") or 8000)
    if port < 1 or port > 65535:
        raise HTTPException(status_code=400, detail="Port must be between 1 and 65535.")

    runtime = await _detect_runtime()
    is_linux_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
    if runtime == "docker" or not is_linux_root:
        cmd = f"sudo khqr open-port {port}"
        return {
            "ok": False,
            "requires_host_cmd": True,
            "port": port,
            "command": cmd,
            "message": f"Run '{cmd}' on your VPS host to open TCP {port} in UFW/firewalld/iptables.",
        }

    logs = []
    opened = False
    rc_u, _, _ = await _run_cmd("which", "ufw", timeout=4.0)
    if rc_u == 0:
        await _run_cmd("ufw", "allow", "22/tcp", timeout=5.0)
        await _run_cmd("ufw", "allow", f"{port}/tcp", timeout=5.0)
        await _run_cmd("ufw", "reload", timeout=8.0)
        logs.append(f"UFW opened TCP {port}.")
        opened = True

    rc_f, _, _ = await _run_cmd("which", "firewall-cmd", timeout=4.0)
    if rc_f == 0:
        rc_act, out_act, _ = await _run_cmd("systemctl", "is-active", "firewalld", timeout=3.0)
        if rc_act == 0 and out_act.strip() == "active":
            await _run_cmd("firewall-cmd", "--permanent", f"--add-port={port}/tcp", timeout=8.0)
            await _run_cmd("firewall-cmd", "--reload", timeout=8.0)
            logs.append(f"firewalld opened TCP {port}.")
            opened = True

    if not opened:
        rc_i, _, _ = await _run_cmd("which", "iptables", timeout=4.0)
        if rc_i == 0:
            await _run_cmd("iptables", "-I", "INPUT", "-p", "tcp", "--dport", str(port), "-j", "ACCEPT", timeout=5.0)
            logs.append(f"iptables rule added for TCP {port}.")
            opened = True

    return {
        "ok": opened,
        "port": port,
        "logs": logs,
        "message": f"Port {port}/tcp opened in firewall!" if opened else f"No active firewall tool found. Run: sudo khqr open-port {port}",
    }


@router.api_route("/", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def admin_dashboard_ui():
    custom_path = await get_admin_login_path()
    if custom_path:
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.api_route("/login", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def admin_login_default():
    custom_path = await get_admin_login_path()
    if custom_path:
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.api_route("/favicon.ico", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def favicon_ico():
    return FileResponse(
        "static/assets/icons/favicon.ico",
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.api_route("/apple-touch-icon.png", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def apple_touch_icon():
    return FileResponse(
        "static/assets/icons/apple-touch-icon.png",
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.api_route("/manifest.webmanifest", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def pwa_manifest():
    return FileResponse(
        "static/manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.api_route("/sw.js", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def pwa_service_worker():
    return FileResponse(
        "static/sw.js",
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/",
        },
    )


@router.get("/api/v1/admin/bootstrap", tags=["Admin — Dashboard"])
async def get_admin_bootstrap(user: dict = Depends(get_current_admin_user)):
    """Single ultra-fast initial payload for instant UI startup (scoped to assigned merchants & API keys)."""
    allowed = get_allowed_merchant_codes(user)
    allowed_keys = get_allowed_api_key_ids(user)
    full_access = not is_restricted_admin(user)
    async with async_session() as db:
        dashboard = await _build_dashboard_payload(db, allowed_codes=allowed, allowed_key_ids=allowed_keys, username=user["username"])
        m_stmt = select(Merchant).order_by(Merchant.created_at.desc())
        if allowed is not None:
            m_stmt = m_stmt.where(_in_or_false(Merchant.code_merchant, allowed))
        merchants_raw = (await db.execute(m_stmt)).scalars().all()
        k_stmt = select(ApiKey).order_by(ApiKey.created_at.desc())
        k_filter = _api_key_visibility_filter(allowed_keys, user["username"])
        if k_filter is not None:
            k_stmt = k_stmt.where(k_filter)
        keys_raw = (await db.execute(k_stmt)).scalars().all()
        banned_raw = (await db.execute(select(BannedIp).order_by(desc(BannedIp.id)))).scalars().all() if full_access else []
        settings = (
            await _fetch_settings_payload(db)
            if full_access
            else {
                "cors_origins": "*",
                "system_timezone": (
                    (await db.execute(select(Setting.value).where(Setting.key == "system_timezone"))).scalar_one_or_none()
                    or "Asia/Phnom_Penh"
                ),
                "db_size_bytes": _get_db_size_bytes(),
            }
        )

    return {
        "current_user": user,
        "dashboard": dashboard,
        "merchants": [_merchant_to_dict(m) for m in merchants_raw],
        "api_keys": [_api_key_to_dict(k) for k in keys_raw],
        "banned_ips": [
            {
                "id": b.id,
                "ip_address": b.ip_address,
                "reason": b.reason or "",
                "created_at": b.created_at.isoformat() if b.created_at else None,
            }
            for b in banned_raw
        ],
        "settings": settings,
    }


@router.get("/api/v1/admin/data", tags=["Admin — Dashboard"])
async def get_admin_data(
    user: dict = Depends(get_current_admin_user),
    include: Optional[str] = Query(default=None, description="Comma-separated: merchants,orders,api_keys,api_logs"),
):
    allowed = get_allowed_merchant_codes(user)
    allowed_keys = get_allowed_api_key_ids(user)
    full_access = not is_restricted_admin(user)
    parts = {p.strip() for p in include.split(",")} if include else {"merchants", "orders", "api_keys", "api_logs"}

    order_list = []
    merchant_list = []
    api_key_list = []
    api_log_list = []

    async with async_session() as db:
        if "orders" in parts:
            o_stmt = select(
                OrderTracking.id,
                OrderTracking.code_merchant,
                OrderTracking.amount,
                OrderTracking.currency,
                OrderTracking.merchant_name,
                OrderTracking.status,
                OrderTracking.tran_id,
                OrderTracking.updated_at,
            )
            if allowed is not None:
                o_stmt = o_stmt.where(_in_or_false(OrderTracking.code_merchant, allowed))
            orders = (await db.execute(o_stmt.order_by(desc(OrderTracking.id)).limit(50))).all()
            order_list = [_order_row_to_dict(o) for o in orders]

        if "merchants" in parts:
            m_stmt = select(Merchant).order_by(Merchant.created_at.desc())
            if allowed is not None:
                m_stmt = m_stmt.where(_in_or_false(Merchant.code_merchant, allowed))
            merchants = (await db.execute(m_stmt)).scalars().all()
            merchant_list = [_merchant_to_dict(m) for m in merchants]

        if "api_keys" in parts:
            k_stmt = select(ApiKey).order_by(ApiKey.created_at.desc())
            k_filter = _api_key_visibility_filter(allowed_keys, user["username"])
            if k_filter is not None:
                k_stmt = k_stmt.where(k_filter)
            api_keys = (await db.execute(k_stmt)).scalars().all()
            api_key_list = [_api_key_to_dict(k) for k in api_keys]

        if "api_logs" in parts and full_access:
            api_logs = (await db.execute(select(ApiLog).order_by(ApiLog.created_at.desc()).limit(100))).scalars().all()
            api_log_list = [
                {
                    "id": l.id,
                    "endpoint": l.endpoint,
                    "method": l.method,
                    "ip_address": l.ip_address,
                    "country": l.country,
                    "token_name": l.token_name,
                    "created_at": l.created_at.isoformat() if l.created_at else None,
                }
                for l in api_logs
            ]

    return {
        "merchants": merchant_list,
        "orders": order_list,
        "api_keys": api_key_list,
        "api_logs": api_log_list,
    }


@router.get("/api/v1/admin/dashboard", tags=["Admin — Dashboard"])
async def get_admin_dashboard(user: dict = Depends(get_current_admin_user)):
    allowed = get_allowed_merchant_codes(user)
    allowed_keys = get_allowed_api_key_ids(user)
    async with async_session() as db:
        return await _build_dashboard_payload(db, allowed_codes=allowed, allowed_key_ids=allowed_keys, username=user["username"])


@router.get("/api/v1/admin/live-status", tags=["Admin — Dashboard"])
async def get_admin_live_status(user: dict = Depends(get_current_admin_user)):
    allowed = get_allowed_merchant_codes(user)
    order_filters = [_in_or_false(OrderTracking.code_merchant, allowed)] if allowed is not None else None
    async with async_session() as db:
        recent_tasks = await _fetch_recent_tasks(db, limit=20, allowed_codes=allowed)
        summary = await _fetch_order_summary(db, filters=order_filters)

    sys_metrics = get_system_metrics()
    return {
        "system_metrics": sys_metrics,
        "recent_tasks": recent_tasks,
        "active_tasks_count": sys_metrics.get("browser", {}).get("active_contexts", 0),
        "total_orders": summary["total"],
        "success_orders": summary["success"],
        "pending_orders": summary["pending"],
        "failed_orders": summary["failed"],
        "expired_orders": summary["expired"],
        "total_revenue_usd": summary["revenue_usd"],
        "total_revenue_khr": summary["revenue_khr"],
    }


@router.get("/api/v1/admin/ledger", tags=["Admin — Dashboard"])
async def get_admin_ledger(
    user: dict = Depends(get_current_admin_user),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status: Optional[str] = None,
    merchant_name: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=500, ge=1, le=2000),
):
    allowed = get_allowed_merchant_codes(user)
    filters = []
    if allowed is not None:
        filters.append(_in_or_false(OrderTracking.code_merchant, allowed))
    if start_date:
        try:
            start_dt = datetime.fromisoformat(start_date.replace("Z", "+00:00")).replace(tzinfo=None)
            filters.append(OrderTracking.updated_at >= start_dt)
        except ValueError:
            pass

    if end_date:
        try:
            end_dt = datetime.fromisoformat(end_date.replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(days=1, microseconds=-1)
            filters.append(OrderTracking.updated_at <= end_dt)
        except ValueError:
            pass

    if status and status != "ALL":
        filters.append(OrderTracking.status == status)

    if merchant_name and merchant_name != "ALL":
        filters.append(OrderTracking.merchant_name == merchant_name)

    if search:
        search_term = f"%{search.strip()}%"
        filters.append(
            (OrderTracking.code_merchant.ilike(search_term))
            | (OrderTracking.merchant_name.ilike(search_term))
            | (OrderTracking.tran_id.ilike(search_term))
            | (OrderTracking.amount.ilike(search_term))
        )

    async with async_session() as db:
        summary = await _fetch_order_summary(db, filters=filters)

        query = select(
            OrderTracking.id,
            OrderTracking.code_merchant,
            OrderTracking.amount,
            OrderTracking.currency,
            OrderTracking.merchant_name,
            OrderTracking.status,
            OrderTracking.tran_id,
            OrderTracking.receipt_link,
            OrderTracking.callback_url,
            OrderTracking.webhook_status,
            OrderTracking.updated_at,
        )
        if filters:
            query = query.where(*filters)

        orders = (await db.execute(query.order_by(desc(OrderTracking.id)).limit(limit))).all()
        order_list = [_order_row_to_dict(o, include_extras=True) for o in orders]

        if allowed is not None:
            res = await db.execute(
                select(func.distinct(OrderTracking.merchant_name)).where(_in_or_false(OrderTracking.code_merchant, allowed))
            )
            available_merchants = sorted([m[0] for m in res.all() if m[0]])
        else:
            available_merchants = get_cached_dropdown("ledger_merchants")
            if available_merchants is None:
                res = await db.execute(select(func.distinct(OrderTracking.merchant_name)))
                available_merchants = sorted([m[0] for m in res.all() if m[0]])
                set_cached_dropdown("ledger_merchants", available_merchants)

    return {
        "orders": order_list,
        "available_merchants": available_merchants,
        "summary": summary,
    }


@router.get("/api/v1/admin/analytics", tags=["Admin — Analytics & Security"])
async def get_admin_analytics(
    user: dict = Depends(get_current_admin_user),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    method: Optional[str] = None,
    country: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=250, ge=1, le=1000),
):
    _require_full_access(user)
    filters = []
    if start_date:
        try:
            start_dt = datetime.fromisoformat(start_date.replace("Z", "+00:00")).replace(tzinfo=None)
            filters.append(ApiLog.created_at >= start_dt)
        except ValueError:
            pass

    if end_date:
        try:
            end_dt = datetime.fromisoformat(end_date.replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(days=1, microseconds=-1)
            filters.append(ApiLog.created_at <= end_dt)
        except ValueError:
            pass

    if method and method != "ALL":
        filters.append(ApiLog.method == method)

    if country and country != "ALL":
        filters.append(ApiLog.country == country)

    if search:
        search_term = f"%{search.strip()}%"
        filters.append(
            (ApiLog.endpoint.ilike(search_term))
            | (ApiLog.token_name.ilike(search_term))
            | (ApiLog.ip_address.ilike(search_term))
        )

    async with async_session() as db:
        # Single-pass aggregation for totals
        totals_stmt = select(
            func.count(ApiLog.id),
            func.count(func.distinct(ApiLog.ip_address)),
            func.count(func.distinct(ApiLog.country)),
        )
        if filters:
            totals_stmt = totals_stmt.where(*filters)
        total_requests, total_ips, total_countries = (await db.execute(totals_stmt)).one()

        token_stmt = select(ApiLog.token_name, func.count(ApiLog.id))
        if filters:
            token_stmt = token_stmt.where(*filters)
        token_rows = (
            await db.execute(
                token_stmt.group_by(ApiLog.token_name).order_by(func.count(ApiLog.id).desc()).limit(25)
            )
        ).all()
        token_usage = [{"token_name": row[0] or "Anonymous", "count": int(row[1])} for row in token_rows]

        country_stmt = select(ApiLog.country, func.count(ApiLog.id))
        if filters:
            country_stmt = country_stmt.where(*filters)
        country_rows = (
            await db.execute(
                country_stmt.group_by(ApiLog.country).order_by(func.count(ApiLog.id).desc()).limit(25)
            )
        ).all()
        country_usage = [{"country": row[0] or "Unknown", "count": int(row[1])} for row in country_rows]

        method_stmt = select(ApiLog.method, func.count(ApiLog.id))
        if filters:
            method_stmt = method_stmt.where(*filters)
        method_rows = (
            await db.execute(
                method_stmt.group_by(ApiLog.method).order_by(func.count(ApiLog.id).desc())
            )
        ).all()
        method_usage = [{"method": row[0] or "GET", "count": int(row[1])} for row in method_rows]

        logs_stmt = select(ApiLog)
        if filters:
            logs_stmt = logs_stmt.where(*filters)
        logs = (await db.execute(logs_stmt.order_by(desc(ApiLog.id)).limit(limit))).scalars().all()
        api_log_list = [
            {
                "id": l.id,
                "endpoint": l.endpoint,
                "method": l.method,
                "ip_address": l.ip_address,
                "country": l.country,
                "token_name": l.token_name,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in logs
        ]

        available_countries = get_cached_dropdown("analytics_countries")
        if available_countries is None:
            all_countries_res = await db.execute(select(func.distinct(ApiLog.country)))
            available_countries = sorted([c[0] for c in all_countries_res.all() if c[0]])
            set_cached_dropdown("analytics_countries", available_countries)

    return {
        "summary": {
            "total_requests": int(total_requests or 0),
            "total_ips": int(total_ips or 0),
            "total_countries": int(total_countries or 0),
            "token_usage": token_usage,
            "country_usage": country_usage,
            "method_usage": method_usage,
        },
        "available_countries": available_countries,
        "logs": api_log_list,
    }


@router.delete("/api/v1/admin/analytics/clear", tags=["Admin — Analytics & Security"])
async def clear_admin_analytics(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        await db.execute(delete(ApiLog))
        await db.commit()
    invalidate_dropdown("analytics_countries")
    return {"message": "All API logs cleared."}


@router.get("/api/v1/admin/banned_ips", tags=["Admin — Analytics & Security"])
async def list_banned_ips(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        rows = (await db.execute(select(BannedIp).order_by(desc(BannedIp.id)))).scalars().all()
    return {
        "banned_ips": [
            {
                "id": b.id,
                "ip_address": b.ip_address,
                "reason": b.reason or "",
                "created_at": b.created_at.isoformat() if b.created_at else None,
            }
            for b in rows
        ]
    }


@router.post("/api/v1/admin/banned_ips", tags=["Admin — Analytics & Security"])
async def ban_ip(payload: BanIpRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    ip = payload.ip_address.strip()
    if not ip:
        raise HTTPException(status_code=400, detail="IP address is required")
    async with async_session() as db:
        existing = await db.execute(select(BannedIp).where(BannedIp.ip_address == ip))
        if existing.scalars().first():
            raise HTTPException(status_code=400, detail="IP is already banned")
        db.add(BannedIp(ip_address=ip, reason=payload.reason))
        await db.commit()
    invalidate_banned_ips()
    return {"message": f"IP {ip} has been banned."}


@router.delete("/api/v1/admin/banned_ips/{ban_id}", tags=["Admin — Analytics & Security"])
async def unban_ip(ban_id: int, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        row = (await db.execute(select(BannedIp).where(BannedIp.id == ban_id))).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail="Banned IP record not found")
        ip = row.ip_address
        await db.delete(row)
        await db.commit()
    invalidate_banned_ips()
    return {"message": f"IP {ip} has been unbanned."}


@router.get("/api/v1/admin/settings", tags=["Admin — Settings & Integrations"])
async def get_settings(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        return await _fetch_settings_payload(db)


_VALID_COMMON_ZONES = {
    "UTC", "Asia/Phnom_Penh", "Asia/Bangkok", "Asia/Ho_Chi_Minh", "Asia/Vientiane",
    "Asia/Singapore", "Asia/Shanghai", "Asia/Hong_Kong", "Asia/Tokyo", "Asia/Seoul",
    "Asia/Jakarta", "Asia/Manila", "Asia/Kuala_Lumpur", "Europe/London", "America/New_York",
}


def _validate_timezone(raw: Optional[str], allow_empty: bool = True) -> str:
    tz = (raw or "").strip()
    if not tz:
        return "" if allow_empty else "Asia/Phnom_Penh"
    if tz in _VALID_COMMON_ZONES:
        return tz
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return tz
    except Exception:
        if re.fullmatch(r"[A-Za-z_]+/[A-Za-z0-9_+\-/]+", tz):
            return tz
        raise HTTPException(status_code=400, detail=f"Invalid timezone: '{tz}'. Example: Asia/Phnom_Penh")


@router.put("/api/v1/admin/settings", tags=["Admin — Settings & Integrations"])
async def update_settings(payload: SettingsUpdateRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        settings_dict = {
            "cors_origins": payload.cors_origins or "*",
            "telegram_bot_token": payload.telegram_bot_token or "",
            "telegram_chat_id": payload.telegram_chat_id or "",
            "telegram_enabled": "true" if payload.telegram_enabled else "false",
            "telegram_notify_success": "true" if payload.telegram_notify_success else "false",
            "telegram_notify_create": "true" if payload.telegram_notify_create else "false",
        }
        if payload.custom_domain is not None:
            settings_dict["custom_domain"] = _clean_domain(payload.custom_domain)
        if payload.server_ip is not None:
            settings_dict["server_ip"] = payload.server_ip.strip()
        if payload.domain_ssl is not None:
            settings_dict["domain_ssl"] = "true" if payload.domain_ssl else "false"
        if payload.system_timezone is not None:
            settings_dict["system_timezone"] = _validate_timezone(payload.system_timezone, allow_empty=False)
        existing_rows = (await db.execute(select(Setting).where(Setting.key.in_(settings_dict.keys())))).scalars().all()
        existing_map = {s.key: s for s in existing_rows}

        for key, value in settings_dict.items():
            if key in existing_map:
                existing_map[key].value = value
            else:
                db.add(Setting(key=key, value=value))

        await db.commit()
    return {"message": "Settings updated successfully"}


# ------------------------------------------------------------------------------
# Custom Domain, DNS Records Guide & Live Verification Endpoints
# ------------------------------------------------------------------------------
def _clean_domain(raw: str) -> str:
    d = (raw or "").strip().lower()
    d = re.sub(r"^https?://", "", d)
    d = d.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    d = d.split(":", 1)[0].strip(".")
    return d


def _is_valid_domain(domain: str) -> bool:
    if not domain or len(domain) > 253:
        return False
    return bool(re.fullmatch(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain))


def _split_domain_host(domain: str) -> tuple:
    parts = domain.split(".")
    if len(parts) <= 2:
        return "@", domain
    return ".".join(parts[:-2]), ".".join(parts[-2:])


def _build_nginx_config(domain: str, port: int = 8000, policy: Optional[dict] = None) -> str:
    d = domain or "api.yourdomain.com"
    p = policy or {}
    lines = [
        "server {",
        "    listen 80;",
        f"    server_name {d};",
        "",
        "    client_max_body_size 50M;",
    ]
    if p.get("sec_hide_server", True):
        lines.append("    server_tokens off;")
    if p.get("sec_block_methods", True):
        allowed = p.get("sec_allowed_methods") or ["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"]
        regex = "|".join(allowed)
        lines.extend([
            "",
            f"    if ($request_method !~ ^({regex})$) {{",
            "        return 405;",
            "    }",
        ])
    if p.get("sec_headers_enabled", True):
        lines.extend([
            "",
            '    add_header X-Content-Type-Options "nosniff" always;',
            '    add_header Referrer-Policy "strict-origin-when-cross-origin" always;',
            '    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;',
            '    add_header X-XSS-Protection "1; mode=block" always;',
        ])
    if p.get("sec_hsts_enabled", False):
        lines.append('    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;')
    if p.get("sec_block_sensitive", True):
        lines.extend([
            "",
            "    # Block .env, .git, database files, scripts, backups",
            r"    location ~ /\.(env|git|htaccess|htpasswd) { deny all; return 404; }",
            r"    location ~* \.(db|sqlite|sqlite3|db-wal|db-shm|sql|bak|py|sh|ini|log)$ { deny all; return 404; }",
        ])
    lines.extend([
        "",
        "    location / {",
        f"        proxy_pass http://127.0.0.1:{port};",
        "        proxy_http_version 1.1;",
        '        proxy_set_header Upgrade $http_upgrade;',
        '        proxy_set_header Connection "upgrade";',
        "        proxy_set_header Host $host;",
        "        proxy_cache_bypass $http_upgrade;",
        "        proxy_set_header X-Real-IP $remote_addr;",
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "        proxy_set_header X-Forwarded-Proto $scheme;",
        "        proxy_read_timeout 180s;",
        "    }",
        "}",
    ])
    return "\n".join(lines)


_public_ip_cache: Optional[tuple] = None


async def _detect_public_ip() -> str:
    global _public_ip_cache
    now = time.monotonic()
    if _public_ip_cache is not None and (now - _public_ip_cache[1]) < 300:
        return _public_ip_cache[0]

    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                r = await client.get(url)
                ip = r.text.strip()
                if r.status_code == 200 and re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
                    _public_ip_cache = (ip, now)
                    return ip
        except Exception:
            continue

    # Offline fallback: local interface IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""


def _resolve_domain_ips(domain: str) -> tuple:
    ipv4, ipv6 = set(), set()
    try:
        infos = socket.getaddrinfo(domain, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        for family, _, _, _, sockaddr in infos:
            if family == socket.AF_INET:
                ipv4.add(sockaddr[0])
            elif family == socket.AF_INET6:
                ipv6.add(sockaddr[0])
    except Exception:
        pass
    return sorted(ipv4), sorted(ipv6)


def _build_dns_records(domain: str, server_ip: str) -> list:
    target = server_ip or "YOUR_VPS_IP"
    if not domain or not _is_valid_domain(domain):
        return [
            {"type": "A", "name": "api", "value": target, "ttl": "Auto / 300", "note": "Subdomain pointing to your VPS (recommended)"},
            {"type": "A", "name": "@", "value": target, "ttl": "Auto / 300", "note": "Or use root domain (yourdomain.com)"},
        ]
    host, _root = _split_domain_host(domain)
    records = [
        {
            "type": "A",
            "name": host,
            "value": target,
            "ttl": "Auto / 300",
            "note": "Primary record — points " + domain + " to your server",
        }
    ]
    if host == "@":
        records.append({
            "type": "CNAME",
            "name": "www",
            "value": domain,
            "ttl": "Auto / 300",
            "note": "Optional — redirects www." + domain + " to " + domain,
        })
    return records


@router.get("/api/v1/admin/domain/info", tags=["Admin — Settings & Integrations"])
async def get_domain_info(
    domain: Optional[str] = Query(default=None),
    user: dict = Depends(get_current_admin_user),
):
    _require_full_access(user)
    async with async_session() as db:
        rows = (await db.execute(select(Setting).where(Setting.key.in_(["custom_domain", "server_ip", "domain_ssl"])))).scalars().all()
        smap = {r.key: r.value for r in rows}

    configured_domain = _clean_domain(domain if domain is not None else smap.get("custom_domain", ""))
    saved_ip = (smap.get("server_ip") or "").strip()
    detected_ip = await _detect_public_ip()
    effective_ip = saved_ip or detected_ip
    runtime = await _detect_runtime()
    port = int(os.getenv("PORT", "8000") or 8000)
    target_domain = configured_domain or "api.yourdomain.com"
    is_linux_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
    can_install_ssl = bool(is_linux_root and runtime != "docker")
    ssl_installed = bool(configured_domain and os.path.exists(f"/etc/letsencrypt/live/{configured_domain}/fullchain.pem"))
    nginx_installed = bool(
        os.path.exists("/etc/nginx/sites-enabled/aba-payway.conf")
        or os.path.exists("/etc/nginx/conf.d/aba-payway.conf")
    )
    ssl_auto_renew = os.path.exists("/etc/cron.d/khqr-ssl-renew")
    if not ssl_auto_renew and sys.platform.startswith("linux"):
        rc_t, out_t, _ = await _run_cmd("systemctl", "is-active", "certbot.timer", timeout=3.0)
        if rc_t == 0 and out_t.strip() == "active":
            ssl_auto_renew = True
    policy = await get_security_policy()

    return {
        "custom_domain": smap.get("custom_domain", ""),
        "server_ip": saved_ip,
        "detected_ip": detected_ip,
        "effective_ip": effective_ip,
        "domain_ssl": smap.get("domain_ssl", "true").lower() == "true",
        "runtime": runtime,
        "port": port,
        "can_install_ssl": can_install_ssl,
        "nginx_installed": nginx_installed,
        "ssl_installed": ssl_installed,
        "ssl_auto_renew": ssl_auto_renew,
        "security_policy": policy,
        "dns_records": _build_dns_records(configured_domain, effective_ip),
        "nginx_config": _build_nginx_config(target_domain, port, policy),
        "certbot_command": f"sudo certbot --nginx -d {target_domain}",
        "cli_command": "sudo khqr 5",
    }


@router.get("/api/v1/admin/security-policy", tags=["Admin — Settings & Integrations"])
async def get_admin_security_policy(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    return await get_security_policy()


@router.put("/api/v1/admin/security-policy", tags=["Admin — Settings & Integrations"])
async def update_admin_security_policy(payload: SecurityPolicyUpdateRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    methods = parse_allowed_methods(",".join(payload.sec_allowed_methods or []))
    # Always keep GET & POST safe for Admin UI logins unless user explicitly disables others
    if "GET" not in methods:
        methods.insert(0, "GET")
    if "POST" not in methods:
        methods.append("POST")
    updates = {
        "sec_headers_enabled": "true" if payload.sec_headers_enabled else "false",
        "sec_hsts_enabled": "true" if payload.sec_hsts_enabled else "false",
        "sec_hide_server": "true" if payload.sec_hide_server else "false",
        "sec_block_methods": "true" if payload.sec_block_methods else "false",
        "sec_block_sensitive": "true" if payload.sec_block_sensitive else "false",
        "sec_allowed_methods": ",".join(methods),
        "sec_disable_right_click": "true" if payload.sec_disable_right_click else "false",
        "sec_block_devtools": "true" if payload.sec_block_devtools else "false",
    }
    async with async_session() as db:
        existing_rows = (await db.execute(select(Setting).where(Setting.key.in_(updates.keys())))).scalars().all()
        existing_map = {s.key: s for s in existing_rows}
        for k, v in updates.items():
            if k in existing_map:
                existing_map[k].value = v
            else:
                db.add(Setting(key=k, value=v))
        await db.commit()
    invalidate_security_policy()
    policy = await get_security_policy()
    async with async_session() as db:
        dom_row = (await db.execute(select(Setting).where(Setting.key == "custom_domain"))).scalar_one_or_none()
        domain = _clean_domain(dom_row.value if dom_row else "") or "api.yourdomain.com"
    port = int(os.getenv("PORT", "8000") or 8000)
    return {
        "ok": True,
        "security_policy": policy,
        "nginx_config": _build_nginx_config(domain, port, policy),
        "message": "Security headers & HTTP method rules updated!",
    }


@router.put("/api/v1/admin/domain", tags=["Admin — Settings & Integrations"])
async def save_domain_settings(payload: DomainSaveRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    cleaned = _clean_domain(payload.custom_domain)
    if cleaned and not _is_valid_domain(cleaned):
        raise HTTPException(status_code=400, detail="Invalid domain format. Example: pay.yourdomain.com")
    ip_clean = (payload.server_ip or "").strip()
    if ip_clean and not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip_clean):
        raise HTTPException(status_code=400, detail="Invalid IPv4 address format.")

    async with async_session() as db:
        updates = {
            "custom_domain": cleaned,
            "server_ip": ip_clean,
            "domain_ssl": "true" if payload.domain_ssl else "false",
        }
        if cleaned and payload.add_to_cors:
            cors_row = (await db.execute(select(Setting).where(Setting.key == "cors_origins"))).scalar_one_or_none()
            cur_cors = (cors_row.value if cors_row else "*").strip()
            if cur_cors != "*":
                origins = [o.strip() for o in cur_cors.splitlines() if o.strip()]
                scheme = "https" if payload.domain_ssl else "http"
                new_origin = f"{scheme}://{cleaned}"
                if new_origin not in origins:
                    origins.append(new_origin)
                    updates["cors_origins"] = "\n".join(origins)

        existing_rows = (await db.execute(select(Setting).where(Setting.key.in_(updates.keys())))).scalars().all()
        existing_map = {s.key: s for s in existing_rows}
        for key, value in updates.items():
            if key in existing_map:
                existing_map[key].value = value
            else:
                db.add(Setting(key=key, value=value))
        await db.commit()

    return {
        "ok": True,
        "custom_domain": cleaned,
        "server_ip": ip_clean,
        "domain_ssl": bool(payload.domain_ssl),
        "message": f"Domain '{cleaned}' saved!" if cleaned else "Custom domain cleared.",
    }


@router.post("/api/v1/admin/domain/check-dns", tags=["Admin — Settings & Integrations"])
async def check_domain_dns(payload: DomainCheckRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    domain = _clean_domain(payload.domain)
    if not _is_valid_domain(domain):
        raise HTTPException(status_code=400, detail="Enter a valid domain name (e.g. api.yourdomain.com).")

    expected_ip = (payload.server_ip or "").strip() or await _detect_public_ip()
    ipv4_list, ipv6_list = await asyncio.to_thread(_resolve_domain_ips, domain)
    all_ips = ipv4_list + ipv6_list

    if not all_ips:
        status_key = "not_found"
        matched = False
        msg = "No DNS records found yet. Add the A record below and wait 1–10 minutes for propagation."
    elif expected_ip and expected_ip in ipv4_list:
        status_key = "connected"
        matched = True
        msg = f"DNS connected! {domain} points directly to {expected_ip}."
    elif expected_ip:
        status_key = "mismatch"
        matched = False
        msg = f"Domain resolves to {', '.join(all_ips)}, expected {expected_ip}. If using Cloudflare proxy (orange cloud), that IP is normal — otherwise update your A record."
    else:
        status_key = "resolved"
        matched = True
        msg = f"Domain resolves to {', '.join(all_ips)}."

    reachable_https = False
    http_status = 0
    if all_ips:
        try:
            async with httpx.AsyncClient(timeout=4.0, follow_redirects=True) as client:
                r = await client.get(f"https://{domain}/status")
                http_status = r.status_code
                reachable_https = 200 <= r.status_code < 400
        except Exception:
            pass

    return {
        "domain": domain,
        "expected_ip": expected_ip,
        "resolved_ipv4": ipv4_list,
        "resolved_ipv6": ipv6_list,
        "matched": matched,
        "status": status_key,
        "reachable_https": reachable_https,
        "http_status": http_status,
        "message": msg,
        "dns_records": _build_dns_records(domain, expected_ip),
    }


@router.post("/api/v1/admin/domain/install-ssl", tags=["Admin — Settings & Integrations"])
async def install_domain_ssl(payload: DomainInstallSslRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    domain = _clean_domain(payload.domain)
    if not _is_valid_domain(domain):
        raise HTTPException(status_code=400, detail="Enter a valid domain name (e.g. api.yourdomain.com).")

    email = (payload.email or "").strip()
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(status_code=400, detail="Invalid email address for Let's Encrypt.")

    if _ssl_lock.locked():
        raise HTTPException(status_code=409, detail="SSL installation is already in progress.")

    async with _ssl_lock:
        runtime = await _detect_runtime()
        port = int(payload.port or os.getenv("PORT", "8000") or 8000)
        is_linux_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
        logs = []

        if runtime == "docker" or not is_linux_root:
            reason = (
                "Running inside Docker container — run 'sudo khqr 5' on the VPS host to install Nginx & SSL."
                if runtime == "docker"
                else "Automatic Nginx/Certbot SSL install requires a Linux VPS running as root (sudo)."
            )
            cert_cmd = f"sudo certbot --nginx -d {domain}" + (f" --email {email}" if email else "")
            return {
                "ok": False,
                "requires_host_cmd": True,
                "domain": domain,
                "runtime": runtime,
                "command": "sudo khqr 5",
                "certbot_command": cert_cmd,
                "logs": [
                    reason,
                    f"Target domain: {domain} -> http://127.0.0.1:{port}",
                    "Recommended host command: sudo khqr 5",
                    f"Manual Certbot command: {cert_cmd}",
                ],
                "message": reason,
            }

        # 1. Install Nginx & Certbot if missing
        rc_ng, _, _ = await _run_cmd("which", "nginx", timeout=4.0)
        rc_cb, _, _ = await _run_cmd("which", "certbot", timeout=4.0)
        if rc_ng != 0 or rc_cb != 0:
            logs.append("Installing Nginx and Certbot...")
            rc_apt, _, _ = await _run_cmd("which", "apt-get", timeout=4.0)
            rc_dnf, _, _ = await _run_cmd("which", "dnf", timeout=4.0)
            if rc_apt == 0:
                await _run_cmd("apt-get", "update", "-y", "-q", timeout=60.0)
                rc_i, out_i, err_i = await _run_cmd(
                    "apt-get", "install", "-y", "-q", "nginx", "certbot", "python3-certbot-nginx", timeout=180.0
                )
            elif rc_dnf == 0:
                rc_i, out_i, err_i = await _run_cmd(
                    "dnf", "install", "-y", "-q", "nginx", "certbot", "python3-certbot-nginx", timeout=180.0
                )
            else:
                return {
                    "ok": False,
                    "domain": domain,
                    "logs": logs + ["No supported package manager (apt-get/dnf) found."],
                    "message": "Please install nginx & certbot manually or run 'sudo khqr 5'.",
                }
            if rc_i != 0:
                return {
                    "ok": False,
                    "domain": domain,
                    "logs": logs + [err_i or out_i or "Package installation failed."],
                    "message": "Failed to install Nginx/Certbot.",
                }
            logs.append("Nginx and Certbot installed.")
        else:
            logs.append("Nginx and Certbot already installed.")

        # 2. Write hardened Nginx reverse-proxy configuration
        policy = await get_security_policy()
        nginx_conf = _build_nginx_config(domain, port, policy)
        try:
            if os.path.isdir("/etc/nginx/sites-available") and os.path.isdir("/etc/nginx/sites-enabled"):
                conf_path = "/etc/nginx/sites-available/aba-payway.conf"
                link_path = "/etc/nginx/sites-enabled/aba-payway.conf"
                with open(conf_path, "w", encoding="utf-8") as f:
                    f.write(nginx_conf + "\n")
                if os.path.islink(link_path) or os.path.exists(link_path):
                    os.unlink(link_path)
                os.symlink(conf_path, link_path)
            else:
                conf_path = "/etc/nginx/conf.d/aba-payway.conf"
                os.makedirs("/etc/nginx/conf.d", exist_ok=True)
                with open(conf_path, "w", encoding="utf-8") as f:
                    f.write(nginx_conf + "\n")
            logs.append(f"Wrote Nginx config to {conf_path}.")
        except Exception as e:
            return {
                "ok": False,
                "domain": domain,
                "logs": logs + [f"Failed to write Nginx config: {e}"],
                "message": "Failed to write Nginx configuration.",
            }

        # 3. Validate & reload Nginx
        rc_t, out_t, err_t = await _run_cmd("nginx", "-t", timeout=10.0)
        if rc_t != 0:
            return {
                "ok": False,
                "domain": domain,
                "logs": logs + [f"nginx -t failed: {err_t or out_t}"],
                "message": "Nginx config validation failed.",
            }
        await _run_cmd("systemctl", "enable", "nginx", timeout=10.0)
        rc_r, _, err_r = await _run_cmd("systemctl", "reload", "nginx", timeout=10.0)
        if rc_r != 0:
            await _run_cmd("systemctl", "start", "nginx", timeout=10.0)
        logs.append("Nginx validated and reloaded.")

        # 4. Run Certbot for Let's Encrypt SSL (skip if Nginx-only requested)
        if not payload.install_ssl:
            async with async_session() as db:
                row = (await db.execute(select(Setting).where(Setting.key == "custom_domain"))).scalar_one_or_none()
                if row:
                    row.value = domain
                else:
                    db.add(Setting(key="custom_domain", value=domain))
                await db.commit()
            logs.append(f"Nginx installed & hardened for http://{domain}/ (SSL skipped).")
            return {
                "ok": True,
                "ssl_installed": False,
                "domain": domain,
                "url": f"http://{domain}/",
                "logs": logs,
                "message": f"Nginx installed & configured for http://{domain}/!",
            }

        cert_args = ["certbot", "--nginx", "-d", domain, "--non-interactive", "--agree-tos", "--redirect"]
        if email:
            cert_args.extend(["--email", email])
        else:
            cert_args.append("--register-unsafely-without-email")

        logs.append(f"Requesting Let's Encrypt SSL certificate for {domain}...")
        rc_ssl, out_ssl, err_ssl = await _run_cmd(*cert_args, timeout=120.0)
        if out_ssl:
            logs.extend(out_ssl.splitlines()[-15:])
        if rc_ssl != 0:
            if err_ssl:
                logs.extend(err_ssl.splitlines()[-10:])
            return {
                "ok": False,
                "domain": domain,
                "logs": logs,
                "message": "Certbot failed — confirm your DNS A record points to this VPS and ports 80/443 are open.",
            }

        # 5. Persist domain & SSL state in DB
        async with async_session() as db:
            updates = {"custom_domain": domain, "domain_ssl": "true"}
            cors_row = (await db.execute(select(Setting).where(Setting.key == "cors_origins"))).scalar_one_or_none()
            cur_cors = (cors_row.value if cors_row else "*").strip()
            if cur_cors != "*":
                origins = [o.strip() for o in cur_cors.splitlines() if o.strip()]
                new_origin = f"https://{domain}"
                if new_origin not in origins:
                    origins.append(new_origin)
                    updates["cors_origins"] = "\n".join(origins)
            existing_rows = (await db.execute(select(Setting).where(Setting.key.in_(updates.keys())))).scalars().all()
            existing_map = {s.key: s for s in existing_rows}
            for k, v in updates.items():
                if k in existing_map:
                    existing_map[k].value = v
                else:
                    db.add(Setting(key=k, value=v))
            await db.commit()

        logs.append(f"SSL active! Your site is live at https://{domain}/")
        return {
            "ok": True,
            "nginx_installed": True,
            "ssl_installed": True,
            "domain": domain,
            "url": f"https://{domain}/",
            "logs": logs,
            "message": f"SSL installed successfully for https://{domain}/!",
        }


class AutoRenewSslRequest(BaseModel):
    enabled: bool = True


@router.post("/api/v1/admin/domain/renew-ssl", tags=["Admin — Settings & Integrations"])
async def renew_domain_ssl(payload: DomainInstallSslRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    domain = _clean_domain(payload.domain)
    if not _is_valid_domain(domain):
        raise HTTPException(status_code=400, detail="Enter a valid domain name.")
    if _ssl_lock.locked():
        raise HTTPException(status_code=409, detail="SSL operation is already in progress.")

    async with _ssl_lock:
        runtime = await _detect_runtime()
        is_linux_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
        if runtime == "docker" or not is_linux_root:
            cmd = f"sudo certbot renew --cert-name {domain} --force-renewal --deploy-hook \"systemctl reload nginx\""
            return {
                "ok": False,
                "requires_host_cmd": True,
                "domain": domain,
                "command": cmd,
                "logs": [f"Run on VPS host: {cmd}"],
                "message": "Run the renew command on your VPS host.",
            }

        logs = [f"Renewing SSL certificate for {domain}..."]
        rc, out, err = await _run_cmd(
            "certbot", "renew", "--cert-name", domain, "--non-interactive",
            "--force-renewal", "--deploy-hook", "systemctl reload nginx",
            timeout=120.0,
        )
        if out:
            logs.extend(out.splitlines()[-15:])
        if rc != 0:
            if err:
                logs.extend(err.splitlines()[-10:])
            return {"ok": False, "domain": domain, "logs": logs, "message": "SSL renewal failed. Check logs below."}
        await _run_cmd("systemctl", "reload", "nginx", timeout=10.0)
        logs.append(f"SSL renewed and Nginx reloaded for https://{domain}/")
        return {"ok": True, "ssl_installed": True, "domain": domain, "logs": logs, "message": f"SSL renewed for {domain}!"}


@router.post("/api/v1/admin/domain/auto-renew", tags=["Admin — Settings & Integrations"])
async def set_ssl_auto_renew(payload: AutoRenewSslRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    runtime = await _detect_runtime()
    is_linux_root = sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0
    cron_path = "/etc/cron.d/khqr-ssl-renew"
    cron_cmd = '0 3 * * * root certbot renew --quiet --deploy-hook "systemctl reload nginx"'

    if runtime == "docker" or not is_linux_root:
        cmd = f"sudo systemctl enable --now certbot.timer" if payload.enabled else "sudo systemctl disable --now certbot.timer"
        return {
            "ok": False,
            "requires_host_cmd": True,
            "ssl_auto_renew": False,
            "command": cmd,
            "logs": [f"Run on VPS host: {cmd}"],
            "message": "Run the auto-renew command on your VPS host.",
        }

    logs = []
    if payload.enabled:
        await _run_cmd("systemctl", "enable", "--now", "certbot.timer", timeout=10.0)
        with open(cron_path, "w", encoding="utf-8") as f:
            f.write(f"SHELL=/bin/sh\nPATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin\n{cron_cmd}\n")
        os.chmod(cron_path, 0o644)
        logs.append("Enabled certbot.timer and daily 03:00 auto-renew cron (/etc/cron.d/khqr-ssl-renew).")
        msg = "Auto-renew SSL enabled (runs daily at 03:00)!"
    else:
        await _run_cmd("systemctl", "disable", "--now", "certbot.timer", timeout=10.0)
        if os.path.exists(cron_path):
            os.unlink(cron_path)
        logs.append("Disabled certbot.timer and removed /etc/cron.d/khqr-ssl-renew.")
        msg = "Auto-renew SSL disabled."

    return {"ok": True, "ssl_auto_renew": bool(payload.enabled), "logs": logs, "message": msg}


@router.post("/api/v1/admin/telegram/get-chats", tags=["Admin — Settings & Integrations"])
async def get_telegram_chats(payload: TelegramGetChatsRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    result = await fetch_telegram_recent_chats(payload.bot_token.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to fetch chats from Telegram"))
    return result


@router.post("/api/v1/admin/telegram/test", tags=["Admin — Settings & Integrations"])
async def test_telegram_alert(payload: TelegramTestRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    result = await send_test_telegram_message(payload.bot_token.strip(), payload.chat_id.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to send test message"))
    return {"ok": True, "message": "Test notification sent successfully to Telegram!"}


@router.post("/api/v1/admin/telegram/sync", tags=["Admin — Settings & Integrations"])
async def sync_telegram_merchants(payload: TelegramGetChatsRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    from service.telegram_service import process_telegram_auto_connect
    result = await process_telegram_auto_connect(payload.bot_token.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to sync updates"))
    return result


@router.post("/api/v1/admin/merchants", tags=["Admin — Merchants"])
async def create_merchant(payload: MerchantCreateRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        existing = (
            await db.execute(select(Merchant.code_merchant).where(Merchant.code_merchant == payload.code_merchant))
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=400, detail="Merchant code already exists")
        new_merchant = Merchant(
            code_merchant=payload.code_merchant.strip(),
            name=payload.name.strip(),
            description=payload.description,
            merchant_logo_url=payload.merchant_logo_url,
            payment_link_khr=payload.payment_link_khr.strip(),
            payment_link_usd=payload.payment_link_usd.strip(),
            telegram_chat_id=(payload.telegram_chat_id or "").strip(),
            webhook_url=(payload.webhook_url or "").strip(),
            timezone=_validate_timezone(payload.timezone, allow_empty=True),
            status=payload.status,
        )
        db.add(new_merchant)
        await db.commit()
    invalidate_dropdown("ledger_merchants")
    return {"message": "Merchant created successfully"}


@router.put("/api/v1/admin/merchants/{code_merchant}", tags=["Admin — Merchants"])
async def update_merchant(code_merchant: str, payload: MerchantUpdateRequest, user: dict = Depends(get_current_admin_user)):
    allowed = get_allowed_merchant_codes(user)
    if allowed is not None and code_merchant not in allowed:
        raise HTTPException(status_code=403, detail="You are not assigned to this merchant.")
    async with async_session() as db:
        merchant = (
            await db.execute(select(Merchant).where(Merchant.code_merchant == code_merchant))
        ).scalar_one_or_none()
        if not merchant:
            raise HTTPException(status_code=404, detail="Merchant not found")

        merchant.name = payload.name.strip()
        merchant.description = payload.description
        merchant.merchant_logo_url = payload.merchant_logo_url
        merchant.payment_link_khr = payload.payment_link_khr.strip()
        merchant.payment_link_usd = payload.payment_link_usd.strip()
        merchant.telegram_chat_id = (payload.telegram_chat_id or "").strip()
        merchant.webhook_url = (payload.webhook_url or "").strip()
        merchant.timezone = _validate_timezone(payload.timezone, allow_empty=True)
        merchant.status = payload.status
        await db.commit()
    invalidate_dropdown("ledger_merchants")
    return {"message": "Merchant updated successfully"}


class MerchantTelegramTestRequest(BaseModel):
    chat_id: Optional[str] = ""


@router.post("/api/v1/admin/merchants/{code_merchant}/test-telegram", tags=["Admin — Merchants"])
async def test_merchant_telegram_alert(
    code_merchant: str,
    payload: Optional[MerchantTelegramTestRequest] = None,
    user: dict = Depends(get_current_admin_user),
):
    allowed = get_allowed_merchant_codes(user)
    if allowed is not None and code_merchant not in allowed:
        raise HTTPException(status_code=403, detail="You are not assigned to this merchant.")

    async with async_session() as db:
        merchant = (
            await db.execute(select(Merchant).where(Merchant.code_merchant == code_merchant))
        ).scalar_one_or_none()
        if not merchant:
            raise HTTPException(status_code=404, detail="Merchant not found")

        srows = (
            await db.execute(select(Setting).where(Setting.key.in_(["telegram_bot_token", "telegram_chat_id"])))
        ).scalars().all()
        smap = {r.key: r.value for r in srows}

    bot_token = (smap.get("telegram_bot_token") or "").strip()
    if not bot_token:
        raise HTTPException(status_code=400, detail="Telegram Bot Token is not configured in Settings yet.")

    # Only SUPERADMIN may override target chat_id directly; scoped ADMIN tests saved merchant chat_id
    override_chat = (payload.chat_id or "").strip() if (payload and not is_restricted_admin(user)) else ""
    target_chat = override_chat or (merchant.telegram_chat_id or "").strip() or (smap.get("telegram_chat_id") or "").strip()
    if not target_chat:
        raise HTTPException(status_code=400, detail="No Telegram Chat ID set for this merchant (or global default).")

    result = await send_test_telegram_message(bot_token, target_chat)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to send test alert to Telegram."))
    return {"ok": True, "chat_id": target_chat, "message": f"Test Telegram alert sent to {target_chat}!"}


@router.post("/api/v1/admin/webhook/test", tags=["Admin — Settings & Integrations"])
async def test_webhook_endpoint(payload: WebhookTestRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    test_data = {
        "event": "webhook.test_ping",
        "invoice_id": 999999,
        "tran_id": "TEST_TRAN_999",
        "amount": "1.00",
        "currency": "USD",
        "status": "SUCCESS",
        "merchant_name": "TEST STORE",
        "code_merchant": "test_merchant",
        "receipt_link": "https://link.payway.com.kh/receipt-sample",
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "DigitalKH-PayWay-Webhook/1.0",
        "X-PayWay-Event": "webhook.test_ping",
        "X-PayWay-Invoice-Id": "999999",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            res = await client.post(payload.webhook_url.strip(), json=test_data, headers=headers)
            return {
                "success": 200 <= res.status_code < 300,
                "status_code": res.status_code,
                "response_text": res.text[:500],
            }
    except Exception as e:
        return {"success": False, "status_code": 0, "error": str(e)}


def _validate_api_key_merchants(user: dict, requested_codes: Optional[list]) -> str:
    """Validates merchants allowed for an API key. Restricted ADMIN must pick >= 1 of their assigned merchants."""
    cleaned = parse_assigned_merchants(",".join(requested_codes or []))
    allowed_user_merchants = get_allowed_merchant_codes(user)
    if allowed_user_merchants is not None:
        if not allowed_user_merchants:
            raise HTTPException(status_code=403, detail="You have no assigned merchants to create an API key for.")
        if not cleaned:
            raise HTTPException(status_code=400, detail="Please select at least 1 assigned merchant for this API key.")
        disallowed = [c for c in cleaned if c not in allowed_user_merchants]
        if disallowed:
            raise HTTPException(
                status_code=403,
                detail=f"You cannot assign API key to unauthorized merchant(s): {', '.join(disallowed)}",
            )
    return ",".join(cleaned)


@router.post("/api/v1/admin/apikeys", tags=["Admin — API Keys"])
async def create_api_key(payload: ApiKeyCreateRequest, user: dict = Depends(get_current_admin_user)):
    name_clean = (payload.name or "").strip()
    if not name_clean:
        raise HTTPException(status_code=400, detail="API Key name is required.")
    allowed_str = _validate_api_key_merchants(user, payload.allowed_merchants)
    owner = user["username"]
    restricted = is_restricted_admin(user)

    async with async_session() as db:
        # Confirm any requested merchant codes exist
        codes = parse_assigned_merchants(allowed_str)
        if codes:
            existing_rows = (
                await db.execute(select(Merchant.code_merchant).where(Merchant.code_merchant.in_(codes)))
            ).all()
            existing_set = {r[0] for r in existing_rows}
            missing = [c for c in codes if c not in existing_set]
            if missing:
                raise HTTPException(status_code=400, detail=f"Merchant code(s) not found: {', '.join(missing)}")

        new_key = ApiKey(
            key_value=f"sk_{secrets.token_urlsafe(32)}",
            name=name_clean,
            description=payload.description or "",
            allowed_merchants=allowed_str,
            owner_username=owner,
        )
        db.add(new_key)
        await db.flush()
        new_id = new_key.id

        # Auto-assign the newly created key to its owner if restricted ADMIN
        updated_assigned_keys = None
        if restricted:
            owner_row = (await db.execute(select(AdminUser).where(AdminUser.username == owner))).scalar_one_or_none()
            if owner_row:
                cur_keys = parse_assigned_merchants(owner_row.assigned_api_keys)
                if new_id not in cur_keys:
                    cur_keys.append(new_id)
                    owner_row.assigned_api_keys = ",".join(cur_keys)
                updated_assigned_keys = cur_keys

        await db.commit()
    invalidate_api_keys()
    if restricted:
        invalidate_admin_cache()
    resp = {
        "message": "API Key created successfully",
        "id": new_id,
        "allowed_merchants": parse_assigned_merchants(allowed_str),
        "owner_username": owner,
    }
    if updated_assigned_keys is not None:
        resp["assigned_api_keys"] = updated_assigned_keys
    return resp


@router.put("/api/v1/admin/apikeys/{key_id}", tags=["Admin — API Keys"])
async def update_api_key(key_id: str, payload: ApiKeyUpdateRequest, user: dict = Depends(get_current_admin_user)):
    restricted = is_restricted_admin(user)
    async with async_session() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
        if not key:
            raise HTTPException(status_code=404, detail="API Key not found")
        if restricted and (key.owner_username or "") != user["username"]:
            raise HTTPException(status_code=403, detail="You can only edit API keys that you created.")

        if payload.allowed_merchants is not None:
            allowed_str = _validate_api_key_merchants(user, payload.allowed_merchants)
            codes = parse_assigned_merchants(allowed_str)
            if codes:
                existing_rows = (
                    await db.execute(select(Merchant.code_merchant).where(Merchant.code_merchant.in_(codes)))
                ).all()
                existing_set = {r[0] for r in existing_rows}
                missing = [c for c in codes if c not in existing_set]
                if missing:
                    raise HTTPException(status_code=400, detail=f"Merchant code(s) not found: {', '.join(missing)}")
            key.allowed_merchants = allowed_str
        elif restricted and not parse_assigned_merchants(key.allowed_merchants):
            raise HTTPException(status_code=400, detail="Please select at least 1 assigned merchant for this API key.")

        key.name = payload.name.strip()
        key.description = payload.description or ""
        key.status = payload.status
        await db.commit()
    invalidate_api_keys()
    return {"message": "API Key updated"}


@router.delete("/api/v1/admin/apikeys/{key_id}", tags=["Admin — API Keys"])
async def delete_api_key(key_id: str, user: dict = Depends(get_current_admin_user)):
    restricted = is_restricted_admin(user)
    async with async_session() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
        if not key:
            raise HTTPException(status_code=404, detail="API Key not found")
        if restricted and (key.owner_username or "") != user["username"]:
            raise HTTPException(status_code=403, detail="You can only delete API keys that you created.")
        if restricted:
            owner_row = (await db.execute(select(AdminUser).where(AdminUser.username == user["username"]))).scalar_one_or_none()
            if owner_row:
                cur_keys = [kid for kid in parse_assigned_merchants(owner_row.assigned_api_keys) if kid != key_id]
                owner_row.assigned_api_keys = ",".join(cur_keys)
        await db.delete(key)
        await db.commit()
    invalidate_api_keys()
    if restricted:
        invalidate_admin_cache()
    return {"message": "API Key deleted"}


# ------------------------------------------------------------------------------
# Database Admin User Management Endpoints
# ------------------------------------------------------------------------------
class AdminUserCreateRequest(BaseModel):
    username: str
    password: str
    role: str = "ADMIN"
    assigned_merchants: Optional[list] = None
    assigned_api_keys: Optional[list] = None


class AdminUserUpdateRequest(BaseModel):
    role: Optional[str] = None
    status: Optional[str] = None
    assigned_merchants: Optional[list] = None
    assigned_api_keys: Optional[list] = None


class AdminPasswordResetRequest(BaseModel):
    password: str


@router.get("/api/v1/admin/admins", tags=["Admin — Users"])
async def list_admin_users(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    async with async_session() as db:
        rows = (await db.execute(select(AdminUser).order_by(AdminUser.id))).scalars().all()
    return {
        "admins": [
            {
                "id": a.id,
                "username": a.username,
                "role": a.role,
                "status": a.status,
                "assigned_merchants": parse_assigned_merchants(getattr(a, "assigned_merchants", "")),
                "assigned_api_keys": parse_assigned_merchants(getattr(a, "assigned_api_keys", "")),
                "is_weak_password": bool(getattr(a, "is_weak_password", 0)),
                "totp_enabled": bool(getattr(a, "totp_enabled", 0)),
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "updated_at": a.updated_at.isoformat() if a.updated_at else None,
            }
            for a in rows
        ]
    }


@router.post("/api/v1/admin/admins", tags=["Admin — Users"])
async def create_admin_user(payload: AdminUserCreateRequest, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    username = payload.username.strip()
    if not username or len(username) < 2:
        raise HTTPException(status_code=400, detail="Username must be at least 2 characters.")
    if not payload.password or len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters.")

    role = (payload.role or "ADMIN").upper()
    assigned = "" if role == "SUPERADMIN" else serialize_assigned_merchants(payload.assigned_merchants)
    assigned_keys = "" if role == "SUPERADMIN" else serialize_assigned_merchants(payload.assigned_api_keys)
    strength = evaluate_password_strength(payload.password, username)
    weak_int = 1 if strength["is_weak"] else 0

    async with async_session() as db:
        existing = (await db.execute(select(AdminUser).where(AdminUser.username == username))).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=400, detail=f"Admin user '{username}' already exists.")
        db.add(
            AdminUser(
                username=username,
                password_hash=hash_password(payload.password),
                role=role,
                status="ACTIVE",
                assigned_merchants=assigned,
                assigned_api_keys=assigned_keys,
                is_weak_password=weak_int,
                totp_secret="",
                totp_enabled=0,
            )
        )
        await db.commit()
    invalidate_admin_cache()
    return {
        "message": f"Admin user '{username}' created successfully.",
        "username": username,
        "assigned_merchants": parse_assigned_merchants(assigned),
        "assigned_api_keys": parse_assigned_merchants(assigned_keys),
        "is_weak_password": bool(weak_int),
        "password_strength": strength,
    }


@router.put("/api/v1/admin/admins/{username}", tags=["Admin — Users"])
async def update_admin_user(
    username: str,
    payload: AdminUserUpdateRequest,
    user: dict = Depends(get_current_admin_user),
):
    _require_full_access(user)
    uname = username.strip()
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail=f"Admin user '{uname}' not found.")

        if payload.role is not None:
            target.role = payload.role.upper()
        if payload.status is not None:
            new_st = payload.status.upper()
            if target.status == "ACTIVE" and new_st != "ACTIVE":
                active_count = (
                    await db.execute(select(func.count(AdminUser.id)).where(AdminUser.status == "ACTIVE"))
                ).scalar() or 0
                if active_count <= 1:
                    raise HTTPException(status_code=400, detail="Cannot deactivate the last active admin user.")
            target.status = new_st
        if payload.assigned_merchants is not None:
            target.assigned_merchants = (
                "" if target.role == "SUPERADMIN" else serialize_assigned_merchants(payload.assigned_merchants)
            )
        elif target.role == "SUPERADMIN":
            target.assigned_merchants = ""

        if payload.assigned_api_keys is not None:
            target.assigned_api_keys = (
                "" if target.role == "SUPERADMIN" else serialize_assigned_merchants(payload.assigned_api_keys)
            )
        elif target.role == "SUPERADMIN":
            target.assigned_api_keys = ""

        await db.commit()
        assigned_list = parse_assigned_merchants(target.assigned_merchants)
        assigned_keys_list = parse_assigned_merchants(target.assigned_api_keys)
    invalidate_admin_cache()
    return {
        "message": f"Admin user '{uname}' updated.",
        "username": uname,
        "role": target.role,
        "status": target.status,
        "assigned_merchants": assigned_list,
        "assigned_api_keys": assigned_keys_list,
    }


@router.put("/api/v1/admin/admins/{username}/password", tags=["Admin — Users"])
async def reset_admin_user_password(
    username: str,
    payload: AdminPasswordResetRequest,
    user: dict = Depends(get_current_admin_user),
):
    uname = username.strip()
    if uname != user["username"]:
        _require_full_access(user)
    if not payload.password or len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters.")

    strength = evaluate_password_strength(payload.password, uname)
    weak_int = 1 if strength["is_weak"] else 0

    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail=f"Admin user '{uname}' not found.")
        target.password_hash = hash_password(payload.password)
        target.is_weak_password = weak_int
        target.status = "ACTIVE"
        await db.commit()
    invalidate_admin_cache()
    resp = {
        "message": f"Password reset for admin '{uname}'.",
        "username": uname,
        "is_weak_password": bool(weak_int),
        "password_strength": strength,
    }
    if uname == user["username"]:
        resp["token"] = await create_session_token(uname)
    return resp


@router.delete("/api/v1/admin/admins/{username}/2fa", tags=["Admin — Users"])
async def admin_reset_user_2fa(username: str, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    uname = username.strip()
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail=f"Admin user '{uname}' not found.")
        target.totp_enabled = 0
        target.totp_secret = ""
        await db.commit()
    invalidate_admin_cache()
    return {"message": f"2FA reset for admin '{uname}'.", "username": uname}


@router.delete("/api/v1/admin/admins/{username}", tags=["Admin — Users"])
async def delete_admin_user(username: str, user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    uname = username.strip()
    async with async_session() as db:
        target = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if not target:
            raise HTTPException(status_code=404, detail=f"Admin user '{uname}' not found.")
        active_count = (
            await db.execute(select(func.count(AdminUser.id)).where(AdminUser.status == "ACTIVE"))
        ).scalar() or 0
        if target.status == "ACTIVE" and active_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last active admin user.")
        await db.delete(target)
        await db.commit()
    invalidate_admin_cache()
    return {"message": f"Admin user '{uname}' deleted."}


# ------------------------------------------------------------------------------
# Version Check & Safe 1-Click Self-Update Endpoints
# ------------------------------------------------------------------------------
_REPO_SLUG = "novhun/aba-payway-api-server"
_REPO_URL = f"https://github.com/{_REPO_SLUG}"
_update_lock = asyncio.Lock()


async def _run_cmd(*args: str, timeout: float = 15.0) -> tuple:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=os.getcwd(),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, stdout.decode("utf-8", "replace").strip(), stderr.decode("utf-8", "replace").strip()
    except asyncio.TimeoutError:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


async def _detect_runtime() -> str:
    if os.path.exists("/.dockerenv"):
        return "docker"
    rc, out, _ = await _run_cmd("systemctl", "is-active", "aba-payway", timeout=3.0)
    if rc == 0 and out.strip() == "active":
        return "systemd"
    return "local"


async def _get_local_version_info() -> dict:
    has_git = os.path.isdir(".git")
    branch = "main"
    commit = "unknown"
    version = "v2.0.0"
    message = ""
    date = ""

    if has_git:
        rc, out, _ = await _run_cmd("git", "rev-parse", "--abbrev-ref", "HEAD", timeout=4.0)
        if rc == 0 and out and out != "HEAD":
            branch = out
        rc, out, _ = await _run_cmd("git", "log", "-1", "--format=%h%x1f%s%x1f%cI", timeout=4.0)
        if rc == 0 and out:
            parts = out.split("\x1f")
            if len(parts) >= 3:
                commit, message, date = parts[0], parts[1], parts[2]
        rc, out, _ = await _run_cmd("git", "describe", "--tags", "--abbrev=0", timeout=4.0)
        if rc == 0 and out:
            version = out

    runtime = await _detect_runtime()
    return {
        "has_git": has_git,
        "branch": branch,
        "current_commit": commit,
        "current_version": version,
        "current_message": message,
        "current_date": date,
        "runtime": runtime,
        "repo_url": _REPO_URL,
        "can_auto_update": bool(has_git and runtime != "docker"),
    }


@router.get("/api/v1/admin/version", tags=["Admin — Updates"])
async def get_app_version(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    return await _get_local_version_info()


@router.get("/api/v1/admin/check-update", tags=["Admin — Updates"])
async def check_for_update(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    info = await _get_local_version_info()
    branch = info["branch"]
    result = {
        **info,
        "has_update": False,
        "behind_count": 0,
        "remote_commit": info["current_commit"],
        "remote_message": "",
        "remote_date": "",
        "commits": [],
        "source": "git" if info["has_git"] else "github_api",
        "error": None,
    }

    if info["has_git"]:
        rc, _, err = await _run_cmd("git", "fetch", "--quiet", "origin", branch, timeout=12.0)
        if rc == 0:
            rc_r, r_out, _ = await _run_cmd("git", "log", "-1", "--format=%h%x1f%s%x1f%cI", f"origin/{branch}", timeout=4.0)
            if rc_r == 0 and r_out:
                parts = r_out.split("\x1f")
                if len(parts) >= 3:
                    result["remote_commit"], result["remote_message"], result["remote_date"] = parts[0], parts[1], parts[2]

            rc_c, c_out, _ = await _run_cmd("git", "rev-list", "--count", f"HEAD..origin/{branch}", timeout=4.0)
            if rc_c == 0 and c_out.isdigit():
                behind = int(c_out)
                result["behind_count"] = behind
                result["has_update"] = behind > 0

            if result["has_update"]:
                rc_l, l_out, _ = await _run_cmd(
                    "git", "log", "--max-count=10", "--format=%h%x1f%s%x1f%cI", f"HEAD..origin/{branch}", timeout=4.0
                )
                if rc_l == 0 and l_out:
                    for line in l_out.splitlines():
                        parts = line.split("\x1f")
                        if len(parts) >= 3:
                            result["commits"].append({"hash": parts[0], "message": parts[1], "date": parts[2]})
            return result
        else:
            result["error"] = f"git fetch failed: {err}" if err else "git fetch failed"

    # Fallback: check latest commit via public GitHub API
    try:
        async with httpx.AsyncClient(timeout=8.0, headers={"Accept": "application/vnd.github+json"}) as client:
            res = await client.get(f"https://api.github.com/repos/{_REPO_SLUG}/commits/{branch}")
            if res.status_code == 200:
                data = res.json()
                sha = (data.get("sha") or "")[:7]
                commit_obj = data.get("commit") or {}
                result["source"] = "github_api"
                result["remote_commit"] = sha
                result["remote_message"] = (commit_obj.get("message") or "").splitlines()[0]
                result["remote_date"] = (commit_obj.get("committer") or {}).get("date", "")
                if sha and info["current_commit"] != "unknown" and sha != info["current_commit"]:
                    result["has_update"] = True
                    result["behind_count"] = 1
                    result["commits"] = [{"hash": sha, "message": result["remote_message"], "date": result["remote_date"]}]
                result["error"] = None
            elif not result["error"]:
                result["error"] = f"GitHub API returned HTTP {res.status_code}"
    except Exception as e:
        if not result["error"]:
            result["error"] = str(e)

    return result


async def _delayed_systemd_restart():
    await asyncio.sleep(1.5)
    await _run_cmd("systemctl", "restart", "aba-payway", timeout=10.0)


@router.post("/api/v1/admin/apply-update", tags=["Admin — Updates"])
async def apply_app_update(user: dict = Depends(get_current_admin_user)):
    _require_full_access(user)
    if _update_lock.locked():
        raise HTTPException(status_code=409, detail="An update is already running.")

    async with _update_lock:
        info = await _get_local_version_info()
        if info["runtime"] == "docker" or not info["has_git"]:
            return {
                "ok": False,
                "requires_host_rebuild": True,
                "message": "Container/non-git deployment cannot self-update. Run 'sudo khqr 9' (or 'sudo bash host.sh --update') on the VPS host.",
                "command": "sudo khqr 9",
            }

        branch = info["branch"]
        old_commit = info["current_commit"]
        logs = []

        rc, out, err = await _run_cmd("git", "fetch", "origin", branch, timeout=20.0)
        if rc != 0:
            raise HTTPException(status_code=500, detail=f"git fetch failed: {err or out}")
        logs.append(f"Fetched origin/{branch}")

        rc, out, err = await _run_cmd("git", "pull", "--ff-only", "origin", branch, timeout=30.0)
        if rc != 0:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot fast-forward (local uncommitted edits or diverged branch): {err or out}",
            )
        logs.append(out or "Repository updated.")

        _, new_commit, _ = await _run_cmd("git", "rev-parse", "--short", "HEAD", timeout=4.0)
        deps_updated = False
        if old_commit and new_commit and old_commit != new_commit:
            rc_d, changed, _ = await _run_cmd("git", "diff", "--name-only", old_commit, new_commit, timeout=5.0)
            if rc_d == 0 and "requirements.txt" in changed.splitlines():
                logs.append("requirements.txt changed — installing updated dependencies...")
                rc_p, _, err_p = await _run_cmd(
                    sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt", timeout=180.0
                )
                if rc_p != 0:
                    raise HTTPException(status_code=500, detail=f"pip install failed: {err_p}")
                deps_updated = True
                logs.append("Dependencies updated.")

        restarting = False
        if info["runtime"] == "systemd":
            restarting = True
            logs.append("Restarting aba-payway service...")
            asyncio.create_task(_delayed_systemd_restart())
        else:
            logs.append("Done. Reloading server & UI...")

        return {
            "ok": True,
            "old_commit": old_commit,
            "new_commit": new_commit,
            "updated": old_commit != new_commit,
            "deps_updated": deps_updated,
            "restarting": restarting,
            "logs": logs,
            "message": "Update applied successfully!" if old_commit != new_commit else "Already on the latest version.",
        }


# Catch-all for custom secret admin login path (MUST stay at the very bottom of router/admin.py)
@router.api_route("/{full_path:path}", methods=["GET", "HEAD"], response_class=FileResponse, include_in_schema=False)
async def serve_custom_admin_login_path(full_path: str):
    custom_path = await get_admin_login_path()
    if not custom_path:
        raise HTTPException(status_code=404, detail="Not Found")
    req_path = "/" + full_path.strip("/")
    if req_path != custom_path:
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )
