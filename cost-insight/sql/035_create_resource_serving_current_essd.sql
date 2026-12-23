-- Reader/verifier support must be deployed before compact current writers.
-- No historical tables, pointers or existing completion certificates are changed.
CREATE TABLE IF NOT EXISTS cost_resource_serving_current_essd_disk (
  id BIGINT NOT NULL AUTO_INCREMENT,
  vendor VARCHAR(32) COLLATE utf8mb4_bin NOT NULL,
  account_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
  usage_date DATE NOT NULL,
  resource_group_key CHAR(64) COLLATE utf8mb4_bin NOT NULL,
  resource_id VARCHAR(1024) NOT NULL,
  resource_name VARCHAR(512) NOT NULL,
  service_name VARCHAR(255) NOT NULL,
  currency CHAR(3) NOT NULL,
  representative_labels_json JSON NOT NULL,
  allocation_fingerprint CHAR(64) COLLATE utf8mb4_bin NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_current_essd_disk (vendor,account_id,usage_date,resource_group_key),
  KEY idx_current_essd_vector (vendor,account_id,usage_date,allocation_fingerprint)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS cost_resource_serving_current_essd_member (
  id BIGINT NOT NULL AUTO_INCREMENT,
  vendor VARCHAR(32) COLLATE utf8mb4_bin NOT NULL,
  account_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
  usage_date DATE NOT NULL,
  allocation_fingerprint CHAR(64) COLLATE utf8mb4_bin NOT NULL,
  member_index INT NOT NULL,
  currency CHAR(3) NOT NULL,
  owner_key CHAR(64) NOT NULL,
  owner VARCHAR(255) NOT NULL DEFAULT '',
  group_id BIGINT NULL,
  manager_id BIGINT NULL,
  project VARCHAR(255) NULL,
  detail_list_cost DECIMAL(16,9) NOT NULL,
  fallback_list_cost DECIMAL(16,9) NOT NULL,
  list_cost DECIMAL(16,9) NOT NULL,
  effective_cost DECIMAL(16,9) NULL,
  credit_amount DECIMAL(16,9) NULL,
  net_cost DECIMAL(16,9) NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_current_essd_member (vendor,account_id,usage_date,allocation_fingerprint,member_index),
  KEY idx_current_essd_owner_date (vendor,account_id,owner_key,usage_date),
  KEY idx_current_essd_group_date (vendor,account_id,group_id,usage_date),
  KEY idx_current_essd_project_date (vendor,account_id,project,usage_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
