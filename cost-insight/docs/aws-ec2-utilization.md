# AWS EC2 daily CPU

Account `946646677266`, EC2 only, Beijing calendar days. No Pod or memory collection, new agents, Detailed Monitoring or CloudTrail. Tencent collection is unchanged.

## Collect one day

Use the existing billing BigQuery identity (ADC) and a short-lived AWS role in the target account with `cloudwatch:GetMetricData`; STS verifies the account. In `prow/apps`, verify signed AWS access with a read-only canary before enabling writes. HTTPS reachability alone is insufficient.

```bash
export COST_INSIGHT_BILLING_BQ_PROJECT=pingcap-testing-account
export COST_INSIGHT_BILLING_BQ_LOCATION=US
# Read-only: no TiDB connection. The report contains instance IDs; keep it private.
umask 077
cost-insight sync-aws-ec2-utilization --usage-day "$DAY" > report.json
# Production: discover again, measure every candidate, commit one complete day.
cost-insight sync-aws-ec2-utilization --usage-day "$DAY" --publish
```

`--publish` always reads fresh CUR. The former `--discover-inventory` flag is accepted but unnecessary. Exit 0 with `published: true` means the transaction committed. Exit 2 means missing CPU; nothing is written. Other errors are nonzero; if the DB connection failed at commit, reconcile the day before retrying. Publish logs contain counts, not per-instance results. Stop a backfill on the first nonzero exit; run days sequentially with a pinned image digest, one writer at a time.

For troubleshooting with separate read identities, `aws-ec2-utilization-inventory --usage-day "$DAY"` emits private inventory JSON and `sync-aws-ec2-utilization --usage-day "$DAY" --inventory-file inventory.json` reads it. Both are diagnostics only: neither can publish, and successful discovery alone does not mean any CPU was measured.

## What the numbers mean

- One capped (2 GiB) read of the existing raw CUR, not another billing import. The cost summary has discarded instance IDs and interval boundaries. Discover distinct `(region, instance_id)` from qualifying EC2 runtime overlapping the Beijing day, including terminated instances. Check the latest completed positive metered usage interval (at most 24 h) from any service on this account, independently of whether EC2 ran until midnight. Fees, future ends and month-long billing intervals cannot advance that marker. This is a freshness floor, **not** proof that no late bill items exist. Unsupported/empty days and days with more than 5,000 candidates fail closed; collection accepts D-2 through D-364.
- Read native CloudWatch `CPUUtilization` `Average`, `Maximum` and `SampleCount` in regional batches. In `machine_utilization_daily`, `machine_id` is the EC2 instance ID, `cluster_id` is empty and `resource_class` is `ec2`. `cpu_percent_sum = Average × SampleCount`; sum the numerators and sample counts before dividing across days. `cpu_peak_percent` is CloudWatch's observed maximum, **not** a five-minute average peak. A measured zero has samples. No observations are N/A, not 0%; a missing day is not an idle fleet. AWS never uses `cpu_sample_minutes` as the denominator or writes fabricated memory observations.
- The writer commits the scoped machine facts and a billing progress marker in `cost_job_state` together. It permits newly discovered IDs, but rejects a shrinking/swapped set or a regressed marker. It does not persist a second inventory. The existing Tencent worker adds minute-window contributions and is not used for AWS whole-day replacement.
- A historical read-only canary for Beijing 2026-11-27 measured all 541 candidates in 4 regions. Against 23,672 five-minute buckets and 116,496 native observations, counts and peaks matched and maximum mean difference was `1.42e-14` percentage points. [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/) counts up to five statistics for the same metric in a request as one billing unit; at 395 instances/day and $0.01/1,000, about $0.12/month before retries, plus the separate BigQuery charge.

## Cut over from PR #1002 (operator action, not automatic)

1. Pause any legacy AWS writers. Before switching the reader, inspect `information_schema.tables` for `aws_ec2_utilization_inventory_day` and `aws_ec2_utilization_daily`; if present, check row counts and dates for this account in **both**. An empty daily table does not guarantee an empty inventory. Keep the old reader/image and all legacy data until reconciliation succeeds.
2. The target requires `cost_job_state` (001), `machine_utilization_daily` (031), and [migration 033](../sql/033_add_ec2_machine_sample_count.sql) for nullable `cpu_sample_count` and one `utilization:aws-ec2:946646677266` guard row. Apply explicitly; verify the column with `SHOW CREATE TABLE machine_utilization_daily` and the key in `cost_job_state`. Do **not** apply 032 to set up a new deployment. Existing Tencent rows need no rewrite; old Tencent readers do not use the new column.
3. If neither legacy table contains data, start with a one-day canary. Otherwise stage the new writer first (old reader stays live), replay one in-scope legacy day at a time, and reconcile by exact `(region, instance_id)`, not just row count. Every legacy inventory ID and daily row must be present; require no billing-watermark regression, and verify saved sample counts, sums and peaks against prior observations (review late corrections explicitly). A previously missing metric can become measured, not vice versa. If a date is outside the replay horizon, any ID is lost, or reconciliation fails, **stop**: retain the old reader/tables and arrange a separately reviewed historical transfer before cutover. Do not delete or silently omit legacy history.
4. Switch the Dashboard reader only after all affected days reconcile. No migration here drops legacy tables. The 365-day query window is not a retention job: before enabling recurring writes, agree bounded expiry for this AWS account and monitor shared table bytes (they also count toward Tencent's existing physical-size budget). Do not broaden Tencent maintenance or delete other accounts' rows.
