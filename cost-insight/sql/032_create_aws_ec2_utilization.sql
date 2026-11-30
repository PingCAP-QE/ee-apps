-- Explicit opt-in. usage_date is a Beijing date. CPU SampleCount is not minutes.
CREATE TABLE IF NOT EXISTS aws_ec2_utilization_inventory_day (
  account_id VARCHAR(32) NOT NULL,
  usage_date DATE NOT NULL,
  inventory_json JSON NOT NULL,
  PRIMARY KEY (account_id, usage_date)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;

CREATE TABLE IF NOT EXISTS aws_ec2_utilization_daily (
  account_id VARCHAR(32) NOT NULL,
  usage_date DATE NOT NULL,
  region VARCHAR(64) NOT NULL,
  instance_id VARCHAR(32) NOT NULL,
  cpu_percent_sum DOUBLE NOT NULL,
  cpu_sample_count INT NOT NULL,
  cpu_peak_percent DOUBLE NULL,
  PRIMARY KEY (account_id, usage_date, region, instance_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
