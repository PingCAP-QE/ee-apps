import { useQuery } from "@tanstack/react-query";
import { NavLink } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { expireSession } from "../../shared/api/session";
import { gsaBuildsEnabled } from "../tibuild/devbuild/buildScenarios";
import type { paths } from "./schema";

export const gsaEnabled = import.meta.env.VITE_GSA === "true";
export const snapshotListPath = gsaBuildsEnabled ? "/gsa/snapshots" : "/gsa";

export function isGsaSnapshotPath(path: string) {
  const route = path.replace(/\/+$/, "");
  return gsaEnabled && (route.startsWith("/gsa/") || (!gsaBuildsEnabled && route === "/gsa"));
}
type Path = keyof paths;
type Result<P extends Path> = paths[P]["get"]["responses"][200]["content"]["application/json"];

export async function get<P extends Path>(path: P, signal: AbortSignal, params?: string): Promise<Result<P>> {
  const url = path.endsWith("/{id}") ? path.replace("{id}", encodeURIComponent(params ?? "")) : path + (params ?? "");
  const response = await fetch(url, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
    redirect: "manual", mode: "same-origin", credentials: "same-origin", cache: "no-store",
  });
  if (response.type === "opaqueredirect" || response.status === 401 || (response.status >= 300 && response.status < 400)) {
    // A background capability check must never interrupt another module.
    if (/^\/web\/gsa(?:\/|$)/.test(location.pathname) && !signal.aborted) expireSession();
    throw new APIError(401, "Sign in again");
  }
  if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) {
    const id = response.headers.get("x-request-id");
    throw new APIError(response.status, id && /^[\w-]{1,64}$/.test(id) ? id : "");
  }
  return response.json();
}

export const readerOptions = {
  queryKey: ["gsa", "reader"],
  queryFn: async ({ signal }: {signal: AbortSignal}): Promise<{email:string; name?: string}> => {
    const reader = await get("/gsa-broker/api/v1/me", signal);
    if (!reader?.email) throw new Error("Missing account");
    return reader;
  },
  retry: false, gcTime: 0, staleTime: 0,
};

export function GsaLink() {
  const reader = useQuery(readerOptions);
  return reader.isSuccess ? <NavLink className="app-nav-link gsa-link" to="/gsa">GSA</NavLink> : null;
}
