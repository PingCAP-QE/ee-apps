from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from ci_dashboard.common.db import install_sqlite_functions


@pytest.fixture(autouse=True)
def local_api_auth(monkeypatch):
    # Query tests use explicit local-development mode; auth tests re-enable the gate.
    from ci_dashboard.api.auth import _warn_configuration, get_api_clients, get_identity_verifier

    monkeypatch.setenv("CI_DASHBOARD_AUTH_DISABLED", "true")
    monkeypatch.delenv("CI_DASHBOARD_API_CLIENTS_JSON", raising=False)
    get_identity_verifier.cache_clear()
    get_api_clients.cache_clear()
    _warn_configuration.cache_clear()
    yield
    get_identity_verifier.cache_clear()
    get_api_clients.cache_clear()
    _warn_configuration.cache_clear()


def _create_test_schema(engine: Engine) -> None:
    statements = [
        """
        CREATE TABLE prow_jobs (
          id INTEGER PRIMARY KEY,
          prowJobId TEXT NOT NULL,
          namespace TEXT NOT NULL,
          jobName TEXT NOT NULL,
          type TEXT NOT NULL,
          state TEXT NOT NULL,
          optional INTEGER,
          report INTEGER,
          org TEXT NOT NULL,
          repo TEXT NOT NULL,
          base_ref TEXT,
          pull INTEGER,
          context TEXT,
          url TEXT NOT NULL,
          author TEXT,
          retest INTEGER,
          event_guid TEXT,
          startTime TEXT,
          completionTime TEXT,
          spec TEXT,
          status TEXT
        )
        """,
        """
        CREATE TABLE ci_job_state (
          job_name TEXT PRIMARY KEY,
          watermark_json TEXT NOT NULL,
          last_started_at TEXT NULL,
          last_succeeded_at TEXT NULL,
          last_status TEXT NOT NULL DEFAULT 'never',
          last_error TEXT NULL,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE ci_l1_builds (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_prow_row_id INTEGER NULL,
          source_prow_job_id TEXT NULL UNIQUE,
          namespace TEXT NULL,
          job_name TEXT NULL,
          job_type TEXT NULL,
          state TEXT NOT NULL,
          optional INTEGER NOT NULL DEFAULT 0,
          report INTEGER NOT NULL DEFAULT 0,
          org TEXT NULL,
          repo TEXT NULL,
          repo_full_name TEXT NULL,
          base_ref TEXT NULL,
          pr_number INTEGER NULL,
          is_pr_build INTEGER NOT NULL DEFAULT 0,
          context TEXT NULL,
          url TEXT NULL,
          normalized_build_url TEXT NULL,
          author TEXT NULL,
          retest INTEGER NULL,
          event_guid TEXT NULL,
          build_id TEXT NULL,
          pod_name TEXT NULL,
          pending_time TEXT NULL,
          start_time TEXT NULL,
          completion_time TEXT NULL,
          queue_wait_seconds INTEGER NULL,
          run_seconds INTEGER NULL,
          total_seconds INTEGER NULL,
          head_sha TEXT NULL,
          target_branch TEXT NULL,
          cloud_phase TEXT NOT NULL DEFAULT 'TENCENT',
          build_system TEXT NOT NULL DEFAULT 'UNKNOWN',
          jenkins_blocked_subtasks_sum INTEGER NULL,
          jenkins_buildable_subtasks_sum INTEGER NULL,
          jenkins_queue_total_subtasks_sum INTEGER NULL,
          jenkins_building_subtasks_sum INTEGER NULL,
          jenkins_subtask_count INTEGER NULL,
          log_gcs_uri TEXT NULL,
          error_l1_category TEXT NULL,
          error_l2_subcategory TEXT NULL,
          revise_error_l1_category TEXT NULL,
          revise_error_l2_subcategory TEXT NULL,
          is_flaky INTEGER NOT NULL DEFAULT 0,
          is_retry_loop INTEGER NOT NULL DEFAULT 0,
          has_flaky_case_match INTEGER NOT NULL DEFAULT 0,
          failure_category TEXT NULL,
          failure_subcategory TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE ci_l1_jenkins_build_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_id TEXT NOT NULL UNIQUE,
          event_type TEXT NOT NULL,
          event_time TEXT NULL,
          received_at TEXT NOT NULL,
          normalized_build_url TEXT NULL,
          build_url TEXT NULL,
          result TEXT NULL,
          payload_json TEXT NOT NULL,
          processing_status TEXT NOT NULL DEFAULT 'RECEIVED',
          last_error TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE ci_l1_pr_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          event_key TEXT NOT NULL,
          event_time TEXT NOT NULL,
          event_type TEXT NOT NULL,
          actor_login TEXT NULL,
          comment_id INTEGER NULL,
          comment_body TEXT NULL,
          retest_event INTEGER NOT NULL DEFAULT 0,
          commit_sha TEXT NULL,
          target_branch TEXT NULL,
          head_ref TEXT NULL,
          head_sha TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(repo, pr_number, event_key)
        )
        """,
        """
        CREATE TABLE github_tickets (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          type TEXT NOT NULL,
          repo TEXT NOT NULL,
          number INTEGER NOT NULL,
          title TEXT NULL,
          body TEXT NULL,
          labels TEXT NULL,
          comments TEXT NULL,
          state TEXT NULL,
          created_at TEXT NULL,
          updated_at TEXT NULL,
          closed_at TEXT NULL,
          merged INTEGER NULL,
          merged_at TEXT NULL,
          review TEXT NULL,
          review_comments TEXT NULL,
          timeline TEXT NULL,
          branches TEXT NULL
        )
        """,
        """
        CREATE TABLE problem_case_runs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          branch TEXT NULL,
          suite_name TEXT NULL,
          case_name TEXT NULL,
          flaky INTEGER NOT NULL DEFAULT 0,
          timecost_ms INTEGER NULL,
          report_time TEXT NULL,
          build_url TEXT NULL,
          normalized_build_key TEXT NULL,
          cloud_phase TEXT NULL,
          reason TEXT NULL
        )
        """,
        """
        CREATE TABLE ci_l1_flaky_issues (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          issue_number INTEGER NOT NULL,
          issue_url TEXT NOT NULL,
          issue_title TEXT NOT NULL,
          case_name TEXT NOT NULL,
          issue_status TEXT NOT NULL,
          issue_branch TEXT NULL,
          branch_source TEXT NOT NULL DEFAULT 'unknown',
          issue_created_at TEXT NOT NULL,
          issue_updated_at TEXT NOT NULL,
          issue_closed_at TEXT NULL,
          last_reopened_at TEXT NULL,
          reopen_count INTEGER NOT NULL DEFAULT 0,
          source_ticket_id INTEGER NOT NULL,
          source_ticket_updated_at TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(repo, issue_number)
        )
        """,
        """
        CREATE TABLE ci_l1_flaky_issue_pr_links (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          issue_repo TEXT NOT NULL,
          issue_number INTEGER NOT NULL,
          pr_repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          pr_url TEXT NOT NULL,
          pr_title TEXT NOT NULL,
          link_type TEXT NOT NULL,
          source_event_type TEXT NOT NULL,
          source_event_id INTEGER NULL,
          linked_at TEXT NOT NULL,
          source_ticket_updated_at TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(issue_repo, issue_number, pr_repo, pr_number)
        )
        """,
        """
        CREATE TABLE ci_l1_flaky_linked_prs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          pr_repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          pr_url TEXT NOT NULL,
          pr_title TEXT NOT NULL,
          pr_state TEXT NOT NULL,
          pr_created_at TEXT NOT NULL,
          pr_closed_at TEXT NULL,
          pr_merged_at TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(pr_repo, pr_number)
        )
        """,
        """
        CREATE INDEX idx_ci_l1_flaky_linked_prs_state_time
        ON ci_l1_flaky_linked_prs (pr_state, pr_merged_at)
        """,
        """
        CREATE TABLE ci_l1_pod_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_project TEXT NOT NULL,
          cluster_name TEXT NULL,
          location TEXT NULL,
          namespace_name TEXT NULL,
          pod_name TEXT NULL,
          pod_uid TEXT NULL,
          event_reason TEXT NULL,
          event_type TEXT NULL,
          event_message TEXT NULL,
          event_timestamp TEXT NOT NULL,
          receive_timestamp TEXT NOT NULL,
          first_timestamp TEXT NULL,
          last_timestamp TEXT NULL,
          reporting_component TEXT NULL,
          reporting_instance TEXT NULL,
          source_insert_id TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(source_project, source_insert_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ci_l1_pod_container_exits (
          archive_key CHAR(64) PRIMARY KEY,
          source_project VARCHAR(128) NOT NULL,
          cluster_name VARCHAR(128) NULL,
          location VARCHAR(64) NULL,
          namespace_name VARCHAR(255) NOT NULL,
          pod_name VARCHAR(255) NOT NULL,
          pod_uid VARCHAR(128) NOT NULL,
          node_name VARCHAR(255) NULL,
          container_name VARCHAR(255) NOT NULL,
          container_kind VARCHAR(16) NOT NULL,
          container_id VARCHAR(512) NULL,
          restart_count INT NOT NULL,
          exit_code INT NULL,
          exit_signal INT NULL,
          reason VARCHAR(128) NULL,
          message TEXT NULL,
          started_at DATETIME NULL,
          finished_at DATETIME NULL,
          observed_at DATETIME NOT NULL,
          failed TINYINT NOT NULL,
          log_status VARCHAR(64) NOT NULL,
          log_text MEDIUMTEXT NULL,
          log_truncated TINYINT NOT NULL DEFAULT 0,
          log_tail_lines INT NULL,
          log_limit_bytes INT NULL,
          log_attempts INT NOT NULL DEFAULT 0,
          log_observed_at DATETIME NULL
        );
        """,
        """
        CREATE TABLE ci_l1_pod_lifecycle (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_project TEXT NOT NULL,
          cluster_name TEXT NULL,
          location TEXT NULL,
          namespace_name TEXT NULL,
          pod_name TEXT NULL,
          pod_uid TEXT NULL,
          build_system TEXT NOT NULL DEFAULT 'UNKNOWN',
          pod_labels_json TEXT NULL,
          pod_annotations_json TEXT NULL,
          metadata_observed_at TEXT NULL,
          pod_created_at TEXT NULL,
          abnormal_reason TEXT NULL,
          abnormal_message TEXT NULL,
          pod_author TEXT NULL,
          pod_org TEXT NULL,
          pod_repo TEXT NULL,
          jenkins_label TEXT NULL,
          ci_job TEXT NULL,
          source_prow_job_id TEXT NULL,
          normalized_build_url TEXT NULL,
          repo_full_name TEXT NULL,
          job_name TEXT NULL,
          scheduled_at TEXT NULL,
          first_pulling_at TEXT NULL,
          first_pulled_at TEXT NULL,
          first_created_at TEXT NULL,
          first_started_at TEXT NULL,
          last_failed_scheduling_at TEXT NULL,
          failed_scheduling_count INTEGER NOT NULL DEFAULT 0,
          last_event_at TEXT NULL,
          schedule_to_started_seconds INTEGER NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(source_project, namespace_name, pod_uid, pod_name)
        )
        """,
        """
        CREATE TABLE roster_groups (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          lark_group_id TEXT NOT NULL UNIQUE,
          parent_id INTEGER NULL,
          name TEXT NOT NULL,
          manager_id INTEGER NULL,
          path TEXT NULL,
          is_active INTEGER NOT NULL DEFAULT 1,
          last_seen_at TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE roster_employees (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          lark_id TEXT NULL,
          name TEXT NOT NULL,
          en_name TEXT NULL,
          employee_no TEXT NULL,
          email TEXT NULL,
          github_id TEXT NULL,
          join_time TEXT NULL,
          manager_id INTEGER NULL,
          manager_path TEXT NULL,
          group_id INTEGER NULL,
          group_path TEXT NULL,
          is_active INTEGER NOT NULL DEFAULT 1,
          last_seen_at TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE cost_sources (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          billing_account_id TEXT NULL,
          display_name TEXT NULL,
          purpose TEXT NULL,
          is_active INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(vendor, account_id)
        )
        """,
        """
        CREATE TABLE cost_attribution_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          usage_date TEXT NOT NULL,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          service_name TEXT NULL,
          sku_name TEXT NULL,
          usage_type TEXT NULL,
          cost_driver_key TEXT NULL,
          region TEXT NULL,
          org TEXT NULL,
          repo TEXT NULL,
          target_branch TEXT NULL,
          resource_name TEXT NULL,
          vendor_tags_json TEXT NULL,
          source_allocation_scope TEXT NOT NULL DEFAULT 'direct',
          namespace TEXT NULL,
          author TEXT NULL,
          owner TEXT NULL,
          service TEXT NULL,
          project TEXT NULL,
          service_exec_id TEXT NULL,
          attribution_key TEXT NULL,
          attribution_source TEXT NOT NULL,
          attribution_status TEXT NOT NULL,
          allocate_method TEXT NULL,
          employee_id INTEGER NULL,
          group_id INTEGER NULL,
          manager_id INTEGER NULL,
          usage_seconds REAL NULL,
          list_cost REAL NULL,
          effective_cost REAL NULL,
          credit_amount REAL NULL,
          net_cost REAL NULL,
          currency TEXT NOT NULL DEFAULT 'USD',
          source_rows INTEGER NOT NULL DEFAULT 0,
          dimension_hash TEXT NOT NULL,
          source_summary_row_hash TEXT NULL,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE cost_kubernetes_workload_allocation_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          usage_date TEXT NOT NULL,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          cluster_name TEXT NULL,
          cluster_location TEXT NULL,
          allocation_scope TEXT NOT NULL,
          cost_component TEXT NOT NULL,
          namespace TEXT NULL,
          workload_name TEXT NULL,
          workload_type TEXT NULL,
          author TEXT NULL,
          org TEXT NULL,
          repo TEXT NULL,
          target_branch TEXT NULL,
          allocation_weight REAL NOT NULL,
          source_node_list_cost REAL NOT NULL,
          list_cost REAL NOT NULL,
          allocation_method TEXT NOT NULL,
          allocation_version TEXT NOT NULL,
          dimension_hash TEXT NOT NULL,
          source_summary_row_hash TEXT NULL,
          allocation_group_hash TEXT NULL,
          calculated_at TEXT NULL,
          updated_at TEXT NULL,
          UNIQUE(usage_date, dimension_hash)
        )
        """,
        """
        CREATE TABLE cost_kubernetes_workload_allocation_source_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          usage_date TEXT NOT NULL,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          source_summary_row_hash TEXT NOT NULL,
          allocation_group_hash TEXT NOT NULL,
          source_list_cost REAL NOT NULL,
          allocation_version TEXT NOT NULL,
          calculated_at TEXT NULL,
          updated_at TEXT NULL,
          UNIQUE(vendor, account_id, usage_date, source_summary_row_hash)
        )
        """,
        """
        CREATE TABLE cost_kubernetes_pvc_pod_mapping (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          persistent_volume_name TEXT NOT NULL,
          pod_uid TEXT NOT NULL,
          author TEXT NULL,
          org TEXT NULL,
          repo TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(vendor, account_id, persistent_volume_name, pod_uid)
        )
        """,
        """
        CREATE TABLE cost_budgets (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          vendor TEXT NULL,
          accounts TEXT NULL,
          projects TEXT NULL,
          team TEXT NULL,
          platform TEXT NULL,
          scope_key TEXT NULL,
          cost_basis TEXT NOT NULL DEFAULT 'list_cost',
          period_start_date TEXT NOT NULL,
          period_end_date TEXT NOT NULL,
          budget_name TEXT NULL,
          label_filters TEXT NULL,
          filter_hash TEXT NULL,
          group_id INTEGER NULL,
          manager_id INTEGER NULL,
          repo TEXT NULL,
          budget_amount REAL NOT NULL,
          source_type TEXT NOT NULL DEFAULT 'manual',
          source_ref TEXT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE cost_unmatched_resource_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          billing_account_id TEXT NULL,
          export_partition_date TEXT NOT NULL,
          usage_date TEXT NOT NULL,
          service_name TEXT NULL,
          sku_name TEXT NULL,
          namespace TEXT NULL,
          org TEXT NULL,
          repo TEXT NULL,
          target_branch TEXT NULL,
          vendor_tags_json TEXT NULL,
          author TEXT NULL,
          resource_name TEXT NOT NULL,
          usage_seconds REAL NULL,
          list_cost REAL NULL,
          effective_cost REAL NULL,
          credit_amount REAL NULL,
          net_cost REAL NULL,
          source_export_time TEXT NULL,
          source_row_hash TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(vendor, account_id, export_partition_date, source_row_hash)
        )
        """,
        """
        CREATE TABLE cost_bq_export_summary_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          export_partition_date TEXT NOT NULL,
          usage_date TEXT NOT NULL,
          source_row_hash TEXT NOT NULL,
          UNIQUE(vendor, account_id, export_partition_date, source_row_hash)
        )
        """,
        """
        CREATE TABLE cost_unattached_block_volume_daily (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          snapshot_date TEXT NOT NULL,
          vendor TEXT NOT NULL,
          account_id TEXT NOT NULL,
          region TEXT NOT NULL,
          availability_zone TEXT NULL,
          volume_id TEXT NOT NULL,
          state TEXT NOT NULL,
          size_gib REAL NULL,
          tags_json TEXT NULL,
          owner TEXT NULL,
          owner_source TEXT NULL,
          first_seen_available TEXT NOT NULL,
          source_created_at TEXT NULL,
          observed_at TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(snapshot_date, vendor, account_id, region, volume_id)
        )
        """,
    ]
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)


@pytest.fixture()
def sqlite_engine(tmp_path: Path) -> Engine:
    db_path = tmp_path / "ci-dashboard-test.sqlite"
    engine = create_engine(f"sqlite+pysqlite:///{db_path}", future=True)
    install_sqlite_functions(engine)
    _create_test_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()
