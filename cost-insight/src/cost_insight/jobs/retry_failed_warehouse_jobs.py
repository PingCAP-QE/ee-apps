"""One delayed, recovery-only Job for the latest ordinary AWS scheduled failure."""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from pymysql.err import OperationalError

from cost_insight.common.db_retry import is_transport_disconnect
from cost_insight.jobs import state_store
from cost_insight.jobs.job_keys import source_job_name
from cost_insight.jobs.sync_warehouse_billing_summary import _resume_progress
from cost_insight.jobs.warehouse_recovery import _NoRedirect, _valid_name, _valid_uid

CRONJOB = "cost-insight-sync-aws-warehouse-summary"
_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Kubernetes timestamps must include a timezone")
    return parsed.astimezone(UTC)


def _terminal(job, kind):
    return next((c for c in job.get("status", {}).get("conditions", [])
                 if c.get("type") == kind and c.get("status") == "True"), None)


def _accounts(parent):
    pod = parent["spec"]["template"]["spec"]
    containers = pod.get("containers", [])
    if (len(containers) != 1 or pod.get("initContainers")
            or containers[0].get("command") != ["cost-insight"]):
        raise ValueError("Unsupported ordinary AWS parent command")
    args = containers[0].get("args", [])
    tail = args[3:]
    accounts = tail[1::2]
    if (args[:3] != ["sync-warehouse-billing-summary", "--vendor", "aws"]
            or not tail or len(tail) % 2 or any(k != "--account-id" for k in tail[::2])
            or len(set(accounts)) != len(accounts)
            or any(not re.fullmatch(r"[0-9]{12}", a) for a in accounts)
            or any(a in {"380838443567", "946646677266"} for a in accounts)):
        raise ValueError("Unsupported ordinary AWS parent account scope")
    return accounts


def _disconnect(error):
    if not isinstance(error, str) or not error.startswith("OperationalError("):
        return False
    code = re.search(r"\((2006|2013),\s*['\"]", error)
    return bool(code and is_transport_disconnect(OperationalError(int(code[1]), error)))


def run_retry_failed_warehouse_jobs(engine, *, api, image: str, now=None):
    """Inspect without DB writes; Kubernetes' deterministic Job name fences creation.

    Recovery Jobs are owned by the original Job and have no independent TTL: the
    deduplication object must outlive its parent, including failed recovery runs.
    """
    if not re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("Recovery requires an immutable image digest")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("Inspection time must include a timezone")
    cron = api.get_cronjob(CRONJOB)
    if cron is None or cron["spec"].get("suspend") or cron["metadata"].get("deletionTimestamp"):
        return {"status": "skipped", "reason": "cronjob_missing_or_suspended"}
    jobs = api.list_jobs()
    scheduled = [j for j in jobs if any(
        o.get("kind") == "CronJob" and o.get("name") == CRONJOB
        and o.get("uid") == cron["metadata"]["uid"]
        for o in j["metadata"].get("ownerReferences", [])
    ) and j["metadata"].get("annotations", {}).get("batch.kubernetes.io/cronjob-scheduled-timestamp")]
    if not scheduled:
        return {"status": "skipped", "reason": "no_scheduled_parent"}
    parent = max(scheduled, key=lambda j: _timestamp(j["metadata"]["annotations"][
        "batch.kubernetes.io/cronjob-scheduled-timestamp"]))
    failure = _terminal(parent, "Failed")
    if (failure is None or parent["metadata"].get("deletionTimestamp")
            or _terminal(parent, "Complete") or parent.get("status", {}).get("active")
            or now - _timestamp(failure["lastTransitionTime"]) < timedelta(hours=2)):
        return {"status": "skipped", "reason": "latest_parent_not_due"}
    uid = parent["metadata"]["uid"]
    if not _valid_uid(uid):
        raise ValueError("Invalid parent Job UID")
    child_name = "aws-warehouse-retry-" + hashlib.sha256(uid.encode()).hexdigest()[:32]
    if any(j["metadata"]["name"] == child_name for j in jobs):
        return {"status": "skipped", "reason": "already_retried", "job_name": child_name}
    if any(j["metadata"].get("labels", {}).get("app.kubernetes.io/name") == CRONJOB
           and not _terminal(j, "Failed") and not _terminal(j, "Complete") for j in jobs):
        return {"status": "skipped", "reason": "writer_active"}
    accounts = _accounts(parent)
    template = copy.deepcopy(parent["spec"]["template"])
    container = template["spec"]["containers"][0]
    billing_env = {e["name"]: e.get("value") for e in container.get("env", [])}
    for field in ("PROJECT", "LOCATION"):
        value = billing_env.get("COST_INSIGHT_BILLING_BQ_" + field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Parent Job requires an explicit billing {field.lower()} env value")
    project = billing_env["COST_INSIGHT_BILLING_BQ_PROJECT"]
    with engine.connect() as connection:
        legacy = state_store.get_job_state(connection, "sync_aws_warehouse_daily")
    if legacy is None or legacy.last_status != "account_scoped":
        return {"status": "skipped", "reason": "legacy_state_unfenced"}
    runs = {}
    for account in accounts:
        with engine.connect() as connection:
            state = state_store.get_job_state(connection, source_job_name(
                "sync_aws_warehouse_daily", vendor="aws", account_id=account))
        if state is None or state.last_status != "failed" or not _disconnect(state.last_error):
            continue
        w = state.watermark
        if (not w.get("windows") or not _valid_name(w.get("pod_name"))
                or not w["pod_name"].startswith(parent["metadata"]["name"] + "-")
                or w.get("pod_namespace") != api.namespace or not _valid_uid(w.get("pod_uid"))):
            continue
        try:
            _resume_progress(state, {"accounts": (account,), "vendor": "aws",
                                    "project": project, "source_profile": "ordinary"})
        except ValueError:
            continue  # Corrupt or changed scopes remain actionable, never reset them.
        pod = api.get_pod(w["pod_name"])
        if pod is not None and (
            pod["metadata"].get("uid") != w["pod_uid"]
            or pod["metadata"].get("name") != w["pod_name"]
            or pod["metadata"].get("namespace") != api.namespace
            or pod.get("status", {}).get("phase") not in ("Failed", "Succeeded")
            or not any(o.get("kind") == "Job" and o.get("uid") == uid
                       for o in pod["metadata"].get("ownerReferences", []))
        ):
            continue
        runs[account] = w["run_id"]
    if not runs:
        return {"status": "skipped", "reason": "no_recoverable_disconnect"}
    labels = {k: v for k, v in template.get("metadata", {}).get("labels", {}).items()
              if not k.startswith("batch.kubernetes.io/") and k not in ("controller-uid", "job-name")}
    labels["cost-insight/recovery-parent"] = hashlib.sha256(uid.encode()).hexdigest()[:32]
    template["metadata"] = {"labels": labels,
                            "annotations": template.get("metadata", {}).get("annotations", {})}
    template["spec"]["restartPolicy"] = "Never"
    container["image"] = image
    container["args"] = ["sync-warehouse-billing-summary", "--vendor", "aws"]
    for account, run_id in sorted(runs.items()):
        container["args"] += ["--account-id", account, "--recover-run-id", account + "=" + run_id]
    child = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {
        "name": child_name, "namespace": api.namespace, "labels": labels,
        "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job",
                             "name": parent["metadata"]["name"], "uid": uid}]},
        "spec": {"template": template, "backoffLimit": 0, "parallelism": 1, "completions": 1,
                 "activeDeadlineSeconds": min(parent["spec"].get("activeDeadlineSeconds", 10800), 10800)}}
    created = api.create_job(child)
    return {"status": "created" if created else "skipped", "reason": "recovery" if created else "already_retried",
            "job_name": child_name, "parent_job": parent["metadata"]["name"], "accounts": sorted(runs)}


class KubernetesAPI:
    """Bounded namespace-only API calls; no ambient proxy, redirects or HTTP retries."""

    def __init__(self):
        self.namespace = (_SERVICE_ACCOUNT / "namespace").read_text().strip()
        if not _valid_name(self.namespace, namespace=True):
            raise ValueError("Invalid namespace")
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        if ":" in host:
            host = f"[{ipaddress.IPv6Address(host)}]"
        elif not _valid_name(host):
            raise ValueError("Invalid Kubernetes host")
        port = int(os.getenv("KUBERNETES_SERVICE_PORT_HTTPS", "443"))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid Kubernetes port")
        self._base = f"https://{host}:{port}"
        token = (_SERVICE_ACCOUNT / "token").read_text().strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("Invalid service account token")
        self._opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(
            context=ssl.create_default_context(cafile=str(_SERVICE_ACCOUNT / "ca.crt"))))

    def _request(self, method, path, payload=None, *, content_type="application/json"):
        # Projected service-account tokens rotate during long-lived coordinators.
        token = (_SERVICE_ACCOUNT / "token").read_text().strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("Invalid service account token")
        request = Request(self._base + path, method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": "Bearer " + token, "Accept": "application/json",
                     "Content-Type": content_type})
        try:
            with self._opener.open(request, timeout=10) as response:
                body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    raise ValueError("Kubernetes response exceeds 16 MiB")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise ValueError("Invalid Kubernetes response")  # noqa: TRY004 -- malformed wire data, not a caller type error.
                return result
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if (method == "GET" and code == 404) or (method == "POST" and code == 409):
                return None
            raise ValueError(f"Kubernetes {method} failed: HTTP {code}") from None

    def get_cronjob(self, name):
        if not _valid_name(name):
            raise ValueError("Invalid CronJob name")
        return self._request("GET", f"/apis/batch/v1/namespaces/{self.namespace}/cronjobs/{name}")

    def list_jobs(self):
        jobs, seen, token = [], set(), ""
        while True:
            query = urlencode({"limit": 100, "continue": token})
            page = self._request("GET", f"/apis/batch/v1/namespaces/{self.namespace}/jobs?{query}")
            if page is None or not isinstance(page.get("items"), list):
                raise ValueError("Invalid Kubernetes Job list")
            jobs.extend(page["items"])
            token = page.get("metadata", {}).get("continue", "")
            if not token:
                return jobs
            if not isinstance(token, str) or token in seen:
                raise ValueError("Invalid Kubernetes pagination")
            seen.add(token)

    def get_pod(self, name):
        if not _valid_name(name):
            raise ValueError("Invalid Pod name")
        return self._request("GET", f"/api/v1/namespaces/{self.namespace}/pods/{name}")

    def create_job(self, manifest):
        return self._request("POST", f"/apis/batch/v1/namespaces/{self.namespace}/jobs", manifest) is not None
