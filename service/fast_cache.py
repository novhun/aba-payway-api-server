import time
from typing import Dict, Set, Optional, Tuple, List
from sqlalchemy import select
from model.database import async_session
from model.api_key import ApiKey
from model.banned_ip import BannedIp

# In-memory caches to keep middleware, auth, and admin endpoints sub-millisecond
_banned_ips: Set[str] = set()
_banned_ips_loaded_at: Optional[float] = None
_BANNED_TTL = 60.0

# Maps key_value -> (name, status)
_api_keys: Dict[str, Tuple[str, str]] = {}
_api_keys_loaded_at: Optional[float] = None
_API_KEYS_TTL = 30.0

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
            res = await db.execute(select(ApiKey.key_value, ApiKey.name, ApiKey.status))
            _api_keys = {row[0]: (row[1], row[2]) for row in res.all() if row[0]}
            _api_keys_loaded_at = now


async def get_api_key_name(key_value: str) -> Optional[str]:
    if not key_value:
        return None
    await _ensure_api_keys_loaded()
    entry = _api_keys.get(key_value)
    return entry[0] if entry else None


async def is_api_key_active(key_value: str) -> bool:
    if not key_value:
        return False
    await _ensure_api_keys_loaded()
    entry = _api_keys.get(key_value)
    return bool(entry and entry[1] == "ACTIVE")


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
