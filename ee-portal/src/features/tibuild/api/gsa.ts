import { expireSession } from "../../../shared/api/session";
import { APIError } from "./client";

export type GSABuildSource = {
  upstream: string;
  advisoryId: string;
  repository: string;
  pullNumbers: number[];
};

export type GSABuildSelection = { source: GSABuildSource; pullNumber: number };

type AdvisoryFork = {
  advisoryId: string;
  repository: string;
  openPullRequestNumbers: number[];
};

export async function getGSABuildSources(upstreams: string[], signal: AbortSignal): Promise<GSABuildSource[]> {
  const groups = await Promise.all(upstreams.map((upstream) => getUpstreamSources(upstream, signal)));
  const sources = groups.filter((group) => group !== null);
  if (!sources.length) throw new APIError(403, "You don’t have access to these GSA repositories.");
  return sources.flat();
}

async function getUpstreamSources(upstream: string, signal: AbortSignal): Promise<GSABuildSource[] | null> {
  const key = encodeURIComponent(upstream.toLowerCase().replace("/", "~"));
  const response = await fetch(`/gsa/api/v1/upstreams/${key}/advisory-forks`, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]), cache: "no-store", credentials: "same-origin", redirect: "manual",
  });
  if (response.status === 401 || response.type === "opaqueredirect" ||
    (response.status >= 300 && response.status < 400)) {
    expireSession();
    throw new APIError(401, "Session expired.");
  }
  if (response.status === 403) return null;
  if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) {
    throw new APIError(response.ok ? 502 : response.status, "Could not load GSA repositories.");
  }
  const data: { forks: AdvisoryFork[] } = await response.json();
  // TiBuild recognizes advisory forks named after the upstream and advisory.
  return data.forks
    .filter(({ repository, advisoryId, openPullRequestNumbers }) =>
      openPullRequestNumbers.length > 0 && repository.toLowerCase() === `${upstream}-${advisoryId}`.toLowerCase())
    .map(({ advisoryId, repository, openPullRequestNumbers }) => ({
      upstream, advisoryId, repository, pullNumbers: openPullRequestNumbers,
    }));
}

export async function verifyGSABuildSelection({ source, pullNumber }: GSABuildSelection) {
  let sources: GSABuildSource[];
  try {
    sources = await getGSABuildSources([source.upstream], AbortSignal.timeout(10_000));
  } catch (error) {
    if (error instanceof APIError && (error.status === 401 || error.status === 403)) throw error;
    throw new APIError(0, "Could not verify the GSA source. No build request was sent.");
  }
  const current = sources.find(({ repository, advisoryId }) =>
    repository === source.repository && advisoryId === source.advisoryId);
  if (!current?.pullNumbers.includes(pullNumber)) {
    throw new APIError(409, "This pull request is no longer available for GSA builds. Return to the advisory to select an open pull request.");
  }
}
