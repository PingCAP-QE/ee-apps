"""Process-wide cost read isolation; enabling it is an operator-coordinated window."""
from fastapi import HTTPException

from ci_dashboard.common.config import get_settings


def require_cost_available() -> None:
    if get_settings().cost_maintenance:
        raise HTTPException(
            status_code=503, detail="Cost data is under maintenance",
            headers={"Cache-Control": "no-store"},
        )
