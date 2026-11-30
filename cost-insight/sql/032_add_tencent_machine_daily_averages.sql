-- Apply after 031, before deploying the Tencent daily writer or reader.
-- An imported NULL is authoritative missing data, not a legacy minute-derived fact.
ALTER TABLE machine_utilization_daily
  ADD COLUMN cpu_daily_avg_percent DOUBLE NULL,
  ADD COLUMN memory_daily_avg_percent DOUBLE NULL,
  ADD COLUMN tencent_daily_imported BOOLEAN NOT NULL DEFAULT FALSE;
