import { useQuery } from "@tanstack/react-query";
import { NavLink } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { expireSession } from "../../shared/api/session";
import type { components } from "./schema";

export const githubEnabled = import.meta.env.VITE_GITHUB_POLICY === "true";
export type Schema = components["schemas"];
type Responses = { me: Schema["Identity"]; policies: Schema["Policies"]; status: Schema["Status"]; simulations: Schema["Decision"] };

export async function request<K extends keyof Responses>(
  path: K, signal: AbortSignal, input?: Schema["Simulation"] | number,
): Promise<Responses[K]> {
  const query = typeof input === "number" ? "?limit=100&page=" + input : "";
  const response = await fetch("/github-broker/api/v1/" + path + query, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
    redirect: "manual", mode: "same-origin", credentials: "same-origin", cache: "no-store",
    ...(path === "simulations" && {
      method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(input),
      referrerPolicy: "strict-origin-when-cross-origin" as const,
    }),
  });
  if (response.type === "opaqueredirect" || response.status === 401 || (response.status >= 300 && response.status < 400)) {
    if (/^\/web\/github(?:\/|$)/.test(location.pathname) && !signal.aborted) expireSession();
    throw new APIError(401, "Sign in again");
  }
  if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) {
    throw new APIError(response.status, "Request failed");
  }
  return response.json();
}

export const githubReader = {
  queryKey: ["github", "reader"],
  queryFn: async ({ signal }: {signal: AbortSignal}): Promise<{email:string; name?: string}> => {
    const reader = await request("me", signal);
    if (!reader?.email) throw new Error("Missing account");
    return reader;
  },
  retry: false, gcTime: 0, staleTime: 0,
};
export function GitHubLink() {
  const reader = useQuery(githubReader);
  return reader.isSuccess ? <NavLink className="app-nav-link github-link" to="/github/policies">GitHub</NavLink> : null;
}
