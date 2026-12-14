"""V3 owned tables. Creation is an explicit offline migration/operator action."""

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Date,
    Double,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy import (
    DateTime as SQLDateTime,
)
from sqlalchemy.dialects.mysql import DATETIME

# Preserve DB-clock evidence precision on TiDB/MySQL; SQLite stays portable.
DateTime = SQLDateTime().with_variant(DATETIME(fsp=6), "mysql")
metadata = MetaData()
ID_TYPE = BigInteger().with_variant(Integer, "sqlite")
_MYSQL_OPTIONS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_bin"}

# Tencent: sample_minutes is billed existence minutes and percent_sum is the provider
# daily mean times those minutes; peak_percent is that day's largest one-minute mean.
# Legacy rows kept sample_minutes == -1 with the mean in percent_sum and no peak.
# AWS: cpu_percent_sum is the native daily mean, never multiplied/divided by minutes.
# cpu_sample_minutes holds whole CUR billed runtime minutes; 0 also covers unknown legacy rows.
# Azure: both percent_sum columns hold native daily means; peak NULL means unmeasured.
# Both sample_minutes columns copy the same billed-compute approximation, not metric coverage.
# Unknown duration uses 0 without invalidating a measured daily mean/peak pair.
_machine_stats = (
    Column("cpu_percent_sum", Double, nullable=False),
    Column("cpu_sample_minutes", Integer, nullable=False),
    Column("cpu_peak_percent", Double),
    Column("memory_percent_sum", Double, nullable=False),
    Column("memory_sample_minutes", Integer, nullable=False),
    Column("memory_peak_percent", Double),
)
_workload_stats = (
    Column("cpu_used", Double, nullable=False),
    Column("cpu_requested", Double, nullable=False),
    Column("memory_used", Double, nullable=False),
    Column("memory_requested", Double, nullable=False),
    Column("cpu_matched_pod_minutes", BigInteger, nullable=False),
    Column("memory_matched_pod_minutes", BigInteger, nullable=False),
    Column("expected_pod_minutes", BigInteger, nullable=False),
)
MACHINE_STATS = tuple(column.name for column in _machine_stats)
WORKLOAD_STATS = tuple(column.name for column in _workload_stats)


machines = Table(
    "machine_utilization_daily",
    metadata,
    Column("id", ID_TYPE, primary_key=True, autoincrement=True),
    Column("account_id", String(36), nullable=False),
    Column("region", String(64), nullable=False),
    Column("cluster_id", String(128), nullable=False, default=""),
    Column("machine_id", String(255), nullable=False),
    Column("usage_date", Date, nullable=False),
    Column("resource_class", String(32), nullable=False),
    *_machine_stats,
    UniqueConstraint(
        "account_id",
        "region",
        "cluster_id",
        "machine_id",
        "usage_date",
        name="uq_machine_utilization_day",
    ),
    **_MYSQL_OPTIONS,
)
Index("ix_machine_utilization_date", machines.c.account_id, machines.c.usage_date)

workloads = Table(
    "workload_utilization_daily",
    metadata,
    Column("account_id", String(32), primary_key=True),
    Column("usage_date", Date, primary_key=True),
    Column("group_key", String(64), primary_key=True),
    Column("labels_json", JSON, nullable=False),
    *_workload_stats,
    **_MYSQL_OPTIONS,
)

contexts = Table(
    "pod_utilization_context",
    metadata,
    Column("id", ID_TYPE, primary_key=True, autoincrement=True),
    Column("context_key", String(64), nullable=False, unique=True),
    Column("account_id", String(32), nullable=False),
    Column("cluster_id", String(128), nullable=False),
    Column("namespace", String(128), nullable=False),
    Column("pod_uid", String(255), nullable=False),
    Column("pod_name", String(255), nullable=False),
    Column("node_instance_id", String(255)),
    Column("cpu_request_cores", Double),
    Column("memory_request_bytes", Double),
    Column("labels_json", JSON, nullable=False),
    Column("observed_from", DateTime, nullable=False),
    Column("observed_until", DateTime, nullable=False),
    Column("closed_at", DateTime),
    Column("planned_until", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
    **_MYSQL_OPTIONS,
)
Index("ix_pod_context_expiry", contexts.c.expires_at, contexts.c.id)
Index("ix_pod_context_identity", contexts.c.account_id, contexts.c.cluster_id, contexts.c.pod_uid)

tasks = Table(
    "utilization_task",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("account_id", String(36), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("context_id", BigInteger),
    Column("payload_json", JSON, nullable=False),
    Column("window_start", DateTime, nullable=False),
    Column("window_end", DateTime, nullable=False),
    Column("due_at", DateTime, nullable=False),
    Column("deadline_at", DateTime, nullable=False),
    Column("status", String(16), nullable=False),
    Column("lease_token", String(64)),
    Column("lease_until", DateTime),
    Column("dispatched_at", DateTime),
    **_MYSQL_OPTIONS,
)
Index("ix_utilization_task_due", tasks.c.account_id, tasks.c.status, tasks.c.due_at)
Index("ix_utilization_task_expiry", tasks.c.deadline_at, tasks.c.id)
Index("ix_utilization_task_context", tasks.c.context_id)
# Azure round evidence is separate from the shared provider task schema. These
# tables are installed only by migration 034, never by a collection entrypoint.
azure_members = Table(
    "azure_utilization_member", metadata,
    Column("round_no", BigInteger, primary_key=True, autoincrement=False),
    Column("task_id", String(64), primary_key=True),
    Column("task_hash", String(64), nullable=False),
    Column("header_hash", String(64), nullable=False),
    Column("inherited_hash", String(64)),
    Column("initial_op", String(48)),
    Column("completed_op", String(48)),
    Column("owner_op", String(48)),
    **_MYSQL_OPTIONS,
)
Index("ix_azure_member_remaining", azure_members.c.round_no, azure_members.c.completed_op, azure_members.c.task_id)
azure_operations = Table(
    "azure_utilization_operation", metadata,
    Column("operation_id", String(48), primary_key=True),
    Column("round_no", BigInteger, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("epoch", String(32), nullable=False),
    Column("state", String(16), nullable=False),
    Column("lease_until", DateTime, nullable=False),
    Column("result_json", JSON),
    **_MYSQL_OPTIONS,
)
Index("ix_azure_round_operations", azure_operations.c.round_no, azure_operations.c.operation_id)
Index("ix_azure_unresolved", azure_operations.c.round_no, azure_operations.c.state, azure_operations.c.lease_until)
# Shared Tencent byte admission intentionally retains its existing table scope.
TABLES = (machines, workloads, contexts, tasks)
AZURE_EVIDENCE_TABLES = (azure_members, azure_operations)
