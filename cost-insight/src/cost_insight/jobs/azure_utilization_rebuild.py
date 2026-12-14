"""In-GKE, one-writer Azure Dev import. Child Jobs, not local memory, prove progress."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

from cost_insight.jobs.retry_failed_warehouse_jobs import KubernetesAPI as NamespaceAPI
from cost_insight.jobs.warehouse_recovery import _valid_name
from cost_insight.utilization import azure

LOG = logging.getLogger(__name__)
_METRICS = ("cpu_avg_percent", "cpu_peak_percent", "memory_avg_percent", "memory_peak_percent")
_IDENTITY = ("region", "machine_id", "resource_class")
_SOURCE = "azure-" + azure.ACCOUNT_ID
_MAX_RUN_SECONDS = 48 * 3600


class KubernetesAPI(NamespaceAPI):
    """Same bounded transport, with only namespace Jobs/ConfigMaps/Pod metadata access."""

    def get_job(self, name):
        if not _valid_name(name):
            raise ValueError("Invalid Job name")
        return self._request("GET", f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{name}")

    def get_configmap(self, name):
        if not _valid_name(name):
            raise ValueError("Invalid ConfigMap name")
        return self._request("GET", f"/api/v1/namespaces/{self.namespace}/configmaps/{name}")

    def patch_configmap(self, name, body):
        if not _valid_name(name):
            raise ValueError("Invalid ConfigMap name")
        return self._request("PATCH", f"/api/v1/namespaces/{self.namespace}/configmaps/{name}",
                             body, content_type="application/merge-patch+json")

    def list_pods(self, job_name):
        if not _valid_name(job_name):
            raise ValueError("Invalid Job name")
        pods, seen, token = [], set(), ""
        while True:
            query = urlencode({"labelSelector": f"job-name={job_name}", "limit": 100, "continue": token})
            page = self._request("GET", f"/api/v1/namespaces/{self.namespace}/pods?{query}")
            if page is None or not isinstance(page.get("items"), list):
                raise ValueError("Invalid Kubernetes Pod list")
            pods.extend(page["items"])
            if len(pods) > 1:
                raise ValueError("Expected exactly one child Pod, never a restarted writer")
            token = page.get("metadata", {}).get("continue", "")
            if not token:
                return pods
            if not isinstance(token, str) or token in seen:
                raise ValueError("Invalid Kubernetes pagination")
            seen.add(token)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _sample(sample):
    if not isinstance(sample, dict) or set(sample) != {*_IDENTITY, *_METRICS}:
        raise ValueError("Canary samples require exact identity and four measured fields")
    azure.validate_identity(*(sample[k] for k in _IDENTITY))
    for key in _METRICS:
        value = sample[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError("Canary requires complete finite measured pairs, not N/A")
    if any(sample[f"{metric}_avg_percent"] > sample[f"{metric}_peak_percent"] for metric in ("cpu", "memory")):
        raise ValueError("Canary has inconsistent measured pairs")
    return tuple(sample[k] for k in _IDENTITY)


def _config(config):
    keys = {"run_id", "namespace", "start_date", "end_date", "image", "config_map", "progress_map",
            "profile_key", "canary_task_ids", "expected_canary_values"}
    if not isinstance(config, dict) or set(config) - keys - {"concurrency", "round_ids"} or keys - set(config):
        raise ValueError("Azure rebuild requires the exact bounded run configuration")
    config = json.loads(json.dumps(config, allow_nan=False))
    if (config["namespace"] != "apps" or config["profile_key"] != "azure-profile.json"
            or not isinstance(config["run_id"], str)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", config["run_id"])):
        raise ValueError("Azure rebuild requires apps, a DNS-label run ID and the fixed profile key")
    for key in ("config_map", "progress_map"):
        if not isinstance(config[key], str) or not _valid_name(config[key]):
            raise ValueError("Invalid run ConfigMap name")
    if config["config_map"] == config["progress_map"]:
        raise ValueError("Run input and progress ConfigMaps must be separate")
    if not isinstance(config["image"], str) or not re.fullmatch(
        r"ghcr\.io/pingcap-qe/ee-apps/cost-insight-jobs@sha256:[a-f0-9]{64}", config["image"],
    ):
        raise ValueError("Azure rebuild requires the immutable cost-insight-jobs image digest")
    start, end = (date.fromisoformat(config[k]) for k in ("start_date", "end_date"))
    if (start.isoformat() != config["start_date"] or end.isoformat() != config["end_date"]
            or not 0 <= (end - start).days < 90):
        raise ValueError("Azure rebuild requires 1..90 inclusive calendar days")
    ids, samples = config["canary_task_ids"], config["expected_canary_values"]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 3
            or any(not isinstance(i, str) or not re.fullmatch(r"[a-f0-9]{64}", i) for i in ids)
            or len(set(ids)) != len(ids) or not isinstance(samples, list) or len(samples) != len(ids)
            or len({_sample(s) for s in samples}) != len(samples)):
        raise ValueError("Canary requires 1..3 distinct task IDs and corresponding measured samples")
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    concurrency = config.get("concurrency", 1)
    rounds = config.get("round_ids", {})
    if type(concurrency) is not int or concurrency not in (1, 4):
        raise ValueError("Azure source slots must be 1 or 4")
    if (not isinstance(rounds, dict) or set(rounds) - {str(day) for day in days}
            or any(type(number) is not int or not 1 <= number < 2**63 for number in rounds.values())):
        raise ValueError("round_ids must explicitly map selected days to positive account round sequences")
    return config, days


def _stages(config, days):
    stages = [("configure", days[0])]
    for day in days:
        stages.append(("plan", day))
        if day == days[0]:
            stages.append(("canary", day))
        stages.append(("day", day))
    return [*stages, ("freeze", days[-1])]


def _job_name(config, phase, day):
    return f"az-util-{_hash(config['run_id'])[:20]}-{phase}-{day:%Y%m%d}"


def _manifest(config, phase, day, scope_hash, *, expected_epoch=None):
    if phase != "configure" and (not isinstance(expected_epoch, str) or not re.fullmatch(r"[a-f0-9]{32}", expected_epoch)):
        raise ValueError("Post-configure children require the immutable run epoch")
    name = _job_name(config, phase, day)
    labels = {"managed-by": "gke-batched-data-rebuild", "run-id": config["run_id"], "source": _SOURCE,
              "window-start": str(day), "window-end": str(day), "phase": phase,
              "run-start": config["start_date"], "run-end": config["end_date"]}
    worker = phase in ("canary", "day")
    if phase in ("configure", "freeze"):
        args = ["utilization-configure", "--account-id", azure.ACCOUNT_ID,
                "--profile", "/run/config/azure-profile.json", "--start-date", config["start_date"]]
        if phase == "configure":
            args += ["--enable", "--confirm-source-horizons"]
    elif phase == "plan":
        args = ["plan-azure-utilization", "--profile", "/run/config/azure-profile.json", "--usage-day", str(day)]
    else:
        args = ["drain-azure-utilization-day", "--account-id", azure.ACCOUNT_ID, "--usage-day", str(day)]
        if phase == "canary":
            for task_id in config["canary_task_ids"]:
                args += ["--canary-task-id", task_id]
        else:
            args += ["--concurrency", str(config.get("concurrency", 1))]
            if str(day) in config.get("round_ids", {}):
                args += ["--round-id", str(config["round_ids"][str(day)])]
    if phase != "configure":
        args += ["--expected-epoch", expected_epoch]
    if phase == "plan":
        args += ["--require-source-dates"]
    env = [{"name": "COST_INSIGHT_TERMINATION_LOG", "value": "/dev/termination-log"},
           {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}, {"name": "HOME", "value": "/tmp"}]
    mounts = [{"name": "profile", "mountPath": "/run/config", "readOnly": True},
              {"name": "tmp", "mountPath": "/tmp"}]
    volumes = [{"name": "profile", "configMap": {"name": config["config_map"], "defaultMode": 288,
                "items": [{"key": config["profile_key"], "path": config["profile_key"]}]}},
               {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}]
    if worker:
        env += [{"name": "AZURE_TENANT_ID", "value": azure.TENANT_ID},
                {"name": "AZURE_CLIENT_ID", "value": "e4e1fcbd-41de-4002-a3d8-7dcd7b5024bb"},
                {"name": "AZURE_AUTHORITY_HOST", "value": "https://login.microsoftonline.com/"},
                {"name": "AZURE_FEDERATED_TOKEN_FILE", "value": "/var/run/secrets/azure/tokens/azure-identity-token"}]
        mounts.append({"name": "azure-identity-token", "mountPath": "/var/run/secrets/azure/tokens", "readOnly": True})
        volumes.append({"name": "azure-identity-token", "projected": {"defaultMode": 288, "sources": [
            {"serviceAccountToken": {"audience": "api://AzureADTokenExchange", "expirationSeconds": 3600,
                                     "path": "azure-identity-token"}},
        ]}})
    else:
        env += [{"name": "COST_INSIGHT_BILLING_BQ_PROJECT", "value": "warehouse-f80fbbe8e8"},
                {"name": "COST_INSIGHT_BILLING_BQ_LOCATION", "value": "us-west1"}]
    pod = {"serviceAccountName": "cost-insight-azure-reader" if worker else "cost-insight-gcp-billing",
           "automountServiceAccountToken": False, "restartPolicy": "Never",
           "nodeSelector": {"cloud.google.com/compute-class": "ee-application", "kubernetes.io/arch": "amd64"},
           "securityContext": {"runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000,
                               "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
           "volumes": volumes, "containers": [{"name": "azure", "image": config["image"],
               "command": ["cost-insight"], "args": args, "env": env,
               "envFrom": [{"secretRef": {"name": "ci-dashboard-eq-prd-insight-db"}}],
               "volumeMounts": mounts, "terminationMessagePath": "/dev/termination-log",
               "terminationMessagePolicy": "File",
               "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                   "capabilities": {"drop": ["ALL"]}},
               "resources": {"requests": {"cpu": "250m", "memory": "512Mi"},
                             "limits": {"cpu": "1", "memory": "1Gi"}}}]}
    spec = {"backoffLimit": 0, "parallelism": 1, "completions": 1, "podReplacementPolicy": "Failed",
            "activeDeadlineSeconds": {"day": 7200, "canary": 2700}.get(phase, 1200),
            "ttlSecondsAfterFinished": 7 * 86400,
            "template": {"metadata": {"labels": labels}, "spec": pod}}
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {
        "name": name, "namespace": config["namespace"], "labels": labels,
        "annotations": {"azure-utilization/config-hash": scope_hash, "azure-utilization/template-hash": _hash(spec)}},
        "spec": spec}


def _contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _contains(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _contains(a, e) for a, e in zip(actual, expected, strict=True))
    return type(actual) is type(expected) and actual == expected


def _check_pod(pod, wanted, *, scheduled=False):
    if not isinstance(pod, dict) or not _contains(
        pod, {k: v for k, v in wanted.items() if k not in ("containers", "schedulerName")},
    ):
        raise ValueError("Child Pod execution scope differs from its Job")
    # API defaulting may add these fields, never extra execution/credential paths.
    defaults = {"dnsPolicy": "ClusterFirst", "schedulerName": "default-scheduler",
                "terminationGracePeriodSeconds": 30, "enableServiceLinks": True,
                "serviceAccount": wanted["serviceAccountName"], "hostNetwork": False,
                "hostPID": False, "hostIPC": False}
    if scheduled:
        if "nodeName" in pod and (not isinstance(pod["nodeName"], str) or not _valid_name(pod["nodeName"])):
            raise ValueError("Invalid scheduled node")
        tolerations = pod.get("tolerations", [])
        allowed = [
            {"effect": "NoExecute", "key": "node.kubernetes.io/not-ready", "operator": "Exists", "tolerationSeconds": 300},
            {"effect": "NoExecute", "key": "node.kubernetes.io/unreachable", "operator": "Exists", "tolerationSeconds": 300},
            {"effect": "NoSchedule", "key": "cloud.google.com/compute-class", "operator": "Equal", "value": "ee-application"},
        ]
        if not isinstance(tolerations, list) or any(t not in allowed for t in tolerations) or len(tolerations) != len({_hash(t) for t in tolerations}):
            raise ValueError("Unexpected scheduled Pod tolerations")
        defaults.update(nodeName=pod.get("nodeName"), tolerations=tolerations,
                        priority=0, preemptionPolicy="PreemptLowerPriority")
    if (any(k not in defaults or v != defaults[k] for k, v in pod.items() if k not in wanted and k != "schedulerName")
            or pod.get("schedulerName", "default-scheduler") not in (
                ("default-scheduler", "gke.io/optimize-utilization-scheduler") if scheduled else ("default-scheduler",))):
        raise ValueError("Child has unexpected execution or host access")
    for key in ("volumes", "securityContext", "nodeSelector"):
        if pod[key] != wanted[key]:
            raise ValueError("Child has altered credentials or security context")
    if not isinstance(pod.get("containers"), list) or len(pod["containers"]) != 1:
        raise ValueError("Child must have one container")
    container, expected_container = pod["containers"][0], wanted["containers"][0]
    images = {expected_container["image"]}
    if scheduled:
        images.add(expected_container["image"].replace("ghcr.io/", "us-docker.pkg.dev/pingcap-testing-account/ghcr-remote/", 1))
    if (any(k != "imagePullPolicy" or v != "IfNotPresent" for k, v in container.items() if k not in expected_container)
            or any(container.get(k) != v for k, v in expected_container.items() if k != "image")
            or container.get("image") not in images):
        raise ValueError("Child has altered container execution fields")


def _check_job(job, expected):
    if (not isinstance(job, dict) or not _contains(job, expected)
            or not job["metadata"].get("uid") or job["metadata"].get("deletionTimestamp")
            or job["metadata"].get("ownerReferences") or job["spec"].get("suspend")):
        raise ValueError("Child Job scope/image/arguments/service account/template mismatch")
    if set(job["spec"]) - set(expected["spec"]) - {"selector", "manualSelector", "completionMode", "suspend"}:
        raise ValueError("Unexpected Job retry or execution policy")
    _check_pod(job["spec"]["template"]["spec"], expected["spec"]["template"]["spec"])
    if job["spec"].get("manualSelector", False) or job["spec"].get("completionMode", "NonIndexed") != "NonIndexed":
        raise ValueError("Child must use the ordinary single-Job controller")
    status = job.get("status", {})
    conditions = {c.get("type") for c in status.get("conditions", []) if c.get("status") == "True"}
    if status.get("failed", 0) or conditions & {"Failed", "FailureTarget"}:
        raise RuntimeError("Child failed; no automatic retry or later window")
    if "Complete" in conditions:
        if status.get("succeeded") != 1 or status.get("active", 0) or status.get("terminating", 0):
            raise ValueError("Inconsistent completed child status")
        return True
    if status.get("succeeded", 0) or status.get("active", 0) not in (0, 1):
        raise ValueError("Inconsistent active child status")
    return False


def _receipt(api, job, pods):
    name, uid = (job["metadata"][k] for k in ("name", "uid"))
    if not isinstance(pods, list) or len(pods) != 1:
        raise ValueError("Expected exactly one child Pod")
    pod = pods[0]
    metadata, status = pod.get("metadata", {}), pod.get("status", {})
    owners = metadata.get("ownerReferences", [])
    containers = status.get("containerStatuses", [])
    if (metadata.get("namespace") != api.namespace or metadata.get("labels", {}).get("job-name") != name
            or metadata.get("deletionTimestamp") or not metadata.get("uid")
            or len(owners) != 1 or owners[0].get("kind") != "Job" or owners[0].get("name") != name
            or owners[0].get("uid") != uid or owners[0].get("controller") is not True
            or status.get("phase") != "Succeeded" or len(containers) != 1):
        raise ValueError("Successful child requires its exact UID-owned successful Pod")
    _check_pod(pod.get("spec"), job["spec"]["template"]["spec"], scheduled=True)
    container = containers[0]
    terminated = container.get("state", {}).get("terminated", {})
    message = terminated.get("message")
    if (container.get("name") != "azure" or container.get("restartCount") != 0
            or terminated.get("exitCode") != 0 or not isinstance(message, str)
            or not 0 < len(message.encode()) <= 4000):
        raise ValueError("Missing bounded exit-zero termination receipt")
    result = json.loads(message)
    if not isinstance(result, dict) or result.get("account_id") != azure.ACCOUNT_ID or result.get("dry_run", False) is not False:
        raise ValueError("Invalid child receipt account or execution mode")
    return result


def _integer(receipt, key, minimum=0, maximum=5000):
    value = receipt.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid child receipt count: {key}")
    return value


def _accept(receipt, phase, day, config, context, progress):
    epoch = receipt.get("lease_epoch")
    if not isinstance(epoch, str) or not re.fullmatch(r"[a-f0-9]{32}", epoch):
        raise ValueError("Invalid child receipt lease epoch")
    if phase in ("configure", "freeze"):
        if receipt.get("start_date") != config["start_date"] or receipt.get("enabled") is not (phase == "configure"):
            raise ValueError("Configuration receipt does not match requested scope/state")
        if phase == "configure":
            context["epoch"] = epoch
        elif epoch == context["epoch"]:
            raise ValueError("Freeze must fence the enabled collector epoch")
        return
    if epoch != context["epoch"]:
        raise ValueError("Child receipt changed collector lease epoch")
    if receipt.get("usage_date" if phase == "plan" else "usage_day") != str(day):
        raise ValueError("Child receipt has wrong source day")
    candidates = _integer(receipt, "candidates", 1)
    if phase == "plan":
        _integer(receipt, "planned", maximum=candidates)
        population = receipt.get("population_hash")
        if not isinstance(population, str) or not re.fullmatch(r"[a-f0-9]{64}", population):
            raise ValueError("Planner receipt requires its validated population hash")
        context["candidates"][str(day)] = candidates
        context.setdefault("populations", {})[str(day)] = population
        return
    if candidates != context["candidates"].get(str(day)):
        raise ValueError("Worker receipt population differs from planner")
    canary = phase == "canary"
    if (receipt.get("mode") != ("canary" if canary else "day")
            or receipt.get("processing_complete") is not (not canary)
            or receipt.get("canary_complete") is not canary):
        raise ValueError("Worker receipt completion/mode mismatch")
    selected = _integer(receipt, "selected_tasks", 1, candidates)
    if selected != (len(config["canary_task_ids"]) if canary else candidates):
        raise ValueError("Worker receipt omitted selected population")
    counts = receipt.get("checkpoint_counts")
    if (not isinstance(counts, dict) or set(counts) - {"pending", "running", "retry", "done", "expired"}
            or any(type(v) is not int or not 0 <= v <= candidates for v in counts.values())
            or sum(counts.values()) != candidates):
        raise ValueError("Invalid checkpoint population counts")
    cpu = _integer(receipt, "cpu_measured", maximum=candidates)
    memory = _integer(receipt, "memory_measured", maximum=candidates)
    missing = _integer(receipt, "missing_tasks", maximum=selected)
    supported = _integer(receipt, "memory_supported", maximum=candidates)
    if counts.get("done", 0) > cpu or counts.get("done", 0) > memory + candidates - supported:
        raise ValueError("Done checkpoints lack complete supported pairs")
    if ("measurement_complete" in receipt
            and receipt["measurement_complete"] is not (counts.get("done", 0) == candidates)):
        raise ValueError("Measurement completion flag contradicts checkpoint counts")
    if canary:
        actual = receipt.get("stored_samples")
        if not isinstance(actual, list) or len(actual) != selected or missing or min(cpu, memory) < selected:
            raise ValueError("Canary needs all measured stored samples, never partial progress")
        expected = {_sample(s): s for s in config["expected_canary_values"]}
        identities = [_sample(s) for s in actual]
        if len(set(identities)) != selected or set(identities) != set(expected):
            raise ValueError("Canary stored sample identities differ from source oracle")
        for sample, identity in zip(actual, identities, strict=True):
            if any(abs(sample[k] - expected[identity][k]) > 1e-9 for k in _METRICS):
                raise ValueError("Canary stored values differ from source oracle")
    else:
        number = receipt.get("round_id")
        expected_number = config.get("round_ids", {}).get(str(day))
        if (type(number) is not int or not 1 <= number < 2**63
                or (expected_number is not None and number != expected_number)
                or receipt.get("population_hash") != context.get("populations", {}).get(str(day))):
            raise ValueError("Day receipt has wrong durable round or planned population")
        if (any(counts.get(k, 0) for k in ("pending", "running", "expired"))
                or missing != counts.get("retry", 0)):
            raise ValueError("Day processing has unsettled or unattempted tasks")
        progress["completed_days"] += 1
        progress["processed_candidates"] += candidates
        progress["cpu_measured"] += cpu
        progress["memory_measured"] += memory
        progress["missing_tasks"] += missing


def coordinate(config, *, api=None, sleep=time.sleep, monotonic=time.monotonic, now=None):
    """Run only as a GKE coordinator Job (48h deadline, backoff 0, API-only KSA).

    Input/profile CM must be immutable; operator precreates the mutable progress
    CM. API uncertainty stops the run. An operator may explicitly recreate this
    parent with the same config/run ID; reconciliation never replays a child.
    One operator-admitted parent/run is required: namespace preflight is not a
    distributed lock against other independent creators.
    After canary proof, only the operator may set progress data.canary_approval
    to this run's config_hash, after real DB/dashboard verification and approval.
    """
    config, days = _config(config)
    api = api if api is not None else KubernetesAPI()
    if api.namespace != config["namespace"]:
        raise ValueError("Coordinator namespace differs from approved apps scope")
    clock = now or (lambda: datetime.now(UTC))
    inputs = api.get_configmap(config["config_map"])
    profile = inputs.get("data", {}).get(config["profile_key"]) if isinstance(inputs, dict) else None
    if inputs is None or inputs.get("immutable") is not True or not isinstance(profile, str) or not 0 < len(profile) <= 50000:
        raise ValueError("Run profile requires an immutable input ConfigMap")
    scope_hash = _hash({"config": config, "profile": profile})
    cm = api.get_configmap(config["progress_map"])
    if (cm is None or cm.get("immutable") is True or not isinstance(cm.get("data", {}), dict)
            or not cm.get("metadata", {}).get("resourceVersion")):
        raise ValueError("Operator must precreate a mutable progress ConfigMap")
    previous = cm.get("data", {})
    if previous and (previous.get("run_id") != config["run_id"] or previous.get("config_hash") != scope_hash):
        raise ValueError("Progress ConfigMap belongs to a different run/configuration")
    stages = _stages(config, days)
    canary_index = next(i for i, (phase, _) in enumerate(stages) if phase == "canary")
    hold_rv, hold_uid = (previous.get(k, "") for k in ("canary_hold_rv", "canary_hold_uid"))
    if (not isinstance(hold_rv, str) or not isinstance(hold_uid, str)
            or bool(hold_rv) != bool(hold_uid) or any(c.isspace() for c in hold_rv + hold_uid)
            or (hold_rv and (hold_rv == cm["metadata"]["resourceVersion"]
                            or int(previous.get("completed_phases", "0")) <= canary_index))):
        raise ValueError("Invalid durable canary approval hold proof")
    if "canary_approval" in previous and not hold_rv:
        raise ValueError("Premature canary approval predates the durable pilot hold")
    names = [_job_name(config, phase, day) for phase, day in stages]
    known = {name: i for i, name in enumerate(names)}
    attempted = json.loads(previous.get("attempted_phases", "0"))
    prior_child = previous.get("child_job", "")
    if (type(attempted) is not int or not 0 <= attempted <= len(stages)
            or (prior_child and (not isinstance(prior_child, str) or prior_child not in known
                                 or attempted <= known[prior_child]))):
        raise ValueError("Invalid or missing durable create intent high-water mark")
    progress = {"run_id": config["run_id"], "config_hash": scope_hash, "source": _SOURCE,
                "start_date": config["start_date"], "end_date": config["end_date"],
                "state": "running", "total_days": len(days), "completed_days": 0, "percent": 0,
                "completed_phases": 0, "attempted_phases": 0, "processed_candidates": 0, "cpu_measured": 0, "memory_measured": 0,
                "missing_tasks": 0, "last_receipt": {}, "lease_epoch": "",
                "canary_hold_rv": hold_rv, "canary_hold_uid": hold_uid,
                "collector_paused": False, "active_phase": "", "active_day": "", "child_job": "",
                "child_state": "", "next_phase": "configure", "next_day": str(days[0])}
    context = {"epoch": None, "candidates": {}, "canary_uid": None}
    writable = True
    started = monotonic()

    def manifest(index):
        return _manifest(config, *stages[index], scope_hash,
                         expected_epoch=context["epoch"] if index else None)

    def read_job(name, listed_uid=None):
        nonlocal writable
        writable = False
        job = api.get_job(name)
        uid = job.get("metadata", {}).get("uid") if isinstance(job, dict) else None
        if not uid or (listed_uid is not None and uid != listed_uid):
            raise ValueError("Missing Job proof or changed LIST/GET UID")
        writable = True
        return job

    def publish(state):
        nonlocal cm, writable
        progress["state"] = state
        progress["percent"] = progress["completed_days"] * 100 // len(days)
        denominator = progress["processed_candidates"]
        for metric in ("cpu", "memory"):
            progress[f"{metric}_coverage_percent"] = (100 * progress[f"{metric}_measured"] / denominator
                                                        if denominator else None)
        progress["updated_at"] = clock().isoformat()
        data = {k: v if isinstance(v, str) else json.dumps(v, allow_nan=False) for k, v in progress.items()}
        # Once a PATCH outcome is uncertain, even a failure-status PATCH is unsafe.
        writable = False
        updated = api.patch_configmap(config["progress_map"], {
            "metadata": {"resourceVersion": cm["metadata"]["resourceVersion"]}, "data": data,
        })
        if (not isinstance(updated, dict) or not updated.get("metadata", {}).get("resourceVersion")
                or any(updated.get("data", {}).get(k) != v for k, v in data.items())):
            raise ValueError("Uncertain progress ConfigMap write; stop without replay")
        cm, writable = updated, True
        LOG.info("Azure rebuild progress %s", json.dumps(progress, sort_keys=True))

    def await_canary_approval():
        nonlocal cm, writable
        active(canary_index, "completed")
        if not progress["canary_hold_rv"]:
            if "canary_approval" in cm["data"]:
                raise ValueError("Premature canary approval predates the durable pilot hold")
            # This marker and waiting state commit in one CAS which must precede
            # any operator approval. An early operator PATCH makes the CAS fail.
            progress["canary_hold_rv"] = cm["metadata"]["resourceVersion"]
            progress["canary_hold_uid"] = context["canary_uid"]
        publish("canary_awaiting_approval")
        heartbeat = monotonic()
        while True:
            if monotonic() - started >= _MAX_RUN_SECONDS:
                raise TimeoutError("Coordinator deadline reached awaiting canary approval")
            # An operator changes only its latch field. Re-read RV before any CAS;
            # unknown/corrupt reads must not write failure over another scope.
            writable = False
            updated = api.get_configmap(config["progress_map"])
            metadata = updated.get("metadata", {}) if isinstance(updated, dict) else {}
            data = updated.get("data") if isinstance(updated, dict) else None
            version = metadata.get("resourceVersion")
            if (not isinstance(data, dict) or not isinstance(version, str) or not version or any(c.isspace() for c in version)
                    or updated.get("immutable") is True or any(not isinstance(v, str) for v in data.values())
                    or data.get("run_id") != config["run_id"] or data.get("config_hash") != scope_hash
                    or any(data.get(k) != cm["data"].get(k) for k in progress)):
                raise ValueError("Invalid or changed canary approval progress ConfigMap")
            cm, writable = updated, True
            if data.get("canary_approval") == scope_hash:
                return
            if monotonic() - heartbeat >= 120:
                publish("canary_awaiting_approval")
                heartbeat = monotonic()
            sleep(15)

    def accepted(index, job):
        nonlocal writable
        writable = False
        pods = api.list_pods(job["metadata"]["name"])
        if not isinstance(pods, list):
            raise ValueError("Invalid receipt Pod list")  # noqa: TRY004 -- malformed namespace API response.
        writable = True
        receipt = _receipt(api, job, pods)
        _accept(receipt, *stages[index], config, context, progress)
        if index == canary_index:
            context["canary_uid"] = job["metadata"]["uid"]
            if progress["canary_hold_rv"] and progress["canary_hold_uid"] != context["canary_uid"]:
                raise ValueError("Durable canary approval hold has a different Job UID")
        keys = {"account_id", "start_date", "usage_date", "usage_day", "enabled", "lease_epoch",
                "candidates", "planned", "mode", "selected_tasks", "checkpoint_counts", "cpu_measured",
                "memory_measured", "memory_supported", "missing_tasks", "processing_complete", "canary_complete",
                "measurement_complete", "stored_samples", "round_id", "population_hash", "round_deadline"}
        progress["last_receipt"] = {"phase": stages[index][0], **{k: v for k, v in receipt.items() if k in keys}}
        progress["lease_epoch"] = receipt["lease_epoch"]

    def active(index, state):
        phase, day = stages[index]
        progress.update(active_phase=phase, active_day=str(day), child_job=names[index],
                        child_state=state)
        next_index = index + 1
        progress["next_phase"] = stages[next_index][0] if next_index < len(stages) else ""
        progress["next_day"] = str(stages[next_index][1]) if next_index < len(stages) else ""

    try:
        actual, nonterminal = {}, 0
        writable = False
        jobs = api.list_jobs()
        if not isinstance(jobs, list):
            raise ValueError("Invalid namespace Job list")  # noqa: TRY004 -- malformed namespace API response.
        writable = True
        for job in jobs:
            name = job.get("metadata", {}).get("name")
            labels = job.get("metadata", {}).get("labels", {})
            if labels.get("source") == _SOURCE and labels.get("run-id") != config["run_id"]:
                status = job.get("status", {})
                terminal = {c.get("type") for c in status.get("conditions", [])
                            if c.get("status") == "True" and c.get("type") in ("Complete", "Failed")}
                if len(terminal) != 1 or status.get("active", 0) or status.get("terminating", 0):
                    raise ValueError("Another Azure source writer lacks positive terminal proof")
            if labels.get("run-id") != config["run_id"] and name not in known:
                continue
            if labels.get("phase") == "coordinator" and name not in known:
                pod = job.get("spec", {}).get("template", {}).get("spec", {})
                containers = pod.get("containers", [])
                container = containers[0] if len(containers) == 1 else {}
                args = container.get("args", [])
                deadline = job.get("spec", {}).get("activeDeadlineSeconds")
                if (container.get("image") != config["image"] or container.get("command") != ["cost-insight"]
                        or len(args) != 3 or args[:2] != ["rebuild-azure-utilization", "--run-config"]
                        or container.get("envFrom") or pod.get("initContainers") or pod.get("ephemeralContainers")
                        or not pod.get("serviceAccountName") or pod["serviceAccountName"] in (
                            "cost-insight-gcp-billing", "cost-insight-azure-reader")
                        or any(e.get("valueFrom", {}).get("secretKeyRef")
                               or e.get("name", "").startswith(("COST_INSIGHT_DB_", "AZURE_", "GOOGLE_APPLICATION_CREDENTIALS"))
                               for e in container.get("env", []))
                        or any("secret" in v or any("secret" in s for s in v.get("projected", {}).get("sources", []))
                               for v in pod.get("volumes", []))
                        or job.get("spec", {}).get("backoffLimit") != 0
                        or type(deadline) is not int or not 0 < deadline <= _MAX_RUN_SECONDS):
                    raise ValueError("Run coordinator must be an API-only, bounded parent, not a source writer")
                continue
            if name not in known or name in actual:
                raise ValueError("Unexpected or duplicate run child Job")
            if not any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                       for c in job.get("status", {}).get("conditions", [])):
                nonterminal += 1
                if nonterminal > 1:
                    raise ValueError("Multiple active run child writers in LIST")
            listed_uid = job.get("metadata", {}).get("uid")
            if not listed_uid:
                raise ValueError("LIST child has no UID proof")
            actual[name] = read_job(name, listed_uid)
        blocked = False
        prefix = 0
        for i, name in enumerate(names):
            job = actual.get(name)
            if job is None:
                blocked = True
                continue
            active(i, "reconciling")
            if blocked:
                raise ValueError("Run children have holes, overlaps or multiple active writers")
            expected = manifest(i)
            complete = _check_job(job, expected)
            progress["attempted_phases"] = i + 1
            if i > canary_index and cm["data"].get("canary_approval") != scope_hash:
                raise ValueError("Existing post-canary child lacks matching operator approval")
            if not complete:
                blocked = True
                continue
            accepted(i, job)
            prefix += 1
            progress["completed_phases"] = prefix
        if (int(previous.get("completed_phases", "0")) > prefix
                or int(previous.get("completed_days", "0")) > progress["completed_days"]):
            raise ValueError("Durable child proof is missing; refusing to replay completed work")
        if attempted > progress["attempted_phases"]:
            raise ValueError("Durable create intent proof is missing; refusing to replay an uncertain writer")
        publish("running")
        for i in range(prefix, len(stages)):
            if monotonic() - started >= _MAX_RUN_SECONDS:
                raise TimeoutError("Coordinator deadline reached; no later child may start")
            if i == canary_index + 1:
                await_canary_approval()
            expected = manifest(i)
            name = names[i]
            job = actual.get(name)
            active(i, "active" if job else "starting")
            progress["attempted_phases"] = i + 1
            publish("running")  # CAS-persist intent before any potentially writing POST.
            if job is None:
                writable = False  # Unknown POST, like unknown PATCH, must not trigger a follow-up write.
                api.create_job(expected)  # A 409 is not success: GET and validate the exact existing Job.
                job = read_job(name)
                _check_job(job, expected)
            wait_start, heartbeat = monotonic(), monotonic()
            while not _check_job(job, expected):
                if monotonic() - started >= _MAX_RUN_SECONDS or monotonic() - wait_start > expected["spec"]["activeDeadlineSeconds"] + 120:
                    raise TimeoutError("Coordinator/child wait deadline reached; do not replay the writer")
                if monotonic() - heartbeat >= 120:
                    active(i, "active")
                    publish("running")
                    heartbeat = monotonic()
                sleep(15)
                job = read_job(name, job["metadata"]["uid"])
            accepted(i, job)
            progress["completed_phases"] = i + 1
            active(i, "completed")
            publish("running")
        progress["collector_paused"] = True
        publish("completed")
        return progress
    except Exception as exc:
        progress["error_type"] = type(exc).__name__
        progress["child_state"] = "failed_or_uncertain"
        # Never erase durable high-water marks when receipt/Job proof disappears;
        # otherwise a second explicit restart could replay the lost child writes.
        try:
            for key in ("completed_days", "completed_phases", "attempted_phases", "processed_candidates",
                        "cpu_measured", "memory_measured", "missing_tasks"):
                old = json.loads(previous.get(key, "0"))
                maximum = len(days) if key == "completed_days" else len(stages) if key in ("completed_phases", "attempted_phases") else 5000 * len(days)
                if type(old) is not int or not 0 <= old <= maximum:
                    raise ValueError("Invalid durable progress high-water mark")
                progress[key] = max(progress[key], old)
        except (ValueError, TypeError):
            writable = False  # Corrupt progress needs operator repair, never an automatic reset.
        if writable:
            publish("failed")
        raise
