import { expireSession } from "../../../shared/api/session";
import { APIError } from "./client";

export type GSABuildSource = {
  repository: string;
  upstream: string;
  pullNumbers: number[];
};

export async function getGSABuildSources(upstreams: string[], signal: AbortSignal): Promise<GSABuildSource[]> {
  const groups = await Promise.all(upstreams.map((upstream) => getUpstreamSources(upstream, signal)));
  const sources = groups.filter((group) => group !== null);
  if (!sources.length) throw new APIError(403, "You don’t have access to these GSA repositories.");
  return sources.flat();
}

async function getUpstreamSources(upstream: string, signal: AbortSignal): Promise<GSABuildSource[] | null> {
  const key = encodeURIComponent(upstream.toLowerCase().replace("/", "~"));
  const response = await fetch(`${import.meta.env.BASE_URL}api/gsa/build-sources/${key}`, {
    signal, cache: "no-store", credentials: "same-origin", redirect: "manual",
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
  const data: { repositories: GSABuildSource[] } = await response.json();
  return data.repositories.filter((source) => source.upstream.toLowerCase() === upstream.toLowerCase());
}
