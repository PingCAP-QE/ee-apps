import { expireSession } from "../../../shared/api/session";
import { APIError } from "./client";

export type GSABuildSource = {
  repository: string;
  upstream: string;
  pullNumbers: number[];
};

export async function getGSABuildSources(signal: AbortSignal): Promise<GSABuildSource[]> {
  const response = await fetch("/web/api/gsa/build-sources", {
    signal, cache: "no-store", credentials: "same-origin", redirect: "manual",
  });
  if (response.status === 401 || response.type === "opaqueredirect" ||
    (response.status >= 300 && response.status < 400)) {
    expireSession();
    throw new APIError(401, "Session expired.");
  }
  if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) {
    throw new APIError(response.ok ? 502 : response.status, "Could not load GSA repositories.");
  }
  const data: { repositories: GSABuildSource[] } = await response.json();
  return data.repositories;
}
