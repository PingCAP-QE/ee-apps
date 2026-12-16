"""Pre-provisioned daily state: resourceVersion CAS, no execution takeover."""
import hashlib
import json
import os
import re
from datetime import date

NAME = "azure-dev-utilization-daily-state"
PATH = "/api/v1/namespaces/apps/configmaps/" + NAME
CAPACITY = 700 * 1024


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def identity_hash(keys):
    return hashlib.sha256("\n".join(sorted(set(keys))).encode()).hexdigest()


def bypass_identity(region, machine):
    return identity_hash([region + "|" + machine])


def validate_publish(day, previous):
    target = date.fromisoformat(day)
    if target.isoformat() != day:
        raise ValueError("invalid daily target date")
    if previous is None:
        return 0  # No history: do not invent a missed-day count.
    if (not isinstance(previous, dict) or previous.get("status") != "settled"
            or not isinstance(previous.get("day"), str)):
        raise ValueError("previous daily execution is not settled; no replay")
    old_day = date.fromisoformat(previous["day"])
    if old_day.isoformat() != previous["day"] or old_day >= target:
        raise ValueError("duplicate, future or invalid previous daily date; no replay")
    if (type(previous.get("end_offset")) is not int or previous["end_offset"] < 0
            or type(previous.get("committed")) is not int
            or previous["committed"] != previous["end_offset"]):
        raise ValueError("previous daily settled offsets are unknown or inconsistent")
    return (target - old_day).days - 1


class DailyState:
    def __init__(self, client):
        if client.namespace != "apps":
            raise ValueError("daily state requires apps namespace")
        self.client = client
        self.uid = None
        self.owner = os.environ.get("POD_UID", "")
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", self.owner):
            raise ValueError("daily execution requires POD_UID")

    def read(self):
        current = self.client._request("GET", PATH)
        if (not isinstance(current, dict) or current.get("metadata", {}).get("name") != NAME
                or not current["metadata"].get("uid")
                or not current["metadata"].get("resourceVersion")
                or current["metadata"].get("deletionTimestamp")):
            raise ValueError("pre-provisioned daily ConfigMap is missing or invalid")
        uid = current["metadata"]["uid"]
        if self.uid is not None and uid != self.uid:
            raise ValueError("daily ConfigMap identity changed")
        self.uid = uid
        data = current.get("data", {})
        if not isinstance(data, dict) or any(
                k not in ("current.json", "recent.json")
                and not re.fullmatch(r"bypass-\d{4}-\d{2}-\d{2}-[0-9a-f]{64}", k) for k in data):
            raise ValueError("unknown daily state keys")
        if any(not isinstance(v, str) for v in data.values()):
            raise ValueError("invalid daily state values")
        if data and "current.json" not in data:
            raise ValueError("daily current summary missing; never adopt orphan evidence")
        return current, data

    def update(self, change):
        for attempt in range(3):
            current, data = self.read()
            updates = {k: canonical(v) for k, v in change(data).items()}
            combined = {**data, **updates}
            if sum(len(k.encode()) + len(v.encode()) for k, v in combined.items()) > CAPACITY:
                raise ValueError("daily state capacity exceeded before ACK")
            try:
                self.client._request("PATCH", PATH, {
                    "metadata": {"resourceVersion": current["metadata"]["resourceVersion"]},
                    "data": updates,
                }, content_type="application/merge-patch+json")
            except ValueError as error:
                if str(error) != "Kubernetes PATCH failed: HTTP 409" or attempt == 2:
                    raise
                continue  # Only a confirmed rejected CAS may be retried.
            _, confirmed = self.read()
            if any(confirmed.get(k) != v for k, v in updates.items()):
                raise ValueError("daily state persistence not confirmed")
            return

    def current(self):
        data = self.read()[1]
        if not data:
            return None
        current = json.loads(data["current.json"])
        if not isinstance(current, dict):
            raise TypeError("invalid daily current summary; never adopt unknown history")
        return current

    def claim_publish(self, day, previous=None):
        validate_publish(day, previous)

        def change(data):
            old = json.loads(data.get("current.json", "null"))
            if canonical(old) != canonical(previous) or (old is None and data):
                raise ValueError("previous daily state changed; broker baseline is stale")
            updates = {"current.json": {"day": day, "status": "publishing", "pod_uid": self.owner}}
            if old is not None:
                updates["recent.json"] = old
            return updates
        self.update(change)

    def claim_drain(self, day, publication):
        def change(data):
            old = json.loads(data.get("current.json", "null"))
            if old != publication or old.get("day") != day or old.get("status") != "published":
                raise ValueError("same-day publication changed or drain already claimed")
            return {"current.json": {**old, "status": "draining", "pod_uid": self.owner}}
        self.update(change)

    def finish(self, day, phase, result):
        def change(data):
            old = json.loads(data.get("current.json", "null"))
            if (not isinstance(old, dict) or old.get("day") != day
                    or old.get("status") != {"publish": "publishing", "drain": "draining"}[phase]
                    or old.get("pod_uid") != self.owner):
                raise ValueError("execution claim changed")
            return {"current.json": {**old, **result,
                                    "status": "published" if phase == "publish" else "settled"}}
        self.update(change)

    def save_bypass(self, day, entry):
        from cost_insight.utilization import azure

        azure.validate_identity(entry["region"], entry["machine_id"], entry["resource_class"])
        if (entry["account_id"] != azure.ACCOUNT_ID or entry["day"] != day
                or entry["reason"] not in ("verification_unavailable", "database_error",
                                          "missing_metrics", "source_transient")
                or type(entry["attempts"]) is not int or entry["attempts"] != 4
                or type(entry["retry"]) is not int or entry["retry"] != 3
                or entry["phase"] not in ("pre_read", "handle_message", "post_read")):
            raise ValueError("invalid bypass evidence")
        value = {"day": day, "identity_sha256": bypass_identity(entry["region"], entry["machine_id"]),
                 "reason": entry["reason"], "attempts": 4, "retry": 3, "phase": entry["phase"]}
        key = "bypass-" + day + "-" + value["identity_sha256"]

        def change(data):
            claim = json.loads(data.get("current.json", "null"))
            if (not isinstance(claim, dict) or claim.get("day") != day
                    or claim.get("status") != "draining" or claim.get("pod_uid") != self.owner):
                raise ValueError("bypass requires owned drain claim")
            if key in data and json.loads(data[key]) != value:
                raise ValueError("append-only bypass conflict")
            return {key: value}
        self.update(change)

    def bypasses(self, day):
        result = {}
        for key, raw in self.read()[1].items():
            if not key.startswith("bypass-" + day + "-"):
                continue
            entry = json.loads(raw)
            identity = key.removeprefix("bypass-" + day + "-")
            if (entry.get("day") != day or entry.get("identity_sha256") != identity
                    or entry.get("reason") not in ("verification_unavailable", "database_error",
                                                 "missing_metrics", "source_transient")
                    or entry.get("attempts") != 4 or entry.get("retry") != 3
                    or entry.get("phase") not in ("pre_read", "handle_message", "post_read")
                    or set(entry) != {"day", "identity_sha256", "reason", "attempts", "retry", "phase"}):
                raise ValueError("invalid retained bypass evidence")
            result[identity] = entry
        return result
