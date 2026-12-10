-- Forward-only: preserve full Azure subscription GUIDs in existing machine/task tables.
-- Apply after 031; do not narrow these columns on application rollback or alter Pod tables.
-- DDL is non-atomic: after failure inspect SHOW CREATE TABLE / SHOW INDEX before retrying.
ALTER TABLE machine_utilization_daily MODIFY account_id VARCHAR(36) NOT NULL;
ALTER TABLE utilization_task MODIFY account_id VARCHAR(36) NOT NULL;
