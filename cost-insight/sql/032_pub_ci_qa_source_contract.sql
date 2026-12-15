-- Forward-only schema support. No registry seed, source activation or data rebuild.
ALTER TABLE cost_bq_export_summary_daily
  ADD COLUMN source_payload_json JSON NULL
    COMMENT 'Full public billing source grain and original Decimal strings';

ALTER TABLE cost_sources
  ADD COLUMN billing_cutover_usage_date DATE NULL
    COMMENT 'Explicit billing-profile cutover; does not replace source_available_from';

-- Reader/materializer profile lookup follows exact attribution summary lineage.
CREATE INDEX idx_cost_summary_source_day_hash
  ON cost_bq_export_summary_daily (vendor, account_id, usage_date, source_row_hash);
