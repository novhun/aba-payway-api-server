from fastapi import APIRouter
from schema.payment import StatusResponse

router = APIRouter(tags=["System"])


@router.get("/status", response_model=StatusResponse)
@router.head("/status", include_in_schema=False)
def get_status():
    """
    Endpoint to check the health and operational status of the API.
    """
    return {"status": "healthy", "version": "1.0.0"}


@router.get("/health")
@router.head("/health", include_in_schema=False)
def get_health():
    return {"status": "ok"}


@router.get("/api/v1/system/client-security", include_in_schema=False)
async def get_client_security():
    """Public non-sensitive UI protection flags (right-click & DevTools shortcuts)."""
    from service.fast_cache import get_security_policy
    p = await get_security_policy()
    return {
        "sec_disable_right_click": bool(p.get("sec_disable_right_click", False)),
        "sec_block_devtools": bool(p.get("sec_block_devtools", False)),
    }
