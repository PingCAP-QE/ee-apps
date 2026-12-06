#!/usr/bin/env python3
"""Render the suspended hourly AWS recovery inspector; never contacts Kubernetes."""
import argparse
import json
import re

NAME = "cost-insight-warehouse-recovery-inspector"


def render(image):
    if not re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", image):
        raise ValueError("An explicit immutable released image digest is required")
    metadata = {"name": NAME, "namespace": "apps"}
    return {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": metadata,
         "rules": [
             {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["list", "create"]},
             {"apiGroups": ["batch"], "resources": ["cronjobs"],
              "resourceNames": ["cost-insight-sync-aws-warehouse-summary"], "verbs": ["get"]},
             {"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]},
         ]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": metadata,
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": NAME},
         "subjects": [{"kind": "ServiceAccount", "name": NAME, "namespace": "apps"}]},
        {"apiVersion": "batch/v1", "kind": "CronJob", "metadata": metadata,
         "spec": {"schedule": "0 * * * *", "timeZone": "Asia/Shanghai", "suspend": True,
             "concurrencyPolicy": "Forbid", "startingDeadlineSeconds": 600,
             "successfulJobsHistoryLimit": 2, "failedJobsHistoryLimit": 3,
             "jobTemplate": {"spec": {"backoffLimit": 0, "activeDeadlineSeconds": 300,
                 "ttlSecondsAfterFinished": 86400,
                 "template": {"metadata": {"labels": {"app.kubernetes.io/name": NAME,
                     "app.kubernetes.io/part-of": "cost-insight"}}, "spec": {
                     "serviceAccountName": NAME, "restartPolicy": "Never",
                     "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000},
                     "nodeSelector": {"cloud.google.com/compute-class": "ee-application",
                                      "kubernetes.io/arch": "amd64"},
                     "containers": [{"name": "inspect", "image": image, "command": ["cost-insight"],
                         "args": ["retry-failed-warehouse-jobs", "--image", image],
                         "envFrom": [{"secretRef": {"name": "ci-dashboard-eq-prd-insight-db"}}],
                         "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                                       "limits": {"cpu": "500m", "memory": "512Mi"}},
                         "securityContext": {"allowPrivilegeEscalation": False,
                             "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                     }],
                 }}}}}},
    ]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    print(json.dumps(render(parser.parse_args().image), indent=2))


if __name__ == "__main__":
    main()
