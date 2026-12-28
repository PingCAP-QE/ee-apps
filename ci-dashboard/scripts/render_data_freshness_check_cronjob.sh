#!/usr/bin/env bash
set -euo pipefail

namespace="apps"
image="ghcr.io/pingcap-qe/ee-apps/ci-dashboard-jobs:latest"
cronjob_name="ci-dashboard-data-freshness-check"
schedule="10 9 * * *"
time_zone="Asia/Shanghai"
db_secret="ci-dashboard-db"
notify_open_id=""
dry_run="false"
log_level="INFO"
image_pull_policy="IfNotPresent"
service_account=""
cost_bq_project=""
cost_bq_enabled="false"
cost_bq_location="us-west1"
cost_bq_excluded_sources=""
ca_secret=""
ca_key="ca.crt"
cpu_request="250m"
memory_request="512Mi"
cpu_limit="1"
memory_limit="1Gi"
successful_jobs_history="3"
failed_jobs_history="3"
backoff_limit="0"
active_deadline_seconds="3600"
starting_deadline_seconds="300"
concurrency_policy="Forbid"
suspend="false"

usage() {
  cat <<'EOF'
Render a Kubernetes CronJob manifest for daily data freshness checks.

Usage:
  render_data_freshness_check_cronjob.sh [options]

Optional:
  --notify-open-id ID            Lark DM recipient; app credentials reference roster-lark.
  --namespace NAME              Kubernetes namespace. Default: apps
  --image IMAGE                 Jobs image. Default: ghcr.io/pingcap-qe/ee-apps/ci-dashboard-jobs:latest
  --cronjob-name NAME           CronJob name. Default: ci-dashboard-data-freshness-check
  --schedule CRON               Cron expression. Default: "10 9 * * *"
  --time-zone TZ                CronJob timeZone. Default: Asia/Shanghai
  --db-secret NAME              Secret for the shared CI Dashboard and Cost Insight DB.
                                Default: ci-dashboard-db
  --dry-run true|false          Set FRESHNESS_DRY_RUN. Default: false
  --log-level LEVEL             CI_DASHBOARD_LOG_LEVEL override. Default: INFO
  --image-pull-policy P         Image pull policy. Default: IfNotPresent
  --service-account NAME        Optional service account name; required with --cost-bq-project.
  --cost-bq-project ID           Enable three-day account cost checkpoints (BQ + Tencent API).
  --cost-bq-location LOCATION    BigQuery location. Default: us-west1
  --cost-bq-excluded-sources CSV Explicit vendor/account exclusions (reported, not counted healthy).
  --ca-secret NAME              Optional secret containing CA file for TIDB SSL.
  --ca-key NAME                 Key inside CA secret. Default: ca.crt
  --cpu-request VALUE           CPU request. Default: 250m
  --memory-request VALUE        Memory request. Default: 512Mi
  --cpu-limit VALUE             CPU limit. Default: 1
  --memory-limit VALUE          Memory limit. Default: 1Gi
  --successful-history N        successfulJobsHistoryLimit. Default: 3
  --failed-history N            failedJobsHistoryLimit. Default: 3
  --backoff-limit N             Job backoffLimit. Default: 0
  --active-deadline N           activeDeadlineSeconds. Default: 3600
  --starting-deadline N         startingDeadlineSeconds. Default: 300
  --concurrency-policy VALUE    CronJob concurrencyPolicy. Default: Forbid
  --suspend true|false          Suspend CronJob. Default: false
  --help                        Show this help text.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --namespace)
      namespace="${2:-}"; shift 2 ;;
    --image)
      image="${2:-}"; shift 2 ;;
    --cronjob-name)
      cronjob_name="${2:-}"; shift 2 ;;
    --schedule)
      schedule="${2:-}"; shift 2 ;;
    --time-zone)
      time_zone="${2:-}"; shift 2 ;;
    --db-secret)
      db_secret="${2:-}"; shift 2 ;;
    --notify-open-id)
      notify_open_id="${2:-}"; shift 2 ;;
    --dry-run)
      dry_run="${2:-}"; shift 2 ;;
    --log-level)
      log_level="${2:-}"; shift 2 ;;
    --image-pull-policy)
      image_pull_policy="${2:-}"; shift 2 ;;
    --service-account)
      service_account="${2:-}"; shift 2 ;;
    --cost-bq-project)
      cost_bq_enabled="true"; cost_bq_project="${2:-}"; shift 2 ;;
    --cost-bq-location)
      cost_bq_location="${2:-}"; shift 2 ;;
    --cost-bq-excluded-sources)
      cost_bq_excluded_sources="${2:-}"; shift 2 ;;
    --ca-secret)
      ca_secret="${2:-}"; shift 2 ;;
    --ca-key)
      ca_key="${2:-}"; shift 2 ;;
    --cpu-request)
      cpu_request="${2:-}"; shift 2 ;;
    --memory-request)
      memory_request="${2:-}"; shift 2 ;;
    --cpu-limit)
      cpu_limit="${2:-}"; shift 2 ;;
    --memory-limit)
      memory_limit="${2:-}"; shift 2 ;;
    --successful-history)
      successful_jobs_history="${2:-}"; shift 2 ;;
    --failed-history)
      failed_jobs_history="${2:-}"; shift 2 ;;
    --backoff-limit)
      backoff_limit="${2:-}"; shift 2 ;;
    --active-deadline)
      active_deadline_seconds="${2:-}"; shift 2 ;;
    --starting-deadline)
      starting_deadline_seconds="${2:-}"; shift 2 ;;
    --concurrency-policy)
      concurrency_policy="${2:-}"; shift 2 ;;
    --suspend)
      suspend="${2:-}"; shift 2 ;;
    --help|-h)
      usage; exit 0 ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2; exit 1 ;;
  esac
done

cost_bq_env_block=""

if [[ "${cost_bq_enabled}" == "true" ]]; then
  if [[ ! "${cost_bq_project}" =~ ^[a-z][a-z0-9-]{4,61}[a-z0-9]$ ]] || \
     [[ ! "${service_account}" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]]; then
    echo "--cost-bq-project requires a valid GCP project ID and explicit --service-account" >&2
    exit 1
  fi
  if [[ ! "${cost_bq_location}" =~ ^[A-Za-z][A-Za-z0-9-]*$ ]] || \
     { [[ -n "${cost_bq_excluded_sources}" ]] && [[ ! "${cost_bq_excluded_sources}" =~ ^[A-Za-z0-9_./,:-]+$ ]]; }; then
    echo "invalid BigQuery location or excluded source list" >&2
    exit 1
  fi
  cost_bq_env_block=$(cat <<EOF
                - name: FRESHNESS_COST_BQ_ENABLED
                  value: "true"
                - name: FRESHNESS_COST_BQ_PROJECT
                  value: "${cost_bq_project}"
                - name: FRESHNESS_COST_BQ_LOCATION
                  value: "${cost_bq_location}"
                - name: FRESHNESS_COST_BQ_EXCLUDED_SOURCES
                  value: "${cost_bq_excluded_sources}"
                - name: TENCENTCLOUD_SECRET_ID
                  valueFrom:
                    secretKeyRef:
                      name: cost-insight-tencent-billing
                      key: TENCENTCLOUD_SECRET_ID
                      optional: true
                - name: TENCENTCLOUD_SECRET_KEY
                  valueFrom:
                    secretKeyRef:
                      name: cost-insight-tencent-billing
                      key: TENCENTCLOUD_SECRET_KEY
                      optional: true
EOF
  )
fi

service_account_block=""
if [[ -n "${service_account}" ]]; then
  service_account_block=$(cat <<EOF
          serviceAccountName: "${service_account}"
EOF
  )
fi

time_zone_block=""
if [[ -n "${time_zone}" ]]; then
  time_zone_block=$(cat <<EOF
  timeZone: ${time_zone}
EOF
  )
fi

ca_env_block=""
ca_mount_block=""
ca_volume_block=""
if [[ -n "${ca_secret}" ]]; then
  ca_env_block=$(cat <<EOF
                - name: TIDB_SSL_CA
                  value: /var/run/ci-dashboard/ssl/${ca_key}
EOF
  )
  ca_mount_block=$(cat <<EOF
              volumeMounts:
                - name: tidb-ca
                  mountPath: /var/run/ci-dashboard/ssl
                  readOnly: true
EOF
  )
  ca_volume_block=$(cat <<EOF
          volumes:
            - name: tidb-ca
              secret:
                secretName: ${ca_secret}
                items:
                  - key: ${ca_key}
                    path: ${ca_key}
EOF
  )
fi

lark_env_block=""
if [[ -n "${notify_open_id}" ]]; then
  if [[ ! "${notify_open_id}" =~ ^ou_[A-Za-z0-9]+$ ]]; then
    echo "invalid --notify-open-id" >&2
    exit 1
  fi
  lark_env_block=$(cat <<EOF
                - name: LARK_APP_ID
                  valueFrom:
                    secretKeyRef:
                      name: roster-lark
                      key: ROSTER_LARK_APP_ID
                - name: LARK_APP_SECRET
                  valueFrom:
                    secretKeyRef:
                      name: roster-lark
                      key: ROSTER_LARK_APP_SECRET
                - name: FRESHNESS_NOTIFY_OPEN_ID
                  value: "${notify_open_id}"
EOF
  )
fi

cat <<EOF
apiVersion: batch/v1
kind: CronJob
metadata:
  name: ${cronjob_name}
  namespace: ${namespace}
  labels:
    app.kubernetes.io/name: ci-dashboard-data-freshness-check
    app.kubernetes.io/part-of: ci-dashboard
spec:
  schedule: "${schedule}"
${time_zone_block}
  suspend: ${suspend}
  concurrencyPolicy: ${concurrency_policy}
  startingDeadlineSeconds: ${starting_deadline_seconds}
  successfulJobsHistoryLimit: ${successful_jobs_history}
  failedJobsHistoryLimit: ${failed_jobs_history}
  jobTemplate:
    spec:
      backoffLimit: ${backoff_limit}
      activeDeadlineSeconds: ${active_deadline_seconds}
      template:
        metadata:
          labels:
            app.kubernetes.io/name: ci-dashboard-data-freshness-check
            app.kubernetes.io/part-of: ci-dashboard
        spec:
          restartPolicy: Never
${service_account_block}
          containers:
            - name: check-data-freshness
              image: ${image}
              imagePullPolicy: ${image_pull_policy}
              args:
                - check-data-freshness
              envFrom:
                - secretRef:
                    name: ${db_secret}
              env:
                - name: CI_DASHBOARD_LOG_LEVEL
                  value: ${log_level}
                - name: FRESHNESS_DRY_RUN
                  value: "${dry_run}"
${lark_env_block}
${cost_bq_env_block}
${ca_env_block}
              resources:
                requests:
                  cpu: "${cpu_request}"
                  memory: ${memory_request}
                limits:
                  cpu: "${cpu_limit}"
                  memory: ${memory_limit}
${ca_mount_block}
${ca_volume_block}
EOF
