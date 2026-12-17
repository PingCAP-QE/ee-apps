"""Compatibility entrypoint: Alibaba now shares the Shanghai T-3 daily policy."""
from __future__ import annotations

from datetime import datetime

from cost_insight.jobs.sync_public_billing_daily import (
    ALIBABA_POLICY,
    SHANGHAI,
    run_sync_public_billing_daily,
)

ACCOUNT_ID = '5028760335873601'
POLICY = ALIBABA_POLICY


def run_sync_alibaba_public_daily(engine, *, account_id: str, enabled: bool = False,
                                  client=None, client_factory=None, now: datetime | None = None) -> dict:
    return run_sync_public_billing_daily(engine, vendor='alibaba', account_id=account_id,
        enabled=enabled, client=client, client_factory=client_factory,
        now=now if now is not None else datetime.now(SHANGHAI))
