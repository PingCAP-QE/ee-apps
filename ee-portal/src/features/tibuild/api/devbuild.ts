import { expireSession, isSessionExpired } from "../../../shared/api/session";
import { APIError, api, read } from "./client";
import type { components, operations } from "./schema";

export type DevBuild = components["schemas"]["DevBuild"];
export type BuildStatus = DevBuild["status"]["status"];
export type PipelineStatus = components["schemas"]["TektonPipeline"]["status"];
export type BuildCapability = components["schemas"]["DevBuildProductCapability"];
export type CreateBuildRequest = NonNullable<operations["devbuild/create"]["requestBody"]>["content"]["application/json"]["request"];
export type BuildQuery = NonNullable<operations["devbuild/list"]["parameters"]["query"]>;

export async function listBuilds(query: BuildQuery, signal: AbortSignal): Promise<DevBuild[]> {
  return read(await api.GET("/api/v2/devbuilds", { params: { query }, signal })) ?? [];
}

export async function getBuild(id: number, signal: AbortSignal): Promise<DevBuild> {
  const build = read(await api.GET("/api/v2/devbuilds/{id}", { params: { path: { id } }, signal }));
  if (!build) throw new Error("The server returned no build data.");
  return build;
}

export async function getBuildCapabilities(signal: AbortSignal) {
  return read(await api.GET("/api/v2/devbuilds/capabilities", { signal }));
}

// A different tab can change the active account without a visibility event.
// Never replay a write after login or treat a failed preflight as a lost POST.
async function verifyAccount(expected: string | undefined) {
  const signal = AbortSignal.timeout(10_000);
  const unavailable = new APIError(0, "Cannot verify your account. No build request was sent.");
  if (!expected) throw unavailable;
  try {
    const portal = await fetch("/web", { method: "HEAD", redirect: "manual", cache: "no-store", signal });
    if (portal.status >= 500) throw unavailable;
    if (portal.ok) {
      const current = read(await api.GET("/api/v2/me", { signal }));
      if (!current?.email) throw unavailable;
      if (current.email === expected) return;
    }
    expireSession();
  } catch {
    if (!isSessionExpired()) throw unavailable;
  }
}

export async function createBuild(request: CreateBuildRequest, expectedEmail: string | undefined): Promise<DevBuild> {
  if (!navigator.onLine) throw new APIError(0, "You are offline. No build request was sent.");
  await verifyAccount(expectedEmail);
  if (isSessionExpired()) throw new APIError(401, "Session expired.");
  const result = await api.POST("/api/v2/devbuilds", {
    // With no-referrer and same-origin mode, WebKit sends Origin: null.
    // Send only the origin on this write, never the page path or query.
    referrerPolicy: "strict-origin",
    body: { request },
  });
  const build = read(result, result.response.status === 403
    ? "You do not have permission to create a development build."
    : undefined);
  if (!build || !Number.isSafeInteger(build.id) || build.id <= 0) {
    throw new Error("The server did not return a build ID.");
  }
  return build;
}
