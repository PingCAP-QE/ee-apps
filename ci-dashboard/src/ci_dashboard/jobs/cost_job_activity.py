"""Read-only, deadline-bounded evidence that a cost writer is still processing."""

from __future__ import annotations

import json
import os
import re
import ssl
import urllib.request
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

_TENCENT_CI_SOURCE = ("tencent", "100050658403")  # Existing allocator/refresher contract.


def active_jobs() -> list[dict]:
    """Use the existing in-cluster identity; never load developer credentials."""
    root = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    if not host:
        raise RuntimeError("Kubernetes writer state is unavailable outside the cluster")
    namespace = root.joinpath("namespace").read_text().strip()
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    request = urllib.request.Request(
        f"https://{host}:{port}/apis/batch/v1/namespaces/{namespace}/jobs",
        headers={"Authorization": "Bearer " + root.joinpath("token").read_text().strip()},
    )
    context = ssl.create_default_context(cafile=str(root / "ca.crt"))
    with urllib.request.urlopen(request, context=context, timeout=15) as response:
        return json.load(response)["items"]


def processing_job(jobs: list[dict], vendor: str, account: str, now: datetime, *, usage_date=None) -> str | None:
    """Only a matching, nonterminal writer inside its actual deadline can defer."""
    for job in jobs:
        meta, spec, status = job["metadata"], job["spec"], job.get("status", {})
        name = meta["name"]
        if not status.get("active") or any(
            c.get("status") == "True" and c.get("type") in {"Complete", "Failed", "FailureTarget"}
            for c in status.get("conditions", [])
        ):
            continue
        labels = meta.get("labels", {})
        containers = spec.get("template", {}).get("spec", {}).get("containers", [])
        command = " ".join(
            str(part)
            for c in containers
            for part in (*(c.get("command") or []), *(c.get("args") or []))
        )
        if (
            "--dry-run" in command
            or "utilization" in name
            or any(
                operation in command
                for operation in ("retry-failed-warehouse-jobs", "validate-aws-reconciliation")
            )
        ):
            continue
        if (vendor, account) == ('aws', '946646677266') and any(
            op in command for op in ('sync-pub-ci-qa-billing', 'sync-warehouse-billing-summary')
        ):
            continue  # This account retains the legacy split writer, not ordinary AWS or L4.
        daily = any(op in command for op in ('sync-public-billing-daily', 'sync-alibaba-public-daily'))
        if daily:
            from ci_dashboard.jobs.cost_source_freshness import _PUB_DAILY_ACCOUNTS
            flags = {'account-id': account}
            if 'sync-alibaba-public-daily' in command:
                if vendor != 'alibaba':
                    continue
            else:
                flags['vendor'] = vendor
            if (account not in _PUB_DAILY_ACCOUNTS.get(vendor, ()) or usage_date is None
                    or not status.get('startTime')
                    or not re.search(r'(?:^|\s)--enable-pub-billing(?=\s|$)', command)
                    or any(re.findall(rf'--{flag}(?:=|\s+)([^\s]+)', command) != [expected]
                           for flag, expected in flags.items())):
                continue
            target = datetime.fromisoformat(status['startTime'].replace('Z', '+00:00')).astimezone(
                timezone(timedelta(hours=8))).date() - timedelta(days=3)
            if not date(2026, 12, 1) <= date.fromisoformat(str(usage_date)) <= target:
                continue
        if 'sync-pub-ci-qa-billing' in command:
            # Manifest-only or wrong-day activity is not evidence for this account-day.
            required = {
                'vendor': vendor, 'account-id': account,
                'usage-date': str(usage_date) if usage_date is not None else None,
            }
            if not re.search(r'(?:^|\s)--enable-pub-billing(?=\s|$)', command) or any(
                expected is None or re.findall(rf'--{flag}(?:=|\s+)([^\s]+)', command) != [expected]
                for flag, expected in required.items()
            ):
                continue
        owned = labels.get("managed-by") == "gke-batched-data-rebuild"
        writer = owned or (
            "cost-insight" in name
            and any(
                word in name for word in ("sync", "refresh", "allocate", "materialize", "retry")
            )
        )
        if not writer:
            continue
        scope = labels.get("source", "")
        supported = ("gcp", "aws", "azure", "alibaba", "tencent")
        choices = "|".join(supported)
        explicit = set(re.findall(rf"--vendor(?:=|\s+)[\"']?({choices})(?=[\"'\s]|$)", command))
        operations = set(re.findall(rf"(?:sync|allocate|refresh)-({choices})-", command))
        command_vendors = explicit or operations
        global_writer = any(
            op in command
            for op in ("refresh-cost-attribution-from-summary", "materialize-resource-serving")
        )
        registry_wide = global_writer and not command_vendors and "--vendor" not in command
        if command_vendors:
            vendors = command_vendors
        elif registry_wide:
            vendors = set(supported)
        else:
            # Executable scope > Job name > advisory source label. Never union
            # stale labels into a stronger vendor scope.
            vendors = set()
            for evidence in (name, scope):
                vendors = {
                    v for v in supported if re.search(rf"(?:^|[-_/\s]){v}(?:[-_/\s]|$)", evidence)
                }
                if vendors:
                    break
        if vendor not in vendors:
            continue
        if (
            "allocate-tencent-ci-cost" in f"{name} {command}"
            and (vendor, account) != _TENCENT_CI_SOURCE
        ):
            continue  # This allocator has one fixed source, not every Tencent account.
        if (vendor, account) == _TENCENT_CI_SOURCE and (
            "refresh-cost-attribution-from-summary" in command
            and not any(
                op in command
                for op in (
                    "materialize-resource-serving",
                    "sync-tencent-billing-summary",
                    "allocate-tencent-ci-cost",
                )
            )
        ):
            continue  # The existing generic refresher explicitly excludes Tencent CI.
        accounts, importer_accounts = set(), set()
        tencent_importer = "sync-tencent-billing-summary" in command or (
            not command_vendors and not global_writer and "sync-tencent-billing-summary" in name
        )
        for container in containers:
            tokens = [*(container.get("command") or []), *(container.get("args") or [])]
            # Shell/Python scripts may discover accounts dynamically. A fallback
            # env account is not proof of scope for registry-driven importers.
            if (
                tokens
                and not any("\n" in token for token in tokens)
                and not any(
                    token.rsplit("/", 1)[-1] in {"sh", "bash", "python", "python3"}
                    for token in (container.get("command") or [])
                )
            ):
                for index, token in enumerate(tokens):
                    if token == "--account-id" and index + 1 < len(tokens):
                        accounts.add(tokens[index + 1])
                    elif token.startswith("--account-id="):
                        accounts.add(token.split("=", 1)[1])
            if vendor == "tencent" and tencent_importer:
                for env in container.get("env", []):
                    if env["name"] == "COST_INSIGHT_TENCENT_ACCOUNT_ID" and env.get("value"):
                        importer_accounts.add(env["value"])
        accounts = accounts or importer_accounts
        if not accounts and not registry_wide and scope.startswith(vendor + "-"):
            accounts.add(scope[len(vendor) + 1 :])
        if owned and not accounts and not registry_wide:
            continue  # Unscoped manual activity cannot stand in for a matching writer.
        if tencent_importer and not accounts:
            continue  # Tencent's importer is configured-account, not registry-wide.
        if accounts and account not in accounts:
            continue
        deadline, start = spec.get("activeDeadlineSeconds"), status.get("startTime")
        if not isinstance(deadline, int) or deadline <= 0 or not start:
            continue  # Unknown or unbounded activity must never hide an anomaly.
        started = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(UTC)
        if started <= now < started + timedelta(seconds=deadline):
            return name
    return None
