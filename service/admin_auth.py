import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
import urllib.parse
from typing import Dict, List, Optional

from sqlalchemy import func, select

from model.admin_user import AdminUser
from model.database import ADMIN_PASSWORD, ADMIN_USERNAME, async_session
from model.setting import Setting

_PBKDF2_ITERATIONS = 260_000
_SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 days

_COMMON_WEAK_PASSWORDS = {
    "admin", "admin123", "admin1234", "administrator", "password", "password123",
    "pass1234", "1234", "12345", "123456", "1234567", "12345678", "123456789",
    "1234567890", "qwerty", "qwerty123", "root", "test", "test123", "letmein",
    "welcome", "default", "changeme", "payway", "khqr", "khqrpay", "abc123",
    "0000", "000000", "00000000", "1111", "111111", "11111111", "manager",
}

# Short-lived in-memory cache of username -> profile dict
_admin_cache: Dict[str, dict] = {}
_admin_cache_loaded_at: Optional[float] = None
_ADMIN_CACHE_TTL = 5.0
_session_secret_cache: Optional[str] = None


def parse_assigned_merchants(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    seen = set()
    out = []
    for part in str(raw).split(","):
        code = part.strip()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def serialize_assigned_merchants(codes: Optional[List[str]]) -> str:
    if not codes:
        return ""
    return ",".join(parse_assigned_merchants(",".join(codes)))


def get_allowed_merchant_codes(user: dict) -> Optional[List[str]]:
    """
    Returns None when user can access ALL merchants (SUPERADMIN only).
    For non-SUPERADMIN (ADMIN), returns strictly the assigned merchant codes
    ([] means NO merchants visible — deny by default).
    """
    if not user:
        return []
    if str(user.get("role", "")).upper() == "SUPERADMIN":
        return None
    return list(user.get("assigned_merchants") or [])


def get_allowed_api_key_ids(user: dict) -> Optional[List[str]]:
    """
    Returns None when user can access ALL API keys (SUPERADMIN only).
    For non-SUPERADMIN (ADMIN), returns strictly the assigned API key IDs
    ([] means NO API keys visible — deny by default).
    """
    if not user:
        return []
    if str(user.get("role", "")).upper() == "SUPERADMIN":
        return None
    return list(user.get("assigned_api_keys") or [])


def is_restricted_admin(user: dict) -> bool:
    if not user:
        return True
    return str(user.get("role", "")).upper() != "SUPERADMIN"


# ------------------------------------------------------------------------------
# Password Hashing & Strength Check
# ------------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    try:
        algo, iters_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iters)
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def evaluate_password_strength(password: str, username: str = "") -> dict:
    """
    Checks password strength and returns:
    {"is_weak": bool, "score": 0..4, "reasons": List[str]}
    """
    pw = password or ""
    pw_low = pw.strip().lower()
    uname_low = (username or "").strip().lower()
    reasons: List[str] = []

    if len(pw) < 8:
        reasons.append("Password is shorter than 8 characters")
    if pw_low in _COMMON_WEAK_PASSWORDS:
        reasons.append("Common or default password")
    if uname_low and (pw_low == uname_low or (len(uname_low) >= 3 and uname_low in pw_low)):
        reasons.append("Contains or matches username")
    if pw and len(set(pw)) <= 2:
        reasons.append("Too many repeated characters")

    has_lower = bool(re.search(r"[a-z]", pw))
    has_upper = bool(re.search(r"[A-Z]", pw))
    has_digit = bool(re.search(r"[0-9]", pw))
    has_sym = bool(re.search(r"[^a-zA-Z0-9]", pw))
    classes = sum([has_lower, has_upper, has_digit, has_sym])

    if classes < 2:
        reasons.append("Mix letters with numbers or symbols")

    score = 0
    if len(pw) >= 8:
        score += 1
    if len(pw) >= 12:
        score += 1
    if classes >= 3:
        score += 1
    if has_sym and classes >= 3 and len(pw) >= 10:
        score += 1
    if pw_low in _COMMON_WEAK_PASSWORDS or (uname_low and pw_low == uname_low):
        score = 0

    is_weak = len(reasons) > 0
    return {"is_weak": is_weak, "score": min(score, 4), "reasons": reasons}


# ------------------------------------------------------------------------------
# RFC 6238 TOTP Two-Factor Authentication (pure stdlib, zero extra deps)
# ------------------------------------------------------------------------------
def generate_totp_secret() -> str:
    """Generates a 160-bit Base32 TOTP secret (compatible with Google Authenticator, Authy, 1Password)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def get_totp_uri(secret: str, username: str, issuer: str = "KHQR PAY") -> str:
    label = urllib.parse.quote(f"{issuer}:{username}", safe=":")
    q_issuer = urllib.parse.quote(issuer)
    return f"otpauth://totp/{label}?secret={secret}&issuer={q_issuer}&algorithm=SHA1&digits=6&period=30"


def _totp_at(secret: str, counter: int, digits: int = 6) -> str:
    s = (secret or "").strip().upper().replace(" ", "")
    padding = "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s + padding, casefold=True)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code_int).zfill(digits)


def verify_totp_code(secret: str, code: str, window: int = 1) -> bool:
    if not secret or not code:
        return False
    clean = re.sub(r"\s+", "", str(code))
    if not re.fullmatch(r"\d{6}", clean):
        return False
    try:
        now_counter = int(time.time() // 30)
        for delta in range(-window, window + 1):
            if hmac.compare_digest(_totp_at(secret, now_counter + delta), clean):
                return True
    except Exception:
        return False
    return False


# ------------------------------------------------------------------------------
# HMAC-Signed Session Tokens (survives reloads, invalidated on password/2FA change)
# ------------------------------------------------------------------------------
async def _get_session_secret() -> str:
    global _session_secret_cache
    if _session_secret_cache:
        return _session_secret_cache
    async with async_session() as db:
        row = (await db.execute(select(Setting).where(Setting.key == "_session_secret"))).scalar_one_or_none()
        if row and row.value:
            _session_secret_cache = row.value
            return _session_secret_cache
        secret = secrets.token_urlsafe(48)
        db.add(Setting(key="_session_secret", value=secret))
        await db.commit()
        _session_secret_cache = secret
        return secret


def _user_stamp(entry: dict) -> str:
    enabled = int(entry.get("totp_enabled", 0))
    active_secret = entry.get("totp_secret", "") if enabled else ""
    raw = f"{entry.get('password_hash', '')}|{enabled}|{active_secret}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


async def create_session_token(username: str) -> str:
    await _ensure_admin_cache()
    entry = _admin_cache.get(username)
    if not entry:
        raise ValueError("User not found")
    secret = await _get_session_secret()
    exp = int(time.time()) + _SESSION_TTL_SECONDS
    stamp = _user_stamp(entry)
    payload_raw = f"{username}\n{exp}\n{stamp}".encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"kp1.{payload_b64}.{sig}"


async def verify_session_token(token: str) -> Optional[dict]:
    if not token or not token.startswith("kp1."):
        return None
    parts = token.split(".", 2)
    if len(parts) != 3:
        return None
    _, payload_b64, sig = parts
    try:
        secret = await _get_session_secret()
        expected = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * ((4 - len(payload_b64) % 4) % 4)
        decoded = base64.urlsafe_b64decode(payload_b64 + pad).decode("utf-8")
        uname, exp_str, stamp = decoded.split("\n", 2)
        if int(exp_str) < int(time.time()):
            return None
    except Exception:
        return None

    await _ensure_admin_cache()
    entry = _admin_cache.get(uname)
    if not entry or entry["status"] != "ACTIVE":
        return None
    if not hmac.compare_digest(stamp, _user_stamp(entry)):
        return None
    return _entry_to_user_dict(uname, entry)


def _entry_to_user_dict(uname: str, entry: dict) -> dict:
    return {
        "username": uname,
        "role": entry["role"],
        "assigned_merchants": list(entry["assigned_merchants"]),
        "assigned_api_keys": list(entry["assigned_api_keys"]),
        "is_weak_password": bool(entry.get("is_weak_password", 0)),
        "totp_enabled": bool(entry.get("totp_enabled", 0)),
    }


def invalidate_admin_cache():
    global _admin_cache_loaded_at
    _admin_cache_loaded_at = None


async def _ensure_admin_cache():
    global _admin_cache, _admin_cache_loaded_at
    now = time.monotonic()
    if _admin_cache_loaded_at is None or (now - _admin_cache_loaded_at) > _ADMIN_CACHE_TTL:
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(
                        AdminUser.username,
                        AdminUser.password_hash,
                        AdminUser.status,
                        AdminUser.role,
                        AdminUser.assigned_merchants,
                        AdminUser.assigned_api_keys,
                        AdminUser.is_weak_password,
                        AdminUser.totp_secret,
                        AdminUser.totp_enabled,
                    )
                )
            ).all()
            _admin_cache = {
                u: {
                    "password_hash": h,
                    "status": s,
                    "role": (r or "ADMIN").upper(),
                    "assigned_merchants": parse_assigned_merchants(am),
                    "assigned_api_keys": parse_assigned_merchants(ak),
                    "is_weak_password": int(wp or 0),
                    "totp_secret": ts or "",
                    "totp_enabled": int(te or 0),
                }
                for u, h, s, r, am, ak, wp, ts, te in rows
                if u
            }
            _admin_cache_loaded_at = now


async def seed_default_admin_if_empty():
    """Seeds the initial .env admin account into admin_user table if table is empty."""
    async with async_session() as db:
        count = (await db.execute(select(func.count(AdminUser.id)))).scalar() or 0
        if count == 0 and ADMIN_USERNAME and ADMIN_PASSWORD:
            uname = ADMIN_USERNAME.strip()
            weak = 1 if evaluate_password_strength(ADMIN_PASSWORD, uname)["is_weak"] else 0
            db.add(
                AdminUser(
                    username=uname,
                    password_hash=hash_password(ADMIN_PASSWORD),
                    role="SUPERADMIN",
                    status="ACTIVE",
                    assigned_merchants="",
                    assigned_api_keys="",
                    is_weak_password=weak,
                    totp_secret="",
                    totp_enabled=0,
                )
            )
            await db.commit()
            invalidate_admin_cache()
            print(f"LOG: [Auth] Seeded initial database admin user '{uname}' (weak_password={bool(weak)}).")


async def _persist_weak_password_flag(uname: str, weak_int: int):
    try:
        async with async_session() as db:
            row = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
            if row and int(row.is_weak_password or 0) != weak_int:
                row.is_weak_password = weak_int
                await db.commit()
                if uname in _admin_cache:
                    _admin_cache[uname]["is_weak_password"] = weak_int
    except Exception:
        pass


async def verify_admin_user(username: str, password: str, check_totp: bool = False, otp_code: str = "") -> Optional[dict]:
    """
    Verifies admin credentials and returns user profile dict.
    Also updates is_weak_password flag in DB automatically on valid login.
    If check_totp=True and user has 2FA enabled, returns dict with _totp_status='required'|'invalid'|'ok'.
    """
    uname = (username or "").strip()
    if not uname or not password:
        return None

    await _ensure_admin_cache()
    if uname in _admin_cache:
        entry = _admin_cache[uname]
        if entry["status"] != "ACTIVE":
            return None
        if not verify_password(password, entry["password_hash"]):
            return None

        strength = evaluate_password_strength(password, uname)
        weak_int = 1 if strength["is_weak"] else 0
        if int(entry.get("is_weak_password", 0)) != weak_int:
            await _persist_weak_password_flag(uname, weak_int)
            entry["is_weak_password"] = weak_int

        user = _entry_to_user_dict(uname, entry)
        user["password_strength"] = strength
        if check_totp and entry.get("totp_enabled"):
            if not otp_code:
                user["_totp_status"] = "required"
            elif verify_totp_code(entry.get("totp_secret", ""), otp_code):
                user["_totp_status"] = "ok"
            else:
                user["_totp_status"] = "invalid"
        else:
            user["_totp_status"] = "ok"
        return user

    # Fallback to .env only when DB admin_user table is empty
    if not _admin_cache:
        ok_u = secrets.compare_digest(uname, ADMIN_USERNAME)
        ok_p = secrets.compare_digest(password, ADMIN_PASSWORD)
        if ok_u and ok_p:
            strength = evaluate_password_strength(password, uname)
            return {
                "username": uname,
                "role": "SUPERADMIN",
                "assigned_merchants": [],
                "assigned_api_keys": [],
                "is_weak_password": strength["is_weak"],
                "totp_enabled": False,
                "password_strength": strength,
                "_totp_status": "ok",
            }

    return None


async def verify_admin_credentials(username: str, password: str) -> Optional[str]:
    user = await verify_admin_user(username, password)
    return user["username"] if user else None
