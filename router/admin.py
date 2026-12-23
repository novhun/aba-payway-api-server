import asyncio
import os
import secrets
import sys
import time
from datetime import datetime, timedelta
from typing import Optional

import httpx
import psutil
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from sqlalchemy import Float, case, cast, delete, desc, func, select

from model.api_key import ApiKey
from model.api_log import ApiLog
from model.banned_ip import BannedIp
from model.database import ADMIN_PASSWORD, ADMIN_USERNAME, async_session
from model.merchant import Merchant
from model.order import OrderTracking
from model.setting import Setting
from service.fast_cache import (
    get_cached_dropdown,
    invalidate_api_keys,
    invalidate_banned_ips,
    invalidate_dropdown,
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
        "status": m.status,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _api_key_to_dict(k) -> dict:
    return {
        "id": k.id,
        "key_value": k.key_value,
        "name": k.name,
        "description": k.description,
        "status": k.status,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }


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


async def _fetch_recent_tasks(db, limit: int = 20) -> list:
    # Exclude heavy khqr_data column
    stmt = (
        select(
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
        .order_by(desc(OrderTracking.id))
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return [_order_row_to_dict(r, include_extras=True) for r in rows]


async def _build_dashboard_payload(db) -> dict:
    summary = await _fetch_order_summary(db)

    active_merchants = (
        await db.execute(select(func.count(Merchant.code_merchant)).where(Merchant.status == "ACTIVE"))
    ).scalar() or 0

    active_api_keys = (
        await db.execute(select(func.count(ApiKey.id)).where(ApiKey.status == "ACTIVE"))
    ).scalar() or 0

    # 7-day trend (only 4 light columns within indexed updated_at window)
    now_dt = datetime.now()
    seven_days_ago = now_dt - timedelta(days=6)
    seven_days_start = datetime(seven_days_ago.year, seven_days_ago.month, seven_days_ago.day)

    trend_data = {}
    for i in range(6, -1, -1):
        d = (now_dt - timedelta(days=i)).strftime("%Y-%m-%d")
        trend_data[d] = {"date": d, "total": 0, "success": 0, "amount_usd": 0.0, "amount_khr": 0.0}

    recent_orders = (
        await db.execute(
            select(
                OrderTracking.updated_at,
                OrderTracking.status,
                OrderTracking.amount,
                OrderTracking.currency,
            ).where(OrderTracking.updated_at >= seven_days_start)
        )
    ).all()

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

    recent_tasks = await _fetch_recent_tasks(db, limit=20)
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
        "db_size_bytes": _get_db_size_bytes(),
    }


class ApiKeyCreateRequest(BaseModel):
    name: str
    description: str = ""


class ApiKeyUpdateRequest(BaseModel):
    name: str
    description: str = ""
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
    status: str = "ACTIVE"


class MerchantUpdateRequest(BaseModel):
    name: str
    description: str = ""
    merchant_logo_url: str = ""
    payment_link_khr: str
    payment_link_usd: str
    telegram_chat_id: Optional[str] = ""
    webhook_url: Optional[str] = ""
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


class TelegramGetChatsRequest(BaseModel):
    bot_token: str


class TelegramTestRequest(BaseModel):
    bot_token: str
    chat_id: str


class WebhookTestRequest(BaseModel):
    webhook_url: str


router = APIRouter()
security = HTTPBasic()


def get_current_admin(credentials: HTTPBasicCredentials = Depends(security)):
    correct_username = secrets.compare_digest(credentials.username, ADMIN_USERNAME)
    correct_password = secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (correct_username and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    return credentials.username


@router.api_route("/", methods=["GET", "HEAD"], response_class=FileResponse)
async def admin_dashboard_ui():
    return FileResponse(
        "static/index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.api_route("/favicon.ico", methods=["GET", "HEAD"], response_class=FileResponse)
async def favicon_ico():
    return FileResponse(
        "static/assets/icons/favicon.ico",
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.api_route("/apple-touch-icon.png", methods=["GET", "HEAD"], response_class=FileResponse)
async def apple_touch_icon():
    return FileResponse(
        "static/assets/icons/apple-touch-icon.png",
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@router.api_route("/manifest.webmanifest", methods=["GET", "HEAD"], response_class=FileResponse)
@router.api_route("/manifest.json", methods=["GET", "HEAD"], response_class=FileResponse)
async def pwa_manifest():
    return FileResponse(
        "static/manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.api_route("/sw.js", methods=["GET", "HEAD"], response_class=FileResponse)
async def pwa_service_worker():
    return FileResponse(
        "static/sw.js",
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/",
        },
    )


# Legacy UI v2 / v3 routes redirect strictly to UI version 1
@router.api_route("/ui/2", methods=["GET", "HEAD"])
@router.api_route("/ui/v2", methods=["GET", "HEAD"])
@router.api_route("/ui/version2", methods=["GET", "HEAD"])
@router.api_route("/v2", methods=["GET", "HEAD"])
@router.api_route("/ui/3", methods=["GET", "HEAD"])
@router.api_route("/ui/v3", methods=["GET", "HEAD"])
@router.api_route("/ui/version3", methods=["GET", "HEAD"])
@router.api_route("/v3", methods=["GET", "HEAD"])
async def redirect_legacy_ui():
    return RedirectResponse(url="/", status_code=302)


@router.get("/api/v1/admin/bootstrap")
async def get_admin_bootstrap(admin: str = Depends(get_current_admin)):
    """Single ultra-fast initial payload for instant UI startup."""
    async with async_session() as db:
        dashboard = await _build_dashboard_payload(db)
        merchants_raw = (await db.execute(select(Merchant).order_by(Merchant.created_at.desc()))).scalars().all()
        keys_raw = (await db.execute(select(ApiKey).order_by(ApiKey.created_at.desc()))).scalars().all()
        banned_raw = (await db.execute(select(BannedIp).order_by(desc(BannedIp.id)))).scalars().all()
        settings = await _fetch_settings_payload(db)

    return {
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


@router.get("/api/v1/admin/data")
async def get_admin_data(
    admin: str = Depends(get_current_admin),
    include: Optional[str] = Query(default=None, description="Comma-separated: merchants,orders,api_keys,api_logs"),
):
    parts = {p.strip() for p in include.split(",")} if include else {"merchants", "orders", "api_keys", "api_logs"}

    order_list = []
    merchant_list = []
    api_key_list = []
    api_log_list = []

    async with async_session() as db:
        if "orders" in parts:
            orders = (
                await db.execute(
                    select(
                        OrderTracking.id,
                        OrderTracking.code_merchant,
                        OrderTracking.amount,
                        OrderTracking.currency,
                        OrderTracking.merchant_name,
                        OrderTracking.status,
                        OrderTracking.tran_id,
                        OrderTracking.updated_at,
                    )
                    .order_by(desc(OrderTracking.id))
                    .limit(50)
                )
            ).all()
            order_list = [_order_row_to_dict(o) for o in orders]

        if "merchants" in parts:
            merchants = (await db.execute(select(Merchant).order_by(Merchant.created_at.desc()))).scalars().all()
            merchant_list = [_merchant_to_dict(m) for m in merchants]

        if "api_keys" in parts:
            api_keys = (await db.execute(select(ApiKey).order_by(ApiKey.created_at.desc()))).scalars().all()
            api_key_list = [_api_key_to_dict(k) for k in api_keys]

        if "api_logs" in parts:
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


@router.get("/api/v1/admin/dashboard")
async def get_admin_dashboard(admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        return await _build_dashboard_payload(db)


@router.get("/api/v1/admin/live-status")
async def get_admin_live_status(admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        recent_tasks = await _fetch_recent_tasks(db, limit=20)
        summary = await _fetch_order_summary(db)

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


@router.get("/api/v1/admin/ledger")
async def get_admin_ledger(
    admin: str = Depends(get_current_admin),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    status: Optional[str] = None,
    merchant_name: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=500, ge=1, le=2000),
):
    filters = []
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


@router.get("/api/v1/admin/analytics")
async def get_admin_analytics(
    admin: str = Depends(get_current_admin),
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    method: Optional[str] = None,
    country: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=250, ge=1, le=1000),
):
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


@router.delete("/api/v1/admin/analytics/clear")
async def clear_admin_analytics(admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        await db.execute(delete(ApiLog))
        await db.commit()
    invalidate_dropdown("analytics_countries")
    return {"message": "All API logs cleared."}


@router.get("/api/v1/admin/banned_ips")
async def list_banned_ips(admin: str = Depends(get_current_admin)):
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


@router.post("/api/v1/admin/banned_ips")
async def ban_ip(payload: BanIpRequest, admin: str = Depends(get_current_admin)):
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


@router.delete("/api/v1/admin/banned_ips/{ban_id}")
async def unban_ip(ban_id: int, admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        row = (await db.execute(select(BannedIp).where(BannedIp.id == ban_id))).scalar_one_or_none()
        if not row:
            raise HTTPException(status_code=404, detail="Banned IP record not found")
        ip = row.ip_address
        await db.delete(row)
        await db.commit()
    invalidate_banned_ips()
    return {"message": f"IP {ip} has been unbanned."}


@router.get("/api/v1/admin/settings")
async def get_settings(admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        return await _fetch_settings_payload(db)


@router.put("/api/v1/admin/settings")
async def update_settings(payload: SettingsUpdateRequest, admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        settings_dict = {
            "cors_origins": payload.cors_origins or "*",
            "telegram_bot_token": payload.telegram_bot_token or "",
            "telegram_chat_id": payload.telegram_chat_id or "",
            "telegram_enabled": "true" if payload.telegram_enabled else "false",
            "telegram_notify_success": "true" if payload.telegram_notify_success else "false",
            "telegram_notify_create": "true" if payload.telegram_notify_create else "false",
        }
        existing_rows = (await db.execute(select(Setting).where(Setting.key.in_(settings_dict.keys())))).scalars().all()
        existing_map = {s.key: s for s in existing_rows}

        for key, value in settings_dict.items():
            if key in existing_map:
                existing_map[key].value = value
            else:
                db.add(Setting(key=key, value=value))

        await db.commit()
    return {"message": "Settings updated successfully"}


@router.post("/api/v1/admin/telegram/get-chats")
async def get_telegram_chats(payload: TelegramGetChatsRequest, admin: str = Depends(get_current_admin)):
    result = await fetch_telegram_recent_chats(payload.bot_token.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to fetch chats from Telegram"))
    return result


@router.post("/api/v1/admin/telegram/test")
async def test_telegram_alert(payload: TelegramTestRequest, admin: str = Depends(get_current_admin)):
    result = await send_test_telegram_message(payload.bot_token.strip(), payload.chat_id.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to send test message"))
    return {"ok": True, "message": "Test notification sent successfully to Telegram!"}


@router.post("/api/v1/admin/telegram/sync")
async def sync_telegram_merchants(payload: TelegramGetChatsRequest, admin: str = Depends(get_current_admin)):
    from service.telegram_service import process_telegram_auto_connect
    result = await process_telegram_auto_connect(payload.bot_token.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to sync updates"))
    return result


@router.post("/api/v1/admin/merchants")
async def create_merchant(payload: MerchantCreateRequest, admin: str = Depends(get_current_admin)):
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
            status=payload.status,
        )
        db.add(new_merchant)
        await db.commit()
    invalidate_dropdown("ledger_merchants")
    return {"message": "Merchant created successfully"}


@router.put("/api/v1/admin/merchants/{code_merchant}")
async def update_merchant(code_merchant: str, payload: MerchantUpdateRequest, admin: str = Depends(get_current_admin)):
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
        merchant.status = payload.status
        await db.commit()
    invalidate_dropdown("ledger_merchants")
    return {"message": "Merchant updated successfully"}


@router.post("/api/v1/admin/webhook/test")
async def test_webhook_endpoint(payload: WebhookTestRequest, admin: str = Depends(get_current_admin)):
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


@router.post("/api/v1/admin/apikeys")
async def create_api_key(payload: ApiKeyCreateRequest, admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        new_key = ApiKey(
            key_value=f"sk_{secrets.token_urlsafe(32)}",
            name=payload.name.strip(),
            description=payload.description,
        )
        db.add(new_key)
        await db.commit()
    invalidate_api_keys()
    return {"message": "API Key created successfully"}


@router.put("/api/v1/admin/apikeys/{key_id}")
async def update_api_key(key_id: str, payload: ApiKeyUpdateRequest, admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
        if not key:
            raise HTTPException(status_code=404, detail="API Key not found")
        key.name = payload.name.strip()
        key.description = payload.description
        key.status = payload.status
        await db.commit()
    invalidate_api_keys()
    return {"message": "API Key updated"}


@router.delete("/api/v1/admin/apikeys/{key_id}")
async def delete_api_key(key_id: str, admin: str = Depends(get_current_admin)):
    async with async_session() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
        if not key:
            raise HTTPException(status_code=404, detail="API Key not found")
        await db.delete(key)
        await db.commit()
    invalidate_api_keys()
    return {"message": "API Key deleted"}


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


@router.get("/api/v1/admin/version")
async def get_app_version(admin: str = Depends(get_current_admin)):
    return await _get_local_version_info()


@router.get("/api/v1/admin/check-update")
async def check_for_update(admin: str = Depends(get_current_admin)):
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


@router.post("/api/v1/admin/apply-update")
async def apply_app_update(admin: str = Depends(get_current_admin)):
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
