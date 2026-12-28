from fastapi import Security, HTTPException, status
from fastapi.security import APIKeyHeader
from service.fast_cache import get_api_key_info

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def verify_api_key(api_key: str = Security(api_key_header)) -> dict:
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Key",
        )
    info = await get_api_key_info(api_key)
    if not info or info.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Key",
        )
    return info


def ensure_api_key_merchant_access(key_info: dict, code_merchant: str):
    """
    Protects merchants from being accessed by API keys scoped to other merchants.
    Empty allowed_merchants is allowed only for global SUPERADMIN/legacy keys.
    """
    allowed = (key_info or {}).get("allowed_merchants") or []
    if allowed and code_merchant not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"This API Key is not authorized for merchant '{code_merchant}'.",
        )
