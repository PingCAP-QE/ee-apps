-- Forward-only. No reads, rewrites or drops of legacy 032 tables; see the cutover runbook.
ALTER TABLE machine_utilization_daily ADD COLUMN IF NOT EXISTS cpu_sample_count INT NULL
  COMMENT 'AWS native CPU observations (not minutes), NULL for Tencent';

-- A fixed row must exist before even the first day can lock it. Never reset an existing cursor.
INSERT INTO cost_job_state (job_name, watermark_json)
VALUES ('utilization:aws-ec2:946646677266', JSON_OBJECT())
ON DUPLICATE KEY UPDATE job_name = job_name;
