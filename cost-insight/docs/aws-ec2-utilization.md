# AWS EC2 CPU utilization: one-day canary and opt-in collection

Scope: AWS account `946646677266`, EC2 only, Asia/Shanghai calendar days. The
AWS path does not use Tencent collection state, Kafka, Pod data, CloudTrail,
CloudWatch Agent, or Detailed Monitoring. Memory is not collected (N/A).

## Read-only canary

From the `cost-insight` environment with BigQuery ADC and an AWS read-only
profile for the target account:

```bash
umask 077
export COST_INSIGHT_BILLING_BQ_PROJECT=pingcap-testing-account
export COST_INSIGHT_BILLING_BQ_LOCATION=US
AWS_PROFILE=your-read-only-profile cost-insight sync-aws-ec2-utilization \
  --usage-day 2026-11-27 --discover-inventory > report.json
```

Without `--publish`, this mode reads CUR and CloudWatch but does not connect
to TiDB. Keep JSON outputs private: they include
instance IDs. Each report row stores the three daily aggregation fields:
`cpu_percent_sum = Average * SampleCount`, `cpu_sample_count`, and
`cpu_peak_percent = Maximum`. The day mean is `sum/count`; across days sum
both values before dividing. `SampleCount` is the CloudWatch sample weight,
not uptime or a count of five-minute buckets. The peak is CloudWatch's
maximum observed value, not an instantaneous peak or the max of five-minute
averages. A measured zero has a positive sample count; an empty series is
count zero and peak null, displayed as N/A.

Read-only canary, run 2026-11-30: the new collector matched all **541** EC2
instances in the Nov 27 Beijing CUR inventory across 4 regions, with **0**
missing. Independently reconstructed the day from **23,672** five-minute
buckets read via `GetMetricStatistics` (116,496 native observations). All sample
counts and peaks matched exactly; largest absolute mean difference was
`1.42e-14` percentage points (floating-point round-off). Publishing the real
sample twice to a disposable TiDB v8.5.3 left 541 rows and 116,496 samples.
The dashboard API read back the same 541 rows over six pages.

## Production wiring (not deployed)

1. Apply [SQL 032](../sql/032_create_aws_ec2_utilization.sql) explicitly. Use
   the existing GKE billing job identity to run the inventory stage. It reads
   a bounded projection from the already-imported BigQuery CUR, before raw
   usage intervals are discarded by cost rollups. This version does not
   change the cost import query; if run independently, the inventory stage
   incurs one extra (capped at 2 GiB) BigQuery query per day. The current raw
   CUR table is unpartitioned; use a partitioned projection before raising
   the cap if the table grows beyond it. The metrics stage
   requires no BigQuery identity and does not read TiDB cost serving tables.
2. Supply the metrics job with a dedicated short-lived AWS read-only role for
   `cloudwatch:GetMetricData` in this account. AWS STS caller identity verifies
   the account. AWS HTTPS egress from `prow/apps` was tested, but signed AWS
   calls using the GKE workload identity still need a canary before deployment.
3. After the chosen day's billing arrives (start with D-2 in Beijing), run
   the complete day in one command, one writer per day. The job needs both
   the BigQuery billing identity and the AWS read-only role:

   ```bash
   cost-insight sync-aws-ec2-utilization --usage-day "$DAY" --discover-inventory --publish
   ```

   The command returns success only after collecting CPU for every billed
   candidate and committing both the inventory and report in one transaction.
   If measurements are missing, it prints the report with `missing_count`,
   exits 2 and leaves both tables untouched. API or DB failures also fail
   the day. A backfill must stop on a non-zero exit, not count discovery
   alone as completion.

   Scope is one date, D-2 through D-364. Candidates must have a real EC2 ID and
   region and overlap the day. The inventory checks whether qualifying EC2
   usage in the feed reaches the day boundary, including later days as
   evidence of feed progress but not as candidates. A machine does not need
   to run until midnight. This is a freshness floor, **not** proof all line
   items have arrived: rerun late billing dates using the same day key.
   The 5,000-candidate ceiling and query byte cap fail closed for review.
   Do not report an empty capture as an idle fleet.
4. An inventory revision can add IDs but cannot remove known IDs automatically;
   investigate reclassifications or corrections before removing data. A
   failed combined collection leaves the prior inventory and report intact.
   The existing Tencent maintenance does not delete these AWS tables: before
   configuring recurring writes, schedule removal of rows older than the
   365-day display window using the account/date primary keys in both tables.

### Separate stages for diagnostics or separate identities

- `cost-insight aws-ec2-utilization-inventory --usage-day "$DAY" [--publish]`
  only discovers IDs. Exit 0 here does **not** mean CPU was collected.
- `cost-insight sync-aws-ec2-utilization --usage-day "$DAY" --publish`
  reads a previously published inventory; it does not need BigQuery. It may
  publish missing candidates as N/A (without wiping existing observations),
  but returns 2 when any measurement is missing. With `--inventory-file`
  instead of `--publish`, it can read a saved inventory without TiDB and
  cannot publish.

Requesting one CloudWatch metric per instance (three statistics share its
billing unit), 395 instances/day comes to about $0.12/month at
$0.01 per 1,000 metrics, excluding retries and backfills. AWS EC2 default CPU
monitoring needs no configuration changes.
