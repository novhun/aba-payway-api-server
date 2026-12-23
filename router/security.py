from fastapi import Security, HTTPException, status
from fastapi.security import APIKeyHeader
from service.fast_cache import is_api_key_active

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

async def verify_api_key(api_key: str = Security(api_key_header)):
    if not api_key or not await is_api_key_active(api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Key",
        )
    return api_key
