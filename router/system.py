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
