from __future__ import annotations

import re
from urllib import parse as urllib_parse

# Persisted identity stays on the original controller; public links use its new domain.
GCP_HOST = "https://prow.tidb.net"
GCP_PUBLIC_HOST = "https://prow.pingcap.net"
GCP_HOSTS = (GCP_HOST, GCP_PUBLIC_HOST)
TENCENT_HOST = "https://do.pingcap.net"
PROW_NATIVE_PREFIXES = tuple(f"{host}/view/gs/" for host in GCP_HOSTS)
JENKINS_PREFIXES = (
    *(f"{host}/jenkins/" for host in GCP_HOSTS),
    f"{TENCENT_HOST}/",
)
INTERNAL_JENKINS_HOST_PREFIXES = (
    "http://jenkins.jenkins.svc.cluster.local",
    "https://jenkins.jenkins.svc.cluster.local",
)
CANONICAL_JENKINS_PATH_PREFIXES = (
    "/jenkins/job/",
    "/jenkins-staging/job/",
)
CANONICAL_PROW_PATH_PREFIX = "/view/gs/"
TRAILING_BUILD_NUMBER_RE = re.compile(r"/\d+/?$")
GITHUB_ACTIONS_RUN_PATTERN = (
    r"^https://github[.]com/"  # Exact HTTPS host; no credentials or alternate ports.
    r"[A-Za-z0-9][A-Za-z0-9-]*/"  # Organization or user.
    r"[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*/"  # At least one non-dot character: not '.' or '..'.
    r"actions/runs/[1-9][0-9]*"  # Positive workflow run ID.
    r"(/attempts/[1-9][0-9]*)?/?$"  # Optional retry attempt and trailing slash; no query or fragment.
)


def normalize_github_actions_build_url(url: str | None) -> str | None:
    """Case-report identity only: one workflow run across its retry attempts.

    This does not make GitHub Actions an ingestible Prow/Jenkins build.
    """
    if not url or not re.fullmatch(GITHUB_ACTIONS_RUN_PATTERN, url.strip()):
        return None
    run_url = re.sub(r"/attempts/[1-9][0-9]*/?$", "", url.strip())
    return run_url.rstrip("/").lower() + "/"


def normalize_build_url(url: str | None, *, default_host: str = GCP_HOST) -> str | None:
    if url is None:
        return None
    normalized = url.strip()
    if normalized == "":
        return None
    canonical_host: str | None = None
    try:
        parsed = urllib_parse.urlparse(normalized)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        if parsed.scheme not in {"http", "https"}:
            return None
        authority = parsed.netloc.lower()
        path = parsed.path or ""
        if authority in {"prow.tidb.net", "prow.pingcap.net"}:
            canonical_host = GCP_HOST
        elif authority == "do.pingcap.net":
            canonical_host = TENCENT_HOST
        elif re.fullmatch(r"jenkins[.]jenkins[.]svc[.]cluster[.]local(?::[0-9]+)?", authority):
            canonical_host = default_host
        else:
            return None
    else:
        path = normalized

    path = path.strip()
    if path == "":
        return None
    if path.endswith("/display/redirect"):
        path = path[: -len("/display/redirect")]
    if not path.startswith("/"):
        path = f"/{path.lstrip('/')}"
    if path.startswith("/job/"):
        path = f"/jenkins{path}"
    if path.startswith((*CANONICAL_JENKINS_PATH_PREFIXES, CANONICAL_PROW_PATH_PREFIX)):
        return _canonical_full_url(path, canonical_host=canonical_host or default_host)

    if any(normalized.startswith(prefix) for prefix in INTERNAL_JENKINS_HOST_PREFIXES) and path.startswith(CANONICAL_JENKINS_PATH_PREFIXES):
        return _canonical_full_url(path, canonical_host=default_host)
    return None


def normalized_job_path_from_key(normalized_build_url: str | None) -> str | None:
    normalized = normalize_build_url(normalized_build_url)
    if normalized is None:
        return None
    stripped = normalized.rstrip("/")
    if stripped == "":
        return None
    job_url = TRAILING_BUILD_NUMBER_RE.sub("", stripped).rstrip("/")
    if job_url == "":
        return None
    return f"{job_url}/"


def public_build_url(url: str | None) -> str | None:
    if url is None:
        return None
    return re.sub(r"^https?://prow[.]tidb[.]net(?=/|$)", GCP_PUBLIC_HOST, url, flags=re.IGNORECASE)


def classify_cloud_phase(url: str | None) -> str:
    if url and url.startswith(tuple(f"{host}/" for host in GCP_HOSTS)):
        return "GCP"
    return "TENCENT"


def classify_build_system(url: str | None) -> str:
    if not url:
        return "UNKNOWN"
    if url.startswith(PROW_NATIVE_PREFIXES):
        return "PROW_NATIVE"
    if any(url.startswith(prefix) for prefix in JENKINS_PREFIXES):
        return "JENKINS"
    return "UNKNOWN"


def build_job_url(normalized_job_path: str | None, cloud_phase: str | None) -> str | None:
    if normalized_job_path is None:
        return None
    path = normalized_job_path.strip()
    if path == "":
        return None
    if path.startswith(("http://", "https://")):
        return public_build_url(path if path.endswith("/") else f"{path}/")
    if not path.startswith("/"):
        path = f"/{path}"
    host = GCP_PUBLIC_HOST if str(cloud_phase or "").upper() == "GCP" else TENCENT_HOST
    return f"{host}{path}"


def canonicalize_job_name(value: str | None, *, repo_full_name: str | None = None) -> str | None:
    if value is None:
        return None

    normalized = value.strip().strip("/")
    if normalized == "":
        return None
    if "/" in normalized:
        return normalized
    if repo_full_name and " " not in normalized:
        repo_prefix = repo_full_name.strip().strip("/")
        if repo_prefix:
            return f"{repo_prefix}/{normalized}"
    return normalized


def full_job_name_to_normalized_jenkins_job_path(full_job_name: str | None) -> str | None:
    normalized = canonicalize_job_name(full_job_name)
    if normalized is None:
        return None

    segments = [segment for segment in normalized.split("/") if segment]
    if len(segments) < 3:
        return None

    org, repo, *job_segments = segments
    if not job_segments:
        return None

    path_segments = ["jenkins", "job", org, "job", repo]
    for segment in job_segments:
        path_segments.extend(("job", segment))
    return "/" + "/".join(path_segments) + "/"


def _canonical_full_url(path: str, *, canonical_host: str) -> str:
    normalized_path = path.rstrip("/")
    if normalized_path == "":
        return f"{canonical_host}/"
    return f"{canonical_host}{normalized_path}/"
