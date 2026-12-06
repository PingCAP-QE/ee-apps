"""The opt-in renderer emits only suspended, namespace-scoped configuration."""
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/render-warehouse-recovery-inspector.py"
IMAGE = "ghcr.io/pingcap-qe/ee-apps/cost-insight-jobs@sha256:" + "a" * 64


def test_renderer_is_hourly_suspended_and_requires_no_cluster():
    result = subprocess.run([sys.executable, str(SCRIPT), "--image", IMAGE],
        text=True, capture_output=True, check=True)
    bundle = json.loads(result.stdout)
    objects = {item["kind"]: item for item in bundle["items"]}
    assert set(objects) == {"ServiceAccount", "Role", "RoleBinding", "CronJob"}
    assert all(item["metadata"]["namespace"] == "apps" for item in bundle["items"])
    cron = objects["CronJob"]
    assert cron["spec"]["schedule"] == "0 * * * *"
    assert cron["spec"]["suspend"] is True
    assert cron["spec"]["concurrencyPolicy"] == "Forbid"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["backoffLimit"] == 0 and job["activeDeadlineSeconds"] == 300
    pod = job["template"]["spec"]
    assert pod["serviceAccountName"] == objects["ServiceAccount"]["metadata"]["name"]
    assert pod["restartPolicy"] == "Never"
    assert pod["containers"][0]["args"] == ["retry-failed-warehouse-jobs", "--image", IMAGE]
    assert pod["containers"][0]["image"] == IMAGE
    assert pod["containers"][0]["envFrom"] == [{"secretRef": {"name": "ci-dashboard-eq-prd-insight-db"}}]
    rules = objects["Role"]["rules"]
    assert rules == [
        {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["list", "create"]},
        {"apiGroups": ["batch"], "resources": ["cronjobs"],
         "resourceNames": ["cost-insight-sync-aws-warehouse-summary"], "verbs": ["get"]},
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]},
    ]


@pytest.mark.parametrize("image", ["latest", "repo:tag", "repo@sha256:short", IMAGE + "\n"])
def test_renderer_refuses_mutable_or_malformed_images(image):
    render = runpy.run_path(str(SCRIPT))["render"]
    with pytest.raises(ValueError, match="immutable"):
        render(image)
