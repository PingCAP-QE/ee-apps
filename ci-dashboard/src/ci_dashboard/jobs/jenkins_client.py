from __future__ import annotations

from dataclasses import dataclass
import html
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from ci_dashboard.common.config import JenkinsSettings
from ci_dashboard.jobs.build_url_matcher import GCP_HOSTS, public_build_url

DEFAULT_FAILED_NODE_LOG_LIMIT = 4
DEFAULT_FAILED_NODE_LOG_BYTES = 64 * 1024
DEFAULT_CONSOLE_SIGNAL_EXCERPT_BYTES = 16 * 1024
DEFAULT_CONSOLE_SIGNAL_SCAN_BYTES = 8 * 1024 * 1024
DEFAULT_CONSOLE_SIGNAL_CONTEXT_LINES = 4
DEFAULT_CONSOLE_SIGNAL_MATCH_LIMIT = 6
CONSOLE_OUTPUT_RE = re.compile(r'<pre class="console-output">(.*?)</pre>', flags=re.DOTALL)
CONSOLE_SIGNAL_MARKERS = (
    "reason: oomkilled",
    "pod [failed][terminationbykubelet]",
    "the node was low on resource: memory",
    "reason: evicted",
)


@dataclass(frozen=True)
class ProgressiveTextChunk:
    text: str
    next_start: int
    more_data: bool


class JenkinsClient:
    def __init__(self, settings: JenkinsSettings, client: httpx.Client | None = None) -> None:
        self._settings = settings
        auth: tuple[str, str] | None = None
        if settings.username and settings.api_token:
            auth = (settings.username, settings.api_token)
        self._client = client or httpx.Client(
            timeout=settings.http_timeout_seconds,
            follow_redirects=True,
            auth=auth,
            headers={"Accept-Encoding": "gzip"},
        )
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def fetch_console_tail(self, build_url: str, *, max_bytes: int) -> str:
        progressive_url = build_progressive_text_url(
            build_url,
            internal_base_url=self._settings.internal_base_url,
        )

        probe = self._fetch_progressive_chunk(progressive_url, self._settings.progressive_probe_start)
        desired_start = max(0, probe.next_start - max_bytes)
        chunk = self._fetch_progressive_chunk(progressive_url, desired_start)
        collected_parts = [chunk.text]
        next_start = chunk.next_start
        more_data = chunk.more_data

        while more_data:
            chunk = self._fetch_progressive_chunk(progressive_url, next_start)
            if chunk.next_start <= next_start:
                break
            collected_parts.append(chunk.text)
            next_start = chunk.next_start
            more_data = chunk.more_data

        combined = "".join(collected_parts)
        encoded = combined.encode("utf-8", errors="replace")
        if len(encoded) <= max_bytes:
            return combined
        return encoded[-max_bytes:].decode("utf-8", errors="replace")

    def fetch_failed_node_logs(
        self,
        build_url: str,
        *,
        max_nodes: int = DEFAULT_FAILED_NODE_LOG_LIMIT,
        max_bytes_per_node: int = DEFAULT_FAILED_NODE_LOG_BYTES,
    ) -> str:
        build_description = self._fetch_json(
            build_api_url(
                build_url,
                "wfapi/describe",
                internal_base_url=self._settings.internal_base_url,
            )
        )
        parts: list[str] = []
        seen_node_ids: set[str] = set()
        for stage in build_description.get("stages") or []:
            if not _is_failed_or_aborted(stage):
                continue
            stage_id = str(stage.get("id") or "").strip()
            if not stage_id:
                continue
            stage_description = self._fetch_json(
                build_api_url(
                    build_url,
                    f"execution/node/{stage_id}/wfapi/describe",
                    internal_base_url=self._settings.internal_base_url,
                )
            )
            for node in _failed_flow_nodes(stage_description):
                node_id = str(node.get("id") or "").strip()
                if not node_id or node_id in seen_node_ids:
                    continue
                seen_node_ids.add(node_id)
                node_log = self.fetch_node_log(build_url, node_id=node_id, max_bytes=max_bytes_per_node)
                if not node_log.strip():
                    continue
                parts.append(_format_failed_node_log_header(stage_description, node) + node_log)
                if len(parts) >= max_nodes:
                    return "\n".join(parts)
        return "\n".join(parts)

    def fetch_node_log(self, build_url: str, *, node_id: str, max_bytes: int) -> str:
        node_log_url = build_api_url(
            build_url,
            f"execution/node/{node_id}/wfapi/log",
            internal_base_url=self._settings.internal_base_url,
        )
        payload = self._fetch_json(node_log_url)
        text = str(payload.get("text") or "")
        if payload.get("hasMore"):
            console_text = self._fetch_node_console_text(build_url, node_id=node_id)
            if console_text.strip():
                text = console_text
        return _tail_text(text, max_bytes=max_bytes)

    def fetch_console_signal_excerpts(
        self,
        build_url: str,
        *,
        max_bytes: int = DEFAULT_CONSOLE_SIGNAL_EXCERPT_BYTES,
        max_scan_bytes: int = DEFAULT_CONSOLE_SIGNAL_SCAN_BYTES,
    ) -> str:
        if max_scan_bytes < 1:
            raise ValueError("max_scan_bytes must be positive")
        console_url = build_api_url(
            build_url,
            "consoleText",
            internal_base_url=self._settings.internal_base_url,
        )
        # Avoid implicit decompression before the byte budget can be enforced.
        with self._client.stream(
            "GET", console_url, headers={"Accept-Encoding": "identity"},
        ) as response:
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity").strip().lower() not in {
                "", "identity",
            }:
                raise httpx.DecodingError("Unexpected consoleText Content-Encoding")
            content = bytearray()
            # One lookahead byte distinguishes an exact-size body from a truncated scan.
            for chunk in response.iter_bytes(chunk_size=min(64 * 1024, max_scan_bytes + 1)):
                content.extend(chunk[:max_scan_bytes + 1 - len(content)])
                if len(content) > max_scan_bytes:
                    break
        return extract_console_signal_excerpts(
            content.decode("utf-8", errors="replace"),
            max_bytes=max_bytes,
            max_scan_bytes=max_scan_bytes,
        )

    def fetch_timings_html(self, build_url: str, *, timeout_seconds: int = 5) -> str:
        timings_url = build_api_url(
            build_url,
            "timings/",
            internal_base_url=self._settings.internal_base_url,
        )
        response = self._client.get(timings_url, timeout=timeout_seconds)
        response.raise_for_status()
        return response.text

    def _fetch_progressive_chunk(self, progressive_url: str, start: int) -> ProgressiveTextChunk:
        response = self._client.get(progressive_url, params={"start": start})
        response.raise_for_status()
        next_start = int(response.headers.get("X-Text-Size", str(start)))
        more_data = response.headers.get("X-More-Data", "").strip().lower() == "true"
        return ProgressiveTextChunk(
            text=response.text,
            next_start=next_start,
            more_data=more_data,
        )

    def _fetch_json(self, url: str) -> dict[str, Any]:
        response = self._client.get(url)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Jenkins API returned non-object JSON for {url}")
        return payload

    def _fetch_node_console_text(self, build_url: str, *, node_id: str) -> str:
        console_url = build_api_url(
            build_url,
            f"execution/node/{node_id}/log",
            internal_base_url=self._settings.internal_base_url,
        )
        response = self._client.get(console_url)
        response.raise_for_status()
        match = CONSOLE_OUTPUT_RE.search(response.text)
        raw_text = match.group(1) if match else response.text
        return html.unescape(re.sub(r"<[^>]+>", "", raw_text))


def build_progressive_text_url(build_url: str, *, internal_base_url: str | None = None) -> str:
    return build_api_url(build_url, "logText/progressiveText", internal_base_url=internal_base_url)


def build_api_url(
    build_url: str,
    suffix: str,
    *,
    internal_base_url: str | None = None,
) -> str:
    normalized_build_url = canonicalize_build_url(build_url)
    # This override belongs to the GCP controller, not Tencent or other Jenkins instances.
    source = urlsplit(normalized_build_url)
    if internal_base_url and source.scheme in {"http", "https"} and f"https://{source.netloc.lower()}" in GCP_HOSTS:
        normalized_build_url = rewrite_build_url_host(
            normalized_build_url,
            internal_base_url=internal_base_url,
        )
    else:
        normalized_build_url = public_build_url(normalized_build_url)
    return f"{normalized_build_url}{suffix.lstrip('/')}"


def canonicalize_build_url(build_url: str) -> str:
    normalized = build_url.strip()
    if normalized.endswith("/display/redirect"):
        normalized = normalized[: -len("/display/redirect")]
    if not normalized.endswith("/"):
        normalized = f"{normalized}/"
    return normalized


def rewrite_build_url_host(build_url: str, *, internal_base_url: str) -> str:
    source = urlsplit(build_url)
    target = urlsplit(internal_base_url)
    source_path = source.path or "/"
    target_path = target.path.rstrip("/")
    if target_path and not (
        source_path == target_path or source_path.startswith(f"{target_path}/")
    ):
        source_path = f"{target_path}{source_path if source_path.startswith('/') else '/' + source_path}"
    rewritten = urlunsplit(
        (
            target.scheme or source.scheme,
            target.netloc or source.netloc,
            source_path,
            source.query,
            source.fragment,
        )
    )
    if not rewritten.endswith("/"):
        rewritten = f"{rewritten}/"
    return rewritten


def _has_console_signal(line: str) -> bool:
    lowered = line.lower()
    if any(marker in lowered for marker in CONSOLE_SIGNAL_MARKERS):
        return True

    position = 0
    for fragment in ("container ", " was using ", " request is ", " larger consumption of memory"):
        position = lowered.find(fragment, position)
        if position < 0:
            break
        position += len(fragment)
    else:
        return True

    # Split once: repeated unterminated Container/Pod prefixes must not restart a regex scan.
    parts = lowered.split("]")
    for index in range(len(parts) - 1):
        part = parts[index]
        container_start = part.find("container [")
        if (
            container_start >= 0
            and container_start + len("container [") < len(part)
            and index + 2 < len(parts)
            and parts[index + 1] in {" terminated [oomkilled", " terminated [evicted"}
        ):
            return True
        if (
            index > 0
            and parts[index - 1].endswith("pod [failed")
            and part.startswith("[")
            and ("oomkilled" in part or "evicted" in part)
        ):
            return True
    return False


def extract_console_signal_excerpts(
    console_text: str,
    *,
    context_lines: int = DEFAULT_CONSOLE_SIGNAL_CONTEXT_LINES,
    max_matches: int = DEFAULT_CONSOLE_SIGNAL_MATCH_LIMIT,
    max_bytes: int = DEFAULT_CONSOLE_SIGNAL_EXCERPT_BYTES,
    max_scan_bytes: int = DEFAULT_CONSOLE_SIGNAL_SCAN_BYTES,
) -> str:
    if max_scan_bytes < 1:
        raise ValueError("max_scan_bytes must be positive")
    # Slice characters before encoding, so even direct callers only allocate bounded buffers.
    prefix = console_text[:max_scan_bytes + 1].encode("utf-8", errors="replace")
    truncated = len(prefix) > max_scan_bytes
    lines = prefix[:max_scan_bytes].decode("utf-8", errors="ignore").splitlines()
    matched_ranges: list[tuple[int, int]] = []

    for index, line in enumerate(lines):
        if not _has_console_signal(line):
            continue
        matched_ranges.append(
            (
                max(0, index - context_lines),
                min(len(lines), index + context_lines + 1),
            )
        )
        if len(matched_ranges) >= max_matches:
            break

    merged_ranges = _merge_line_ranges(matched_ranges)
    if not merged_ranges and not truncated:
        return ""

    parts = ["===== Jenkins console signal excerpts ====="]
    if truncated:
        parts.append("[console scan truncated; later signals may be missing]")
    for block_index, (start, end) in enumerate(merged_ranges):
        block = [f"----- lines {start + 1}-{end} -----", *lines[start:end]]
        candidate = "\n".join([*parts, *block])
        if len(candidate.encode("utf-8", errors="replace")) > max_bytes:
            if block_index == 0:
                return _head_text(candidate, max_bytes=max_bytes)
            break
        parts.extend(block)

    return _head_text("\n".join(parts), max_bytes=max_bytes)


def _failed_flow_nodes(stage_description: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = stage_description.get("stageFlowNodes")
    if isinstance(nodes, list):
        failed_nodes = [
            node
            for node in nodes
            if isinstance(node, dict) and _is_failed_or_aborted(node)
        ]
        if failed_nodes:
            return failed_nodes
    if _is_failed_or_aborted(stage_description):
        return [stage_description]
    return []


def _is_failed_or_aborted(node: dict[str, Any]) -> bool:
    return str(node.get("status") or "").upper() in {"FAILED", "ABORTED"}


def _tail_text(text: str, *, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[-max_bytes:].decode("utf-8", errors="replace")


def _head_text(text: str, *, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _merge_line_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []

    merged: list[list[int]] = []
    for start, end in ranges:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
            continue
        merged[-1][1] = max(merged[-1][1], end)

    return [(start, end) for start, end in merged]


def _format_failed_node_log_header(stage: dict[str, Any], node: dict[str, Any]) -> str:
    stage_name = str(stage.get("name") or "<unknown stage>")
    stage_id = str(stage.get("id") or "<unknown>")
    node_name = str(node.get("name") or "<unknown node>")
    node_id = str(node.get("id") or "<unknown>")
    parameter = str(node.get("parameterDescription") or "").strip()
    header = (
        "\n\n===== Jenkins failed pipeline node log =====\n"
        f"stage: {stage_name} ({stage_id})\n"
        f"node: {node_name} ({node_id})\n"
    )
    if parameter:
        header += f"parameter: {parameter}\n"
    return f"{header}----- log -----\n"
