-- Keep historical estimates separate from observed minute statistics.
ALTER TABLE machine_utilization_daily ADD COLUMN historical_avg_json JSON NULL;
