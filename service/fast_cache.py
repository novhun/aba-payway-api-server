import time
from typing import Dict, Set, Optional, Tuple, List
from sqlalchemy import select
from model.database import async_session
from model.api_key import ApiKey
from model.banned_ip import BannedIp
from model.setting import Setting

# In-memory caches to keep middleware, auth, and admin endpoints sub-millisecond
_banned_ips: Set[str] = set()
_banned_ips_loaded_at: Optional[float] = None
_BANNED_TTL = 60.0

# Maps key_value -> {"id": str, "name": str, "status": str, "allowed_merchants": List[str], "owner_username": str}
_api_keys: Dict[str, dict] = {}
_api_keys_loaded_at: Optional[float] = None
_API_KEYS_TTL = 30.0


def _parse_csv_codes(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    seen = set()
    out = []
    for part in str(raw).split(","):
        c = part.strip()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out

# Maps ip -> (country, expires_at)
_ip_geo_cache: Dict[str, Tuple[str, float]] = {}
_IP_GEO_TTL = 3600.0 * 6  # 6 hours

# Short-lived cache for distinct filter dropdowns
_dropdown_cache: Dict[str, Tuple[List[str], float]] = {}
_DROPDOWN_TTL = 10.0


async def is_ip_banned(ip: str) -> bool:
    global _banned_ips, _banned_ips_loaded_at
    if not ip or ip == "Unknown":
        return False
    now = time.monotonic()
    if _banned_ips_loaded_at is None or (now - _banned_ips_loaded_at) > _BANNED_TTL:
        async with async_session() as db:
            res = await db.execute(select(BannedIp.ip_address))
            _banned_ips = {row[0] for row in res.all() if row[0]}
            _banned_ips_loaded_at = now
    return ip in _banned_ips


def invalidate_banned_ips():
    global _banned_ips_loaded_at
    _banned_ips_loaded_at = None


async def _ensure_api_keys_loaded():
    global _api_keys, _api_keys_loaded_at
    now = time.monotonic()
    if _api_keys_loaded_at is None or (now - _api_keys_loaded_at) > _API_KEYS_TTL:
        async with async_session() as db:
            res = await db.execute(
                select(
                    ApiKey.key_value,
                    ApiKey.id,
                    ApiKey.name,
                    ApiKey.status,
                    ApiKey.allowed_merchants,
                    ApiKey.owner_username,
                )
            )
            _api_keys = {
                row[0]: {
                    "id": row[1],
                    "key_value": row[0],
                    "name": row[2],
                    "status": row[3],
                    "allowed_merchants": _parse_csv_codes(row[4]),
                    "owner_username": row[5] or "",
                }
                for row in res.all()
                if row[0]
            }
            _api_keys_loaded_at = now


async def get_api_key_info(key_value: str) -> Optional[dict]:
    if not key_value:
        return None
    await _ensure_api_keys_loaded()
    entry = _api_keys.get(key_value)
    if not entry:
        return None
    return {
        **entry,
        "allowed_merchants": list(entry["allowed_merchants"]),
    }


async def get_api_key_name(key_value: str) -> Optional[str]:
    entry = await get_api_key_info(key_value)
    return entry["name"] if entry else None


async def is_api_key_active(key_value: str) -> bool:
    entry = await get_api_key_info(key_value)
    return bool(entry and entry["status"] == "ACTIVE")


def invalidate_api_keys():
    global _api_keys_loaded_at
    _api_keys_loaded_at = None


def get_cached_ip_country(ip: str) -> Optional[str]:
    entry = _ip_geo_cache.get(ip)
    if not entry:
        return None
    country, expires_at = entry
    if time.monotonic() > expires_at:
        _ip_geo_cache.pop(ip, None)
        return None
    return country


def set_cached_ip_country(ip: str, country: str):
    if len(_ip_geo_cache) > 5000:
        _ip_geo_cache.clear()
    _ip_geo_cache[ip] = (country, time.monotonic() + _IP_GEO_TTL)


def get_cached_dropdown(key: str) -> Optional[List[str]]:
    entry = _dropdown_cache.get(key)
    if not entry:
        return None
    values, expires_at = entry
    if time.monotonic() > expires_at:
        _dropdown_cache.pop(key, None)
        return None
    return values


def set_cached_dropdown(key: str, values: List[str]):
    _dropdown_cache[key] = (values, time.monotonic() + _DROPDOWN_TTL)


def invalidate_dropdown(key: Optional[str] = None):
    if key:
        _dropdown_cache.pop(key, None)
    else:
        _dropdown_cache.clear()


# Cached HTTP security headers & allowed methods policy (enforced in middleware + Nginx)
_DEFAULT_ALLOWED_METHODS = ["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"]
_sec_policy_cache: Optional[dict] = None
_sec_policy_loaded_at: Optional[float] = None
_SEC_POLICY_TTL = 15.0

_SEC_POLICY_KEYS = (
    "sec_headers_enabled",
    "sec_hsts_enabled",
    "sec_hide_server",
    "sec_block_methods",
    "sec_block_sensitive",
    "sec_allowed_methods",
    "sec_disable_right_click",
    "sec_block_devtools",
)


def parse_allowed_methods(raw: Optional[str]) -> List[str]:
    valid = {"GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"}
    if not raw:
        return list(_DEFAULT_ALLOWED_METHODS)
    out = []
    for part in str(raw).upper().split(","):
        m = part.strip()
        if m in valid and m not in out:
            out.append(m)
    return out or list(_DEFAULT_ALLOWED_METHODS)


async def get_security_policy() -> dict:
    global _sec_policy_cache, _sec_policy_loaded_at
    now = time.monotonic()
    if _sec_policy_cache is not None and _sec_policy_loaded_at is not None and (now - _sec_policy_loaded_at) < _SEC_POLICY_TTL:
        return _sec_policy_cache

    try:
        async with async_session() as db:
            rows = (await db.execute(select(Setting).where(Setting.key.in_(_SEC_POLICY_KEYS)))).scalars().all()
            smap = {r.key: r.value for r in rows}
    except Exception:
        smap = {}

    policy = {
        "sec_headers_enabled": smap.get("sec_headers_enabled", "true").lower() == "true",
        "sec_hsts_enabled": smap.get("sec_hsts_enabled", "false").lower() == "true",
        "sec_hide_server": smap.get("sec_hide_server", "true").lower() == "true",
        "sec_block_methods": smap.get("sec_block_methods", "true").lower() == "true",
        "sec_block_sensitive": smap.get("sec_block_sensitive", "true").lower() == "true",
        "sec_allowed_methods": parse_allowed_methods(smap.get("sec_allowed_methods")),
        "sec_disable_right_click": smap.get("sec_disable_right_click", "false").lower() == "true",
        "sec_block_devtools": smap.get("sec_block_devtools", "false").lower() == "true",
    }
    _sec_policy_cache = policy
    _sec_policy_loaded_at = now
    return policy


def invalidate_security_policy():
    global _sec_policy_cache, _sec_policy_loaded_at
    _sec_policy_cache = None
    _sec_policy_loaded_at = None


# Cached custom admin login path ("" = default "/" and "/login")
_login_path_cache: Optional[str] = None
_login_path_loaded_at: Optional[float] = None
_LOGIN_PATH_TTL = 15.0


async def get_admin_login_path() -> str:
    global _login_path_cache, _login_path_loaded_at
    now = time.monotonic()
    if _login_path_cache is not None and _login_path_loaded_at is not None and (now - _login_path_loaded_at) < _LOGIN_PATH_TTL:
        return _login_path_cache
    try:
        async with async_session() as db:
            row = (await db.execute(select(Setting).where(Setting.key == "admin_login_path"))).scalar_one_or_none()
            val = (row.value or "").strip() if row else ""
    except Exception:
        val = ""
    _login_path_cache = val
    _login_path_loaded_at = now
    return val


def invalidate_admin_login_path():
    global _login_path_cache, _login_path_loaded_at
    _login_path_cache = None
    _login_path_loaded_at = None
