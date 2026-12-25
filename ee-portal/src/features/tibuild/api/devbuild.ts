import { expireSession, isSessionExpired } from "../../../shared/api/session";
import { APIError, api, read } from "./client";
import type { components, operations } from "./schema";
import { buildScenarios, gsaBuildsEnabled, type BuildScenario } from "../devbuild/buildScenarios";

export type DevBuild = components["schemas"]["DevBuild"];
export type BuildStatus = DevBuild["status"]["status"];
export type PipelineStatus = components["schemas"]["TektonPipeline"]["status"];
export type BuildCapability = components["schemas"]["DevBuildProductCapability"];
export type CreateBuildRequest = NonNullable<operations["devbuild/createByScenario"]["requestBody"]>["content"]["application/json"]["request"];
export type BuildQuery = NonNullable<operations["devbuild/listByScenario"]["parameters"]["query"]>;

export async function listBuilds(scenario: BuildScenario, query: BuildQuery, signal: AbortSignal): Promise<DevBuild[]> {
  return read(await api.GET("/api/v2/builds/{scenario}", { params: { path: { scenario }, query }, signal })) ?? [];
}

async function getScenarioBuild(scenario: BuildScenario, id: number, signal: AbortSignal): Promise<DevBuild> {
  const build = read(await api.GET("/api/v2/builds/{scenario}/{id}", { params: { path: { scenario, id } }, signal }));
  if (!build) throw new Error("The server returned no build data.");
  return build;
}

export async function getBuild(id: number, signal: AbortSignal, scenario?: BuildScenario): Promise<DevBuild> {
  if (scenario) return getScenarioBuild(scenario, id, signal);
  // Older links carry only the shared build ID. Resolve them through the typed
  // endpoints without treating a network failure as a missing build.
  const scenarios: BuildScenario[] = gsaBuildsEnabled ? ["dev", "hotfix", "gsa", "refresh"] : ["dev", "hotfix", "refresh"];
  for (const candidate of scenarios) {
    try {
      return await getScenarioBuild(candidate, id, signal);
    } catch (error) {
      if (!(error instanceof APIError) ||
          (error.status !== 404 && !((candidate === "gsa" || candidate === "refresh") && error.status === 403))) throw error;
    }
  }
  throw new APIError(404, "The requested build could not be found.");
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

async function prepareBuildWrite(expectedEmail: string | undefined) {
  if (!navigator.onLine) throw new APIError(0, "You are offline. No build request was sent.");
  await verifyAccount(expectedEmail);
  if (isSessionExpired()) throw new APIError(401, "Session expired.");
}

export async function createBuild(scenario: BuildScenario, request: CreateBuildRequest, expectedEmail: string | undefined): Promise<DevBuild> {
  await prepareBuildWrite(expectedEmail);
  const result = await api.POST("/api/v2/builds/{scenario}", {
    // With no-referrer and same-origin mode, WebKit sends Origin: null.
    // Send only the origin on this write, never the page path or query.
    referrerPolicy: "strict-origin",
    params: { path: { scenario } },
    body: { request },
  });
  const denied = result.response.status === 403
    ? `You do not have permission to create a ${buildScenarios[scenario].name} build.`
    : undefined;
  if (scenario === "refresh" && denied) throw new APIError(403, denied);
  return requireBuildID(read(result, denied));
}

export async function rerunBuild(scenario: BuildScenario, id: number, expectedEmail: string | undefined): Promise<DevBuild> {
  await prepareBuildWrite(expectedEmail);
  const result = await api.POST("/api/v2/builds/{scenario}/{id}/rerun", {
    referrerPolicy: "strict-origin",
    params: { path: { scenario, id } },
  });
  if (result.response.status === 403) {
    throw new APIError(403, `You do not have permission to rerun this ${buildScenarios[scenario].name} build.`);
  }
  return requireBuildID(read(result));
}

function requireBuildID(build?: DevBuild) {
  if (!build || !Number.isSafeInteger(build.id) || build.id <= 0) {
    throw new Error("The server did not return a build ID.");
  }
  return build;
}
