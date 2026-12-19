from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Mapping

import httpx
from sqlalchemy import bindparam, column, or_, select, table, text
from sqlalchemy.engine import Connection, Engine

from ci_dashboard.common.config import Settings
from ci_dashboard.common.models import ArchiveErrorLogsSummary
from ci_dashboard.jobs.build_url_matcher import (
    CANONICAL_JENKINS_PATH_PREFIXES,
    GCP_HOST,
    TENCENT_HOST,
)
from ci_dashboard.jobs.error_candidates import read_error_candidates
from ci_dashboard.jobs.gcs_client import GCSUploader, parse_gcs_uri
from ci_dashboard.jobs.jenkins_client import JenkinsClient, extract_console_signal_excerpts

LOG = logging.getLogger(__name__)

FAILURE_LIKE_STATES = ("failure", "error", "timeout", "timed_out", "aborted")

FETCH_CANDIDATE_BUILD_BY_ID = text(
    """
    SELECT id, normalized_build_url, log_gcs_uri, state, build_system,
           start_time, completion_time
    FROM ci_l1_builds
    WHERE id = :build_id
      AND build_system = 'JENKINS'
      AND state IN :failure_states
      AND log_gcs_uri IS NULL
    """
).bindparams(bindparam("failure_states", expanding=True))

FETCH_CANDIDATE_BUILD_BY_ID_FORCE = text(
    """
    SELECT id, normalized_build_url, log_gcs_uri, state, build_system,
           start_time, completion_time
    FROM ci_l1_builds
    WHERE id = :build_id
      AND build_system = 'JENKINS'
      AND state IN :failure_states
    """
).bindparams(bindparam("failure_states", expanding=True))

_BUILDS = table(
    "ci_l1_builds",
    column("id"), column("normalized_build_url"), column("log_gcs_uri"), column("state"),
    column("build_system"), column("start_time"), column("completion_time"), column("org"),
)

UPDATE_ARCHIVE_FIELDS = text(
    """
    UPDATE ci_l1_builds
    SET log_gcs_uri = :log_gcs_uri,
        updated_at = CURRENT_TIMESTAMP
    WHERE id = :id
    """
)

SECRET_NAME_PATTERN = r"(?:token|password|passwd|pwd|secret|api[_-]?key|access[_-]?key)"
# Mask through end of line: quotes may be truncated or stripped by older redaction.
SECRET_VALUE_PATTERN = r"[^\r\n]+"
# Only cross a newline for a quoted value, not an unrelated diagnostic.
TOKEN_VALUE_RE = re.compile(
    rf"({SECRET_NAME_PATTERN}[\"']?(?:[ \t]*[=:][ \t]*(?:(?:\r?\n[ \t]*)+(?=[\"']))?|[ \t]+))"
    rf"{SECRET_VALUE_PATTERN}",
    flags=re.IGNORECASE | re.MULTILINE,
)
TOKEN_FLAG_RE = re.compile(
    rf"(--(?:[a-z0-9]+[-_])*{SECRET_NAME_PATTERN}[ \t]+){SECRET_VALUE_PATTERN}",
    flags=re.IGNORECASE | re.MULTILINE,
)
CREDENTIAL_FLAG_RE = re.compile(
    rf"((?<!\S)(?:-[up][ \t]*|--user(?:=|[ \t]+))){SECRET_VALUE_PATTERN}",
    flags=re.IGNORECASE | re.MULTILINE,
)
BEARER_RE = re.compile(r"(?i)((?:Bearer|Basic)[ \t]+)(\S+)")
URL_USERINFO_RE = re.compile(r'''(://)[^/\s?#"']+@''')
BARE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
    r"(?![A-Za-z0-9_-])"
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)",
    flags=re.IGNORECASE | re.DOTALL,
)
PRIVATE_KEY_TAIL_RE = re.compile(
    r"\A.*-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----", flags=re.IGNORECASE | re.DOTALL,
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
HOME_USER_RE = re.compile(r"(?i)/home/[^/\s]+/")
VAR_LIB_JENKINS_USER_RE = re.compile(r"(?i)/var/lib/jenkins/workspace/[^/\s]+")
TOKEN_QUERY_RE = re.compile(r"(?i)([?&](?:token|access_token|api_key|apikey)=)([^&\s]+)")
INTERNAL_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"
)
REMOTING_SYMPTOM_RE = re.compile(
    r"hudson\.remoting|channel is already closed|agent .* went offline|Timeout waiting for agent to come back|"
    r"AgentOfflineException: Unable to create live FilePath|was marked offline: Connection was broken|"
    r"cannot contact .*: java\.io\.IOException|closedchannelexception",
    flags=re.IGNORECASE,
)


def _archive_scan(
    *, orgs: tuple[str, ...], force: bool, limit: int, lookback_days: int | None = None,
):
    builds = _BUILDS.c
    url = builds.normalized_build_url
    # Prow can record zero before Jenkins has assigned a real build number.
    # No console exists for such a placeholder.
    query = select(_BUILDS).where(
        builds.build_system == "JENKINS",
        builds.state.in_(FAILURE_LIKE_STATES),
        url.not_like("%/0/"),
        url.not_like("%/0"),
    )
    if lookback_days is not None:
        # Jenkins rotates logs by build age. Keep the indexed UTC column
        # unmodified so TiDB can limit the range before checking URLs.
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=lookback_days)
        query = query.where(builds.start_time >= cutoff)
    if not force:
        query = query.where(builds.log_gcs_uri.is_(None))
    if orgs:
        # A public repo can trigger a job in another controller folder. Match
        # the top-level folder of the canonical URL before applying LIMIT.
        prefixes = (
            f"{host}{path}{org}/"
            for host in (GCP_HOST, TENCENT_HOST)
            for path in CANONICAL_JENKINS_PATH_PREFIXES
            for org in orgs
        )
        query = query.where(
            builds.org.in_(orgs),
            or_(*(url.startswith(prefix, autoescape=True) for prefix in prefixes)),
        )
    return query.order_by(builds.start_time.desc(), builds.id.desc()).limit(limit)


def run_archive_error_logs(
    engine: Engine,
    settings: Settings,
    *,
    limit: int | None = None,
    build_id: int | None = None,
    force: bool = False,
    fetcher: JenkinsClient | Any | None = None,
    uploader: GCSUploader | Any | None = None,
) -> ArchiveErrorLogsSummary:
    summary = ArchiveErrorLogsSummary()
    resolved_limit = limit or settings.archive.build_limit

    def load_candidates(connection: Connection):
        if build_id is not None:
            return list(
                connection.execute(
                    FETCH_CANDIDATE_BUILD_BY_ID_FORCE if force else FETCH_CANDIDATE_BUILD_BY_ID,
                    {
                        "build_id": build_id,
                        "failure_states": FAILURE_LIKE_STATES,
                    },
                ).mappings()
            )
        query = _archive_scan(
            orgs=settings.archive.scan_orgs, force=force, limit=resolved_limit,
            lookback_days=settings.archive.scan_lookback_days,
        )
        return list(connection.execute(query).mappings())

    candidates = read_error_candidates(engine, load_candidates)

    if not candidates:
        return summary

    if settings.archive.gcs_bucket is None:
        raise ValueError("CI_DASHBOARD_GCS_BUCKET is required for archive-error-logs")

    resolved_fetcher = fetcher or JenkinsClient(settings.jenkins)
    resolved_uploader = uploader or GCSUploader()
    owns_fetcher = fetcher is None and hasattr(resolved_fetcher, "close")

    try:
        for build in candidates:
            summary.builds_scanned += 1
            try:
                archived = _archive_single_build(
                    engine,
                    settings,
                    build,
                    force=force,
                    fetcher=resolved_fetcher,
                    uploader=resolved_uploader,
                )
            except Exception:
                summary.builds_failed += 1
                LOG.exception(
                    "failed to archive Jenkins console log",
                    extra={"build_id": build["id"]},
                )
                continue

            if archived:
                summary.builds_archived += 1
            else:
                summary.builds_skipped += 1
    finally:
        if owns_fetcher:
            resolved_fetcher.close()

    return summary


def redact_console_log(text: str) -> str:
    redacted = PRIVATE_KEY_RE.sub("[REDACTED]", text)
    # A bounded Jenkins tail can start inside a private-key block.
    redacted = PRIVATE_KEY_TAIL_RE.sub("[REDACTED]", redacted)
    redacted = URL_USERINFO_RE.sub(r"\1[REDACTED]@", redacted)
    redacted = TOKEN_VALUE_RE.sub(r"\1[REDACTED]", redacted)
    redacted = TOKEN_FLAG_RE.sub(r"\1[REDACTED]", redacted)
    redacted = CREDENTIAL_FLAG_RE.sub(r"\1[REDACTED]", redacted)
    redacted = BEARER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = BARE_TOKEN_RE.sub("[REDACTED]", redacted)
    redacted = TOKEN_QUERY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = INTERNAL_IP_RE.sub("[INTERNAL_IP]", redacted)
    redacted = EMAIL_RE.sub("[EMAIL]", redacted)
    redacted = HOME_USER_RE.sub("/home/[USER]/", redacted)
    redacted = VAR_LIB_JENKINS_USER_RE.sub("/var/lib/jenkins/workspace/[JOB]", redacted)
    return redacted


def build_archive_object_ref(
    build: Mapping[str, Any],
    settings: Settings,
    *,
    force: bool,
) -> tuple[str, str]:
    existing = parse_gcs_uri(build.get("log_gcs_uri"))
    if force and existing is not None:
        return existing.bucket, existing.object_name
    archive_folder = resolve_archive_month_folder(build)
    archive_file_name = f"{int(build['id'])}.log"
    object_name = "/".join(
        part
        for part in (settings.archive.gcs_prefix, archive_folder, archive_file_name)
        if part
    )
    return (
        settings.archive.gcs_bucket or "",
        object_name,
    )


def resolve_archive_month_folder(build: Mapping[str, Any]) -> str:
    timestamp = parse_archive_timestamp(build.get("start_time")) or parse_archive_timestamp(
        build.get("completion_time")
    )
    if timestamp is None:
        raise ValueError(f"build {build['id']} is missing both start_time and completion_time")
    return timestamp.strftime("%y%m")


def parse_archive_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    normalized = raw.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"unsupported archive timestamp value: {value!r}") from exc


def _archive_single_build(
    engine: Engine,
    settings: Settings,
    build: Mapping[str, Any],
    *,
    force: bool,
    fetcher: Any,
    uploader: Any,
) -> bool:
    if not force and build.get("log_gcs_uri"):
        return False

    build_url = str(build.get("normalized_build_url") or "").strip()
    if not build_url:
        raise ValueError(f"build {build['id']} is missing Jenkins build URL")

    raw_tail = fetcher.fetch_console_tail(
        build_url,
        max_bytes=settings.archive.log_tail_bytes,
    )
    try:
        raw_log = _append_failed_node_logs(raw_tail, build_url=build_url, fetcher=fetcher)
    except httpx.HTTPStatusError as exc:
        # Some Jenkins builds serve the console but not the optional workflow API.
        # Never turn an empty tail or an authorization failure into an archive.
        if exc.response.status_code not in (404, 500) or not raw_tail.strip():
            raise
        LOG.warning(
            "Jenkins workflow logs unavailable for build %s (HTTP %s), using console tail",
            build["id"], exc.response.status_code,
        )
        raw_log = raw_tail
    raw_log = _append_console_signal_excerpts(
        raw_log,
        build_url=build_url,
        fetcher=fetcher,
    )
    redacted_tail = redact_console_log(raw_log)
    bucket, object_name = build_archive_object_ref(build, settings, force=force)
    log_gcs_uri = uploader.upload_text(
        bucket=bucket,
        object_name=object_name,
        text=redacted_tail,
    )

    with engine.begin() as connection:
        connection.execute(
            UPDATE_ARCHIVE_FIELDS,
            {
                "id": int(build["id"]),
                "log_gcs_uri": log_gcs_uri,
            },
        )
    return True


def _append_failed_node_logs(raw_tail: str, *, build_url: str, fetcher: Any) -> str:
    fetch_failed_node_logs = getattr(fetcher, "fetch_failed_node_logs", None)
    if not callable(fetch_failed_node_logs):
        return raw_tail
    failed_node_logs = fetch_failed_node_logs(build_url)
    if not str(failed_node_logs or "").strip():
        return raw_tail
    return f"{raw_tail.rstrip()}\n{failed_node_logs}"


def _append_console_signal_excerpts(raw_log: str, *, build_url: str, fetcher: Any) -> str:
    if not REMOTING_SYMPTOM_RE.search(raw_log):
        return raw_log
    if extract_console_signal_excerpts(raw_log).strip():
        return raw_log

    fetch_console_signal_excerpts = getattr(fetcher, "fetch_console_signal_excerpts", None)
    if not callable(fetch_console_signal_excerpts):
        return raw_log

    signal_excerpts = fetch_console_signal_excerpts(build_url)
    if not str(signal_excerpts or "").strip():
        return raw_log
    return f"{raw_log.rstrip()}\n{signal_excerpts}"
