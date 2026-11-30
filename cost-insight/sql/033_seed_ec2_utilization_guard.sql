-- A fixed row must exist before even the first day can lock it. Never reset an existing cursor.
INSERT INTO cost_job_state (job_name, watermark_json)
VALUES ('utilization:aws-ec2:946646677266', JSON_OBJECT())
ON DUPLICATE KEY UPDATE job_name = job_name;
