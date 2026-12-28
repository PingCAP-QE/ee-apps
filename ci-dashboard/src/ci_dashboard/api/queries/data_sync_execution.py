"""Bounded, in-cluster Kubernetes list reads for the read-only sync view."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

UTC = timezone.utc
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
PART_OF = "app.kubernetes.io/part-of"
APP_NAME = "app.kubernetes.io/name"
SCHEDULED_AT = "batch.kubernetes.io/cronjob-scheduled-timestamp"
BUDGET_SECONDS = 4.0
PAGE_SIZE = 100
MAX_PAGE_BYTES = 8 * 1024 * 1024
REASONS = {"BackoffLimitExceeded", "DeadlineExceeded", "CompletionsReached"}
DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


@dataclass(frozen=True)
class Binding:
    key: str
    name: str
    label: str
    args: tuple[str, ...]
    command: tuple[str, ...] = ()
    job_label: str = ""
    account_env: tuple[str, str] | None = None
    profile: tuple[str, str] | None = None


def _bindings() -> tuple[Binding, ...]:
    public = [
        ("gcp", account, account) for account in (
            "qa-kernel-test", "gcp-qa-dbaas-dev", "gcp-qa-system-testing-dev",
            "qa-infra-dev", "pingcap-testing-account",
        )
    ] + [
        ("aws", "676546228356", "aws-676546228356"),
        ("aws", "296171618728", "aws-296171618728-sync"),
        ("aws", "131464424160", "aws-131464424160"),
        ("aws", "986330900858", "aws-986330900858"),
        ("aws", "380838443567", "aws-f04"),
        ("azure", "aaa5414d-7537-4e24-99bd-a7a841221810", "azure-dev"),
    ]
    result = [Binding(
        f"cost/{vendor}/{account}", f"cost-insight-l4-{suffix}", "Sync and attribute costs",
        ("sync-public-billing-daily", "--vendor", vendor, "--account-id", account,
         "--enable-pub-billing"), ("cost-insight",), "cost-insight-public-billing-daily",
    ) for vendor, account, suffix in public]
    result.extend([
        Binding("cost/alibaba/5028760335873601", "cost-insight-sync-alibaba-billing-summary",
                "Sync and attribute costs", ("sync-alibaba-public-daily", "--account-id",
                "5028760335873601", "--enable-pub-billing"), ("cost-insight",)),
        Binding("cost/aws/946646677266", "cost-insight-sync-aws-billing-summary",
                "Sync and attribute costs", ("sync-aws-billing-summary", "--account-id",
                "946646677266", "--daily-attribution"), ("cost-insight",)),
        Binding("cost/tencent/100050658403", "cost-insight-sync-tencent-billing-summary",
                "Sync and attribute costs", ("sync-tencent-billing-summary", "--daily-attribution"),
                ("cost-insight",), account_env=("COST_INSIGHT_TENCENT_ACCOUNT_ID", "100050658403")),
    ])
    for phase, label in (("aws-plan", "Plan metric collection"), ("aws-work", "Collect machine metrics"),
                         ("tencent", "Collect machine metrics")):
        vendor = "tencent" if phase == "tencent" else "aws"
        suffix = "tencent-machine-daily" if vendor == "tencent" else phase.replace(
            "aws-", "aws-ec2-daily-")
        result.append(Binding(
            f"utilization/{vendor}/" + ("100050658403" if vendor == "tencent" else "946646677266"),
            f"cost-insight-{suffix}", label, (phase,),
            ("python", "-u", "/run/code/machine-daily.py"),
            profile=("profile", "tencent-machine-utilization-daily-profile")
            if vendor == "tencent" else None,
        ))
    for phase, label in (("publish", "Queue collection tasks"), ("drain", "Collect machine metrics")):
        result.append(Binding(
            "utilization/azure/aaa5414d-7537-4e24-99bd-a7a841221810",
            f"cost-insight-azure-utilization-daily-{phase}", label,
            ("azure-utilization-daily", "--phase", phase, "--profile", "/run/config/azure-profile.json"),
            ("cost-insight",), profile=("config", "azure-dev-utilization-daily-profile"),
        ))
    for key, command, label in (
        ("builds", "sync-builds", "Sync builds"),
        ("builds", "refresh-build-derived", "Refresh derived build data"),
        ("pr-events", "sync-pr-events", "Sync pull request events"),
        ("flaky-issues", "sync-flaky-issues", "Sync flaky test issues"),
        ("error-analysis", "archive-error-logs", "Archive error logs"),
        ("error-analysis", "analyze-errors", "Analyze errors"),
    ):
        args = (command, "--limit", "100") if command in (
            "archive-error-logs", "analyze-errors") else (command,)
        result.append(Binding(f"ci/{key}", f"ci-dashboard-{command}", label, args))
    result.append(Binding("roster", "roster-sync", "Sync teams and employees", ("sync-roster",)))
    return tuple(result)


BINDINGS = _bindings()
EXCLUDED_KEY = "cost/azure/abd27163-b965-4217-8cba-2a4c799579fe"


def _timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _field(value: str, maximum: int, *, steps: bool = False) -> set[int]:
    if value == "*":
        return set(range(maximum + 1))
    if steps and re.fullmatch(r"\*/[0-9]+", value):
        step = int(value[2:])
        if 1 <= step <= maximum + 1:
            return set(range(0, maximum + 1, step))
    if re.fullmatch(r"[0-9]+(?:,[0-9]+)*", value):
        values = {int(part) for part in value.split(",")}
        if max(values) <= maximum:
            return values
    raise ValueError("Unsupported schedule")


def _schedule_slots(cron: str, zone: str, now: datetime) -> tuple[datetime | None, datetime | None]:
    """Only the observed daily/weekday grammar; not a general cron scheduler."""
    try:
        minute, hour, day, month, weekday = cron.split()
        if day != "*" or month != "*":
            return None, None
        minutes, hours = _field(minute, 59, steps=True), _field(hour, 23, steps=True)
        weekdays = {value % 7 for value in _field(weekday, 7)}
        tz = ZoneInfo(zone)
        today = now.astimezone(tz).date()
        previous = following = None
        for offset in range(-7, 9):
            date = today + timedelta(days=offset)
            if (date.weekday() + 1) % 7 not in weekdays:
                continue
            for hour_value in sorted(hours):
                for minute_value in sorted(minutes):
                    local = datetime(date.year, date.month, date.day, hour_value, minute_value)
                    for fold in (0, 1):
                        slot = local.replace(tzinfo=tz, fold=fold).astimezone(UTC)
                        if slot.astimezone(tz).replace(tzinfo=None) != local:
                            continue  # A nonexistent local minute at a DST transition.
                        if slot <= now and (previous is None or slot > previous):
                            previous = slot
                        if slot > now and (following is None or slot < following):
                            following = slot
        return previous, following
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        return None, None


def _matches(cronjob: dict, binding: Binding) -> bool:
    metadata = cronjob.get("metadata", {})
    module = "roster" if binding.key == "roster" else (
        "ci-dashboard" if binding.key.startswith("ci/") else "cost-insight")
    if (metadata.get("name") != binding.name or metadata.get("namespace") != "apps"
            or not metadata.get("uid")
            or metadata.get("labels", {}).get(PART_OF) != module):
        return False
    template = cronjob.get("spec", {}).get("jobTemplate", {}).get("spec", {})
    return _template_matches(template.get("template", {}), binding)


def _template_matches(pod: dict, binding: Binding) -> bool:
    # Check business identity, not Kubernetes-generated selectors/defaults or image versions.
    containers = pod.get("spec", {}).get("containers", [])
    if (pod.get("metadata", {}).get("labels", {}).get(APP_NAME)
            != (binding.job_label or binding.name) or len(containers) != 1):
        return False
    container = containers[0]
    if (tuple(container.get("args", [])) != binding.args
            or tuple(container.get("command", [])) != binding.command):
        return False
    if binding.account_env:
        name, value = binding.account_env
        entries = [entry for entry in container.get("env", []) if entry.get("name") == name]
        if len(entries) != 1 or entries[0].get("value") != value or "valueFrom" in entries[0]:
            return False
    if binding.profile:
        volume_name, config_name = binding.profile
        volumes = [v for v in pod.get("spec", {}).get("volumes", [])
                   if v.get("name") == volume_name]
        if len(volumes) != 1:
            return False
        actual_name = volumes[0].get("configMap", {}).get("name", "")
        # This profile is a Kustomize generator; the hash is part of its live name.
        pattern = re.escape(config_name) + (
            r"(?:-[a-z0-9]{10})?" if volume_name == "profile" else "")
        if not isinstance(actual_name, str) or not re.fullmatch(pattern, actual_name):
            return False
    return True


def _run(job: dict, now: datetime) -> dict:
    metadata, status = job.get("metadata", {}), job.get("status", {})
    annotations = metadata.get("annotations", {})
    scheduled = _timestamp(annotations.get(SCHEDULED_AT))
    source = "manual" if annotations.get("cronjob.kubernetes.io/instantiate") == "manual" else (
        "scheduled" if scheduled and scheduled <= now else "unknown")
    terminal = [c for c in status.get("conditions", [])
                if c.get("status") == "True" and c.get("type") in ("Complete", "Failed")]
    condition = terminal[0] if len(terminal) == 1 else {}
    result = {"Complete": "success", "Failed": "failed"}.get(condition.get("type"))
    result = result or ("running" if status.get("active", 0) > 0 and not terminal else "unknown")
    started = _timestamp(status.get("startTime"))
    finished = (_timestamp(status.get("completionTime"))
                or _timestamp(condition.get("lastTransitionTime"))) if condition else None
    if finished and started and finished < started:
        finished = None
    reason = condition.get("reason")
    return {
        "name": metadata["name"], "source": source, "status": result,
        "startedAt": _iso(started), "finishedAt": _iso(finished),
        "scheduledAt": _iso(scheduled) if source == "scheduled" else None,
        "reason": reason if reason in REASONS else None,
    }


def _step(binding: Binding, cronjob: dict | None, jobs: list[dict], now: datetime,
          complete: bool) -> dict:
    step = {"name": binding.name, "label": binding.label, "cron": "", "zone": "",
            "paused": False, "nextAt": None, "status": "unknown", "active": False, "runs": []}
    if not cronjob:
        return step
    spec = cronjob.get("spec", {})
    cron, zone = spec.get("schedule", ""), spec.get("timeZone", "")
    step.update(cron=cron if isinstance(cron, str) and len(cron) <= 100 else "",
                zone=zone if isinstance(zone, str) and len(zone) <= 100 else "",
                paused=spec.get("suspend") is True)
    previous, following = _schedule_slots(step["cron"], step["zone"], now)
    ordered = [(_run(job, now), _iso(_timestamp(
        job.get("metadata", {}).get("creationTimestamp"))) or "") for job in jobs]
    ordered.sort(key=lambda item: item[0]["scheduledAt"] or item[0]["startedAt"] or item[1],
                 reverse=True)
    runs = [run for run, _ in ordered]
    step["active"] = any(job.get("status", {}).get("active", 0) > 0 for job in jobs)
    step["runs"] = runs[:14]
    if step["paused"]:
        step["status"] = "paused"
    else:
        step["nextAt"] = _iso(following)
        # Only evidence for the latest due minute can be the current scheduled result.
        latest = [r for r in runs if r["source"] == "scheduled"
                  and _timestamp(r["scheduledAt"]) == previous] if previous else []
        if complete and len(latest) == 1:
            step["status"] = latest[0]["status"]
    return step


def _row_status(steps: list[dict]) -> str:
    statuses = {step["status"] for step in steps}
    if statuses == {"paused"}:
        return "paused"
    if "failed" in statuses:
        return "failed"
    if "unknown" in statuses or "paused" in statuses:
        return "unknown"
    return "running" if "running" in statuses else "success"


def _execution_rows(cronjobs: list[dict], jobs: list[dict], now: datetime,
                    complete: bool = True) -> tuple[list[dict], bool]:
    by_name: dict[str, list[dict]] = {}
    for cronjob in cronjobs:
        by_name.setdefault(cronjob.get("metadata", {}).get("name", ""), []).append(cronjob)
    matched = {}
    partial = not complete
    for binding in BINDINGS:
        candidates = by_name.get(binding.name, [])
        if len(candidates) == 1 and _matches(candidates[0], binding):
            matched[binding.name] = candidates[0]
        else:
            partial = True
    uid_counts: dict[str, int] = {}
    for cronjob in matched.values():
        uid = cronjob["metadata"]["uid"]
        uid_counts[uid] = uid_counts.get(uid, 0) + 1
    conflicts = [name for name, cronjob in matched.items()
                 if uid_counts[cronjob["metadata"]["uid"]] != 1]
    for name in conflicts:
        del matched[name]
        partial = True
    by_uid = {job["metadata"]["uid"]: name for name, job in matched.items()}
    bindings_by_name = {binding.name: binding for binding in BINDINGS}
    grouped: dict[str, list[dict]] = {name: [] for name in matched}
    untrusted = set()
    seen = set()
    for job in jobs:
        metadata = job.get("metadata", {})
        uid, name = metadata.get("uid"), metadata.get("name", "")
        owners = [owner for owner in metadata.get("ownerReferences", [])
                  if owner.get("kind") == "CronJob" and owner.get("controller") is True
                  and owner.get("apiVersion") == "batch/v1"]
        if (not uid or uid in seen or metadata.get("namespace") != "apps"
                or not isinstance(name, str) or not DNS_NAME.fullmatch(name) or len(owners) != 1):
            continue
        owner = owners[0]
        cron_name = by_uid.get(owner.get("uid"))
        if not cron_name or owner.get("name") != cron_name:
            continue
        template = matched[cron_name]["spec"]["jobTemplate"]["spec"]["template"]
        label = template["metadata"]["labels"][APP_NAME]
        if (metadata.get("labels", {}).get(APP_NAME) != label
                or not _template_matches(job.get("spec", {}).get("template", {}),
                                         bindings_by_name[cron_name])):
            partial = True
            untrusted.add(cron_name)
            continue
        seen.add(uid)
        grouped[cron_name].append(job)
    rows: dict[str, dict] = {}
    for binding in BINDINGS:
        row = rows.setdefault(binding.key, {"key": binding.key, "steps": []})
        row["steps"].append(_step(binding, matched.get(binding.name),
                                  grouped.get(binding.name, []), now,
                                  complete and binding.name not in untrusted))
    for row in rows.values():
        row["status"] = _row_status(row["steps"])
    return [*rows.values(), {"key": EXCLUDED_KEY, "status": "excluded", "steps": []}], partial


def _check_budget(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("Execution source unavailable")
    return remaining


def _list(client: httpx.Client, resource: str, selector: str, max_items: int,
          deadline: float) -> tuple[list[dict], bool]:
    items: list[dict] = []
    continuation = ""
    for _ in range((max_items + PAGE_SIZE - 1) // PAGE_SIZE):
        params = {"labelSelector": selector, "limit": min(PAGE_SIZE, max_items - len(items))}
        if continuation:
            params["continue"] = continuation
        token = (SERVICE_ACCOUNT / "token").read_text().strip()
        if not token or len(token) > 16384 or any(c.isspace() for c in token):
            raise RuntimeError("Execution source unavailable")
        with client.stream("GET", f"/apis/batch/v1/namespaces/apps/{resource}", params=params,
                           headers={"Authorization": f"Bearer {token}"},
                           timeout=_check_budget(deadline)) as response:
            response.raise_for_status()
            payload = bytearray()
            for chunk in response.iter_bytes():
                _check_budget(deadline)
                payload.extend(chunk)
                if len(payload) > MAX_PAGE_BYTES:
                    raise RuntimeError("Execution source unavailable")
            data = json.loads(payload)
        _check_budget(deadline)
        page = data.get("items")
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise RuntimeError("Execution source unavailable")
        items.extend(page[:max_items - len(items)])
        continuation = data.get("metadata", {}).get("continue", "")
        if len(page) > params["limit"]:
            return items, False
        if not continuation:
            return items, True
        if not isinstance(continuation, str) or len(continuation) > 16384:
            raise RuntimeError("Execution source unavailable")
    return items, False


def get_execution() -> tuple[list[dict], bool]:
    """No DB, external commands, ambient kubeconfig, retries, or write requests."""
    deadline = time.monotonic() + BUDGET_SECONDS
    try:
        host = str(ipaddress.ip_address(os.environ["KUBERNETES_SERVICE_HOST"]))
        port = int(os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", "443"))
        if not 1 <= port <= 65535 or (SERVICE_ACCOUNT / "namespace").read_text().strip() != "apps":
            raise ValueError("Invalid in-cluster configuration")
        if ":" in host:
            host = f"[{host}]"
        context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
        with httpx.Client(base_url=f"https://{host}:{port}", verify=context, trust_env=False,
                          follow_redirects=False, headers={"Accept-Encoding": "identity"}) as client:
            cronjobs, cron_complete = _list(
                client, "cronjobs", f"{PART_OF} in (ci-dashboard,cost-insight,roster)", 100, deadline)
            labels = set()
            for binding in BINDINGS:
                candidates = [c for c in cronjobs if c.get("metadata", {}).get("name") == binding.name]
                if len(candidates) == 1 and _matches(candidates[0], binding):
                    labels.add(binding.job_label or binding.name)
            if not labels:
                raise RuntimeError("Execution source unavailable")
            try:
                jobs, jobs_complete = _list(
                    client, "jobs", f"{APP_NAME} in ({','.join(sorted(labels))})", 300, deadline)
            except Exception:
                jobs, jobs_complete = [], False
            result = _execution_rows(cronjobs, jobs, datetime.now(UTC),
                                     complete=cron_complete and jobs_complete)
            _check_budget(deadline)
            return result
    except Exception:
        # Kubernetes errors may contain raw response bodies, URLs or credentials.
        raise RuntimeError("Execution source unavailable") from None
