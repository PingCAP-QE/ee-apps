from __future__ import annotations

import os
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ci_dashboard.api.dependencies import get_engine
from ci_dashboard.api.queries import utilization as queries

router = APIRouter(prefix="/api/v1/utilization", tags=["utilization"])


def utilization_allowed(request: Request) -> bool:
    email = getattr(request.state, "verified_company_email", None)
    allowlist = os.environ.get("CI_DASHBOARD_UTILIZATION_ALLOWED_EMAILS", "")
    return bool(email and email in {entry.strip().lower() for entry in allowlist.split(",")})


def require_utilization_access(allowed: bool = Depends(utilization_allowed)) -> None:
    if not allowed:
        raise HTTPException(status_code=403, detail="resource utilization access required")


# Keep the capability check separate from the protected endpoints. It never opens a DB connection.
@router.get("/access")
def access(allowed: bool = Depends(utilization_allowed)) -> dict:
    return {"allowed": allowed and queries.is_enabled()}


protected_router = APIRouter(dependencies=[Depends(require_utilization_access)])


def utilization_engine() -> Engine | None:
    # Disabled deployments need neither the migration nor a configured cost database.
    if not queries.is_enabled():
        return None
    try:
        return get_engine()
    except (SQLAlchemyError, ValueError):
        return None


def _call(request: Request, function, engine, **params) -> dict:
    if set(request.query_params) - set(params):
        raise HTTPException(status_code=422, detail="unsupported utilization filter")
    try:
        return function(engine, **params)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


@protected_router.get("/daily")
def daily(
    request: Request,
    start_date: date | None = None,
    end_date: date | None = None,
    kind: Literal["machine", "workload"] = "machine",
    account_id: str = Query(queries.ACCOUNT_ID, max_length=36),
    machine_id: str | None = Query(None, max_length=512),
    region: str | None = Query(None, max_length=512),
    cluster_id: str | None = Query(None, max_length=512),
    resource_class: Literal["cvm", "tke_native", "ec2", "azure_vm", "azure_vmss"] | None = None,
    label_key: str | None = Query(None, max_length=64),
    label_value: str | None = Query(None, max_length=512),
    group_by: str | None = Query(None, max_length=64),
    page: int = Query(1, ge=1, le=1000),
    page_size: int = Query(50, ge=1, le=100),
    sort_by: Literal["cpu_avg", "cpu_peak"] | None = None,
    sort_direction: Literal["asc", "desc"] | None = None,
    include_review_summary: bool = False,
    focus_only: bool = False,
    engine: Engine | None = Depends(utilization_engine),
) -> dict:
    return _call(
        request, queries.get_daily, engine, start_date=start_date, end_date=end_date,
        kind=kind, account_id=account_id, machine_id=machine_id, region=region,
        cluster_id=cluster_id, resource_class=resource_class,
        label_key=label_key, label_value=label_value, group_by=group_by,
        page=page, page_size=page_size, sort_by=sort_by, sort_direction=sort_direction,
        include_review_summary=include_review_summary, focus_only=focus_only,
    )


@protected_router.get("/aws-ec2/daily")
def aws_ec2_daily(
    request: Request,
    start_date: date | None = None,
    end_date: date | None = None,
    instance_id: str | None = Query(None, max_length=64),
    region: str | None = Query(None, max_length=64),
    page: int = Query(1, ge=1, le=1000),
    page_size: int = Query(50, ge=1, le=100),
    engine: Engine | None = Depends(utilization_engine),
) -> dict:
    return _call(
        request, queries.get_aws_ec2_daily, engine, start_date=start_date, end_date=end_date,
        instance_id=instance_id, region=region, page=page, page_size=page_size,
    )


@protected_router.get("/machine-report")
def machine_report(
    request: Request,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: str = Query(queries.ACCOUNT_ID, max_length=36),
    engine: Engine | None = Depends(utilization_engine),
) -> dict:
    return _call(request, queries.get_machine_report, engine,
                 start_date=start_date, end_date=end_date, account_id=account_id)


@protected_router.get("/machine-metadata")
def machine_metadata(
    request: Request,
    account_id: str = Query(..., max_length=32),
    usage_date: date = Query(...),
    machine_id: str = Query(..., min_length=1, max_length=255),
    region: str = Query(..., min_length=1, max_length=64),
    cluster_id: str = Query("", max_length=128),
    engine: Engine | None = Depends(utilization_engine),
) -> dict:
    return _call(request, queries.get_machine_metadata, engine, account_id=account_id, usage_date=usage_date,
                 machine_id=machine_id, region=region, cluster_id=cluster_id)


@protected_router.get("/status")
def status(
    request: Request,
    account_id: str = Query(queries.ACCOUNT_ID, max_length=36),
    engine: Engine | None = Depends(utilization_engine),
) -> dict:
    return _call(request, queries.get_status, engine, account_id=account_id)


router.include_router(protected_router)
