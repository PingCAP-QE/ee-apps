from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Mapping


def _read_required(environ: Mapping[str, str], key: str) -> str:
    value = environ.get(key)
    if value is None or value.strip() == "":
        raise ValueError(f"Missing required environment variable: {key}")
    return value


def _read_int(environ: Mapping[str, str], key: str, default: int) -> int:
    raw = environ.get(key, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{key} must be positive, got {raw!r}")
    return value


def _read_bool(environ: Mapping[str, str], key: str, default: bool) -> bool:
    raw = environ.get(key)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{key} must be a boolean, got {raw!r}")


def _read_csv(environ: Mapping[str, str], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = environ.get(key)
    if raw is None:
        return default
    values = tuple(item.strip() for item in raw.split(",") if item.strip())
    return values or default


@dataclass(frozen=True)
class DatabaseSettings:
    url: str | None
    host: str | None
    port: int | None
    user: str | None
    password: str | None
    database: str | None
    ssl_ca: str | None
    pool_size: int = 10
    max_overflow: int = 10
    pool_timeout_seconds: int = 5
    connect_timeout_seconds: int = 5
    read_timeout_seconds: int = 35
    write_timeout_seconds: int = 30
    query_timeout_seconds: int = 30


@dataclass(frozen=True)
class JobSettings:
    batch_size: int = 1000
    refresh_group_batch_size: int = 25
    refresh_build_limit: int = 5000
    force_flaky_stale_cleanup: bool = False


@dataclass(frozen=True)
class KafkaSettings:
    bootstrap_servers: tuple[str, ...] = ()
    jenkins_events_topic: str = "jenkins-event"
    jenkins_consumer_group: str = "ci-dashboard-v3-jenkins-worker"
    poll_timeout_ms: int = 1000
    # SASL/SCRAM credentials for the authenticated listener. Empty means "plain
    # connection, no SASL" so existing deployments keep working unchanged.
    sasl_username: str | None = None
    sasl_password: str | None = None
    # Strimzi serves the internal listener with the cluster's own CA, so the
    # client has to trust it explicitly when TLS is enabled.
    ssl_cafile: str | None = None


@dataclass(frozen=True)
class JenkinsSettings:
    internal_base_url: str | None = None
    username: str | None = None
    api_token: str | None = None
    http_timeout_seconds: int = 30
    progressive_probe_start: int = 2147483647


@dataclass(frozen=True)
class JenkinsIngestSettings:
    finished_event_type: str = "dev.cdevents.pipelinerun.finished.0.1.0"


@dataclass(frozen=True)
class ArchiveSettings:
    build_limit: int = 100
    log_tail_bytes: int = 524288
    gcs_bucket: str | None = None
    gcs_prefix: str = ""
    scan_orgs: tuple[str, ...] = ()
    scan_lookback_days: int | None = None


@dataclass(frozen=True)
class LLMSettings:
    provider: str = "noop"
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class AwsEbsSettings:
    regions: tuple[str, ...] = ()
    account_id: str | None = None
    owner_tag_keys: tuple[str, ...] = (
        "owner",
        "Owner",
        "owner_email",
        "ownerEmail",
        "github",
        "github_id",
        "user",
        "email",
    )


@dataclass(frozen=True)
class GcpBlockVolumeSettings:
    projects: tuple[str, ...] = ()
    owner_label_keys: tuple[str, ...] = (
        "owner",
        "owner_email",
        "ownerEmail",
        "github",
        "github_id",
        "user",
        "email",
    )


@dataclass(frozen=True)
class CostFreshnessSettings:
    enabled: bool = False
    project: str | None = None
    location: str = "us-west1"
    lookback_days: int = 14
    maximum_bytes_billed: int = 2147483648
    timeout_seconds: int = 30
    excluded_sources: tuple[str, ...] = ()


def _cost_freshness_settings(env: Mapping[str, str]) -> CostFreshnessSettings:
    enabled = _read_bool(env, "FRESHNESS_COST_BQ_ENABLED", False)
    project = (env.get("FRESHNESS_COST_BQ_PROJECT") or "").strip() or None
    location = env.get("FRESHNESS_COST_BQ_LOCATION", "us-west1").strip()
    lookback_days = _read_int(env, "FRESHNESS_COST_BQ_LOOKBACK_DAYS", 14)
    if enabled and (not project or not re.fullmatch(r"[a-z][a-z0-9-]{4,61}[a-z0-9]", project)):
        raise ValueError("FRESHNESS_COST_BQ_PROJECT must be an explicit GCP project ID")
    if enabled and not location:
        raise ValueError("FRESHNESS_COST_BQ_LOCATION must not be empty")
    if not 8 <= lookback_days <= 62:
        raise ValueError("FRESHNESS_COST_BQ_LOOKBACK_DAYS must be between 8 and 62")
    excluded = _read_csv(env, "FRESHNESS_COST_BQ_EXCLUDED_SOURCES", ())
    if any(not re.fullmatch(r"[a-z][a-z0-9_-]*/[^/\s]+", source) for source in excluded):
        raise ValueError("FRESHNESS_COST_BQ_EXCLUDED_SOURCES must contain vendor/account keys")
    return CostFreshnessSettings(
        enabled=enabled,
        project=project,
        location=location,
        lookback_days=lookback_days,
        maximum_bytes_billed=_read_int(env, "FRESHNESS_COST_BQ_MAXIMUM_BYTES_BILLED", 2147483648),
        timeout_seconds=_read_int(env, "FRESHNESS_COST_BQ_TIMEOUT_SECONDS", 30),
        excluded_sources=excluded,
    )


@dataclass(frozen=True)
class Settings:
    database: DatabaseSettings
    jobs: JobSettings
    kafka: KafkaSettings = KafkaSettings()
    jenkins: JenkinsSettings = JenkinsSettings()
    jenkins_ingest: JenkinsIngestSettings = JenkinsIngestSettings()
    archive: ArchiveSettings = ArchiveSettings()
    llm: LLMSettings = LLMSettings()
    aws_ebs: AwsEbsSettings = AwsEbsSettings()
    gcp_block_volumes: GcpBlockVolumeSettings = GcpBlockVolumeSettings()
    cost_freshness: CostFreshnessSettings = CostFreshnessSettings()
    cost_maintenance: bool = False
    log_level: str = "INFO"


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    database_url = env.get("CI_DASHBOARD_DB_URL") or None
    database_limits = {
        "pool_size": _read_int(env, "CI_DASHBOARD_DB_POOL_SIZE", 10),
        "max_overflow": _read_int(env, "CI_DASHBOARD_DB_MAX_OVERFLOW", 10),
        "pool_timeout_seconds": _read_int(
            env,
            "CI_DASHBOARD_DB_POOL_TIMEOUT_SECONDS",
            5,
        ),
        "connect_timeout_seconds": _read_int(
            env,
            "CI_DASHBOARD_DB_CONNECT_TIMEOUT_SECONDS",
            5,
        ),
        "read_timeout_seconds": _read_int(
            env,
            "CI_DASHBOARD_DB_READ_TIMEOUT_SECONDS",
            35,
        ),
        "write_timeout_seconds": _read_int(
            env,
            "CI_DASHBOARD_DB_WRITE_TIMEOUT_SECONDS",
            30,
        ),
        "query_timeout_seconds": _read_int(
            env,
            "CI_DASHBOARD_DB_QUERY_TIMEOUT_SECONDS",
            30,
        ),
    }
    is_sqlite = bool(database_url and database_url.lower().startswith("sqlite"))
    if (
        not is_sqlite
        and database_limits["query_timeout_seconds"]
        > database_limits["read_timeout_seconds"]
    ):
        raise ValueError(
            "CI_DASHBOARD_DB_QUERY_TIMEOUT_SECONDS must be less than or equal to "
            "CI_DASHBOARD_DB_READ_TIMEOUT_SECONDS"
        )
    if database_url:
        database = DatabaseSettings(
            url=database_url,
            host=None,
            port=None,
            user=None,
            password=None,
            database=None,
            ssl_ca=env.get("TIDB_SSL_CA") or None,
            **database_limits,
        )
    else:
        database = DatabaseSettings(
            url=None,
            host=_read_required(env, "TIDB_HOST"),
            port=_read_int(env, "TIDB_PORT", 4000),
            user=_read_required(env, "TIDB_USER"),
            password=_read_required(env, "TIDB_PASSWORD"),
            database=_read_required(env, "TIDB_DB"),
            ssl_ca=env.get("TIDB_SSL_CA") or None,
            **database_limits,
        )
    return Settings(
        database=database,
        cost_freshness=_cost_freshness_settings(env),
        jobs=JobSettings(
            batch_size=_read_int(env, "CI_DASHBOARD_BATCH_SIZE", 1000),
            refresh_group_batch_size=_read_int(
                env,
                "CI_DASHBOARD_REFRESH_GROUP_BATCH_SIZE",
                25,
            ),
            refresh_build_limit=_read_int(
                env,
                "CI_DASHBOARD_REFRESH_BUILD_LIMIT",
                5000,
            ),
            force_flaky_stale_cleanup=_read_bool(
                env,
                "CI_DASHBOARD_FORCE_FLAKY_STALE_CLEANUP",
                False,
            ),
        ),
        kafka=KafkaSettings(
            bootstrap_servers=_read_csv(env, "CI_DASHBOARD_KAFKA_BOOTSTRAP_SERVERS", ()),
            jenkins_events_topic=(
                env.get("CI_DASHBOARD_KAFKA_JENKINS_EVENTS_TOPIC") or "jenkins-event"
            ),
            jenkins_consumer_group=(
                env.get("CI_DASHBOARD_KAFKA_JENKINS_GROUP_ID") or "ci-dashboard-v3-jenkins-worker"
            ),
            poll_timeout_ms=_read_int(env, "CI_DASHBOARD_KAFKA_POLL_TIMEOUT_MS", 1000),
            sasl_username=env.get("CI_DASHBOARD_KAFKA_SASL_USERNAME") or None,
            sasl_password=env.get("CI_DASHBOARD_KAFKA_SASL_PASSWORD") or None,
            ssl_cafile=env.get("CI_DASHBOARD_KAFKA_SSL_CAFILE") or None,
        ),
        jenkins=JenkinsSettings(
            internal_base_url=env.get("CI_DASHBOARD_JENKINS_INTERNAL_BASE_URL") or None,
            username=env.get("CI_DASHBOARD_JENKINS_USERNAME") or None,
            api_token=env.get("CI_DASHBOARD_JENKINS_API_TOKEN") or None,
            http_timeout_seconds=_read_int(env, "CI_DASHBOARD_JENKINS_HTTP_TIMEOUT_SECONDS", 30),
            progressive_probe_start=_read_int(
                env,
                "CI_DASHBOARD_JENKINS_PROGRESSIVE_PROBE_START",
                2147483647,
            ),
        ),
        jenkins_ingest=JenkinsIngestSettings(
            finished_event_type=(
                env.get("CI_DASHBOARD_JENKINS_FINISHED_EVENT_TYPE")
                or "dev.cdevents.pipelinerun.finished.0.1.0"
            ),
        ),
        archive=ArchiveSettings(
            build_limit=_read_int(env, "CI_DASHBOARD_ARCHIVE_BUILD_LIMIT", 100),
            scan_orgs=_read_csv(env, "CI_DASHBOARD_ARCHIVE_SCAN_ORGS", ()),
            scan_lookback_days=(
                _read_int(env, "CI_DASHBOARD_ARCHIVE_SCAN_LOOKBACK_DAYS", 30)
                if "CI_DASHBOARD_ARCHIVE_SCAN_LOOKBACK_DAYS" in env else None
            ),
            log_tail_bytes=_read_int(env, "CI_DASHBOARD_ARCHIVE_LOG_TAIL_BYTES", 524288),
            gcs_bucket=env.get("CI_DASHBOARD_GCS_BUCKET") or None,
            gcs_prefix=(env.get("CI_DASHBOARD_GCS_PREFIX") or "").strip("/"),
        ),
        llm=LLMSettings(
            provider=(env.get("CI_DASHBOARD_LLM_PROVIDER") or "noop").strip() or "noop",
            model=env.get("CI_DASHBOARD_LLM_MODEL") or None,
            api_key=env.get("CI_DASHBOARD_LLM_API_KEY") or None,
            base_url=env.get("CI_DASHBOARD_LLM_BASE_URL") or None,
            reasoning_effort=env.get("CI_DASHBOARD_LLM_REASONING_EFFORT") or None,
        ),
        aws_ebs=AwsEbsSettings(
            regions=_read_csv(env, "CI_DASHBOARD_AWS_EBS_REGIONS", ()),
            account_id=(env.get("CI_DASHBOARD_AWS_EBS_ACCOUNT_ID") or "").strip() or None,
            owner_tag_keys=_read_csv(
                env,
                "CI_DASHBOARD_AWS_EBS_OWNER_TAG_KEYS",
                AwsEbsSettings.owner_tag_keys,
            ),
        ),
        gcp_block_volumes=GcpBlockVolumeSettings(
            projects=_read_csv(
                env,
                "CI_DASHBOARD_GCP_BLOCK_VOLUME_PROJECTS",
                _read_csv(env, "CI_DASHBOARD_GCP_PROJECT", ()),
            ),
            owner_label_keys=_read_csv(
                env,
                "CI_DASHBOARD_GCP_BLOCK_VOLUME_OWNER_LABEL_KEYS",
                GcpBlockVolumeSettings.owner_label_keys,
            ),
        ),
        cost_maintenance=_read_bool(env, "CI_DASHBOARD_COST_MAINTENANCE", False),
        log_level=(env.get("CI_DASHBOARD_LOG_LEVEL") or "INFO").upper(),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
