# AWS EC2 daily CPU

One billed instance × one Beijing day, account `946646677266`, CPU only. Billing supplies the population; CloudWatch supplies the numbers. No EC2 list, Pod, memory, new agent, Detailed Monitoring or CloudTrail. No AWS-specific table, schema change or manual seed.

## Plan, dispatch, measure

```bash
export COST_INSIGHT_BILLING_BQ_PROJECT=pingcap-testing-account
export COST_INSIGHT_BILLING_BQ_LOCATION=US
ACCOUNT=946646677266
# Billing preflight: counts only, no database or CloudWatch connection.
cost-insight plan-aws-ec2-utilization --usage-day "$DAY" --dry-run
# Write one billed row and one durable utilization_task per newly discovered machine-day.
cost-insight plan-aws-ec2-utilization --usage-day "$DAY"
# Dispatch existing task references to the configured utilization Kafka topic.
cost-insight utilization-dispatch --account-id "$ACCOUNT" --limit 1000
# The shared consumer routes both accounts; use the existing Tencent profile and Kafka group.
cost-insight utilization-worker --profile "$TENCENT_PROFILE" --limit 1000
```

The planner uses the billing BigQuery identity. Workers need a short-lived AWS role in this account with `cloudwatch:GetMetricData`; STS verifies the account before reading metrics. Upgrade **all** consumers in the group, and verify signed STS and CloudWatch reads from `prow/apps`, before dispatching any EC2 tasks. Old consumers do not know these references. Existing Tencent invocations and Pod contracts stay unchanged. Neither a successful plan nor an empty Kafka poll proves a day is complete.

**Date-scoped backfill:** plan one day, then run `cost-insight utilization-worker --account-id "$ACCOUNT" --machine-usage-day "$DAY" --limit 1000`. Like Tencent's direct backfill, this uses the same stored tasks and worker without reading unrelated Kafka messages. Check `checkpoint_counts`: the day's `done` count must equal the fresh plan's candidate count, with no outstanding tasks. Exit 2 means the day is not done. A polled batch can be smaller than the day; if only unattempted tasks remain, drain the next bounded batch of the **same day**. On retry, missing CPU, fencing or a provider/DB error, stop and investigate; don't advance the dates. The EC2 dispatcher recovers unclaimed tasks and abandoned leases, but does not continually requeue a failed historical query. Its `retry` checkpoint stays visible; use the date-scoped worker after investigating and after the retry delay. Successful machines retain their results. Replanning is not a forced refresh of completed measurements; a corrected historical reading needs an explicit, reviewed repair. Use a pinned image and an in-cluster coordinator for a production replay: explicit dates, sequential windows of at most five days, one active child Job. No automatic deployment, backfill or schedule is provided here.

## What is measured

- The planner reads the existing raw CUR once (2 GiB scan cap), not the cost summary, which lost instance IDs and intervals. Qualifying positive EC2 runtime must overlap the requested day, including for terminated machines. Latest completed positive metered usage (at most 24 hours per interval) from any service in the same account must reach the end of that day; fees and future ends are not evidence. This is a freshness floor, not billing finality. Empty, invalid or over-5,000 populations fail closed. Accepted dates are D-2 through D-364. Replanning allows additions, not removed IDs or regressed billing progress.
- Within a region the worker groups compatible tasks and queries `AWS/EC2:CPUUtilization` by `InstanceId`, daily `Average` and `Maximum`. For example, Beijing November 27 is `[November 26 16:00, November 27 16:00)` UTC. It writes a measured pair and completes that machine's lease in the same transaction. An absent measurement remains N/A and is retried; measured `(0, 0)` is a completed result. An account-day can therefore have both measured and pending machines.
- Facts use `machine_utilization_daily`, `resource_class='ec2'`, empty `cluster_id`, `machine_id=instance_id`. EC2 stores one native average directly in `cpu_percent_sum` and its peak in `cpu_peak_percent`; minute fields stay zero. A NULL peak distinguishes an unmeasured row. Do not use Tencent's sum/minutes formula for EC2 or use the daily means to infer a sample-weighted multi-day mean. The Dashboard reads these percentages directly.

## Cutover from #1002

Stop old AWS writers before planning. The old inventory and `sync-aws-ec2-utilization --publish` commands have been removed, not reinterpreted as successful plans. Check `information_schema.tables` for `aws_ec2_utilization_inventory_day` and `aws_ec2_utilization_daily`, and check both for rows in this account. The obsolete 032 CREATE script is retired; do not reuse that number. Nothing here drops a table or deletes legacy data. Only existing migrations 001 and 031 are needed on a fresh database.

If either old table contains data, keep the old reader live while staging the new path. For each affected day compare the exact `(region, instance_id)` set, billing progress, peak and old weighted mean (`cpu_percent_sum / NULLIF(cpu_sample_count,0)`). Inspect earlier experimental shared EC2 rows for weighted sums as well: keep an independent snapshot/old reader until replay is reconciled. A missing observation may become measured, not the reverse. Stop if older history is outside replay range or any comparison fails; do not switch readers or drop data. `utilization-maintain --account-id 946646677266` only removes expired EC2 task checkpoints in bounded batches; it does not delete facts. Tencent's physical-byte limit counts these shared tables, including EC2 bytes, even though its row counts and writes are account-scoped. Gate recurring EC2 dispatch on agreed fact retention and shared storage headroom; stop the EC2 planner and dispatcher if that headroom is exhausted.
