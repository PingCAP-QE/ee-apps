import type { BuildStatus, PipelineStatus } from "../api/devbuild";

export const buildStatuses = {
  PENDING: { label: "Queued", tone: "warning" },
  PROCESSING: { label: "Running", tone: "info" },
  SUCCESS: { label: "Succeeded", tone: "success" },
  FAILURE: { label: "Failed", tone: "error" },
  ERROR: { label: "Error", tone: "error" },
  ABORTED: { label: "Aborted", tone: "default" },
} as const satisfies Record<BuildStatus, { label: string; tone: string }>;

export const pipelineStatuses = {
  Started: { label: "Started", tone: "info" },
  Running: { label: "Running", tone: "info" },
  Succeeded: { label: "Succeeded", tone: "success" },
  Failed: { label: "Failed", tone: "error" },
  Cancelled: { label: "Cancelled", tone: "default" },
  Skipped: { label: "Skipped", tone: "default" },
  TimedOut: { label: "Timed out", tone: "error" },
  ExceededNodeResources: { label: "Resource limit exceeded", tone: "error" },
} as const satisfies Record<PipelineStatus, { label: string; tone: string }>;

export function parseBuildStatus(value: string | null): BuildStatus | undefined {
  if (value && Object.hasOwn(buildStatuses, value)) return value as BuildStatus;
}

export function isActiveBuild(status?: BuildStatus) {
  return status === "PENDING" || status === "PROCESSING";
}

export function countBuildOutcomes(rows: readonly { status: { status: BuildStatus } }[]) {
  let succeeded = 0;
  let completed = 0;
  for (const { status: { status } } of rows) {
    switch (status) {
      case "SUCCESS":
        succeeded++;
        completed++;
        break;
      case "FAILURE":
      case "ERROR":
        completed++;
        break;
    }
  }
  return { succeeded, completed };
}

export function formatTimestamp(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(date);
}

export function externalURL(value?: string) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    if (url.protocol === "https:" || url.protocol === "http:") return url.href;
  } catch {
    return undefined;
  }
}
