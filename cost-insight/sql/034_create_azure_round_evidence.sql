-- Forward-only Azure day round evidence. Authoring only; collection never applies DDL.
-- cost_job_state holds <=4KiB per-round headers and the permanent account high-water mark.
-- Retention is disabled unless explicitly requested at round close; no production TTL policy.
CREATE TABLE azure_utilization_member (
    round_no BIGINT NOT NULL,
    task_id VARCHAR(64) NOT NULL,
    task_hash VARCHAR(64) NOT NULL,
    header_hash VARCHAR(64) NOT NULL,
    inherited_hash VARCHAR(64) NULL,
    initial_op VARCHAR(48) NULL,
    completed_op VARCHAR(48) NULL,
    owner_op VARCHAR(48) NULL,
    PRIMARY KEY (round_no, task_id),
    KEY ix_azure_member_remaining (round_no, completed_op, task_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE azure_utilization_operation (
    operation_id VARCHAR(48) NOT NULL,
    round_no BIGINT NOT NULL,
    kind VARCHAR(16) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    epoch VARCHAR(32) NOT NULL,
    state VARCHAR(16) NOT NULL,
    lease_until DATETIME(6) NOT NULL,
    result_json JSON NULL,
    PRIMARY KEY (operation_id),
    KEY ix_azure_round_operations (round_no, operation_id),
    KEY ix_azure_unresolved (round_no, state, lease_until)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
