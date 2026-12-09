import { api, APIError, read } from "./client";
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

export async function createBuild(request: CreateBuildRequest): Promise<DevBuild> {
  const result = await api.POST("/api/v2/devbuilds", {
    headers: { "X-Tibuild-Client": "web" },
    body: { request },
    redirect: "manual",
  });
  if (result.response.type === "opaqueredirect" || result.response.status >= 300 && result.response.status < 400) {
    throw new APIError(401, "Your session expired. Sign in again before submitting.");
  }
  const build = read(result, result.response.status === 403
    ? "You do not have permission to create a development build."
    : undefined);
  if (!build || !Number.isSafeInteger(build.id) || build.id <= 0) {
    throw new Error("The server did not return a build ID.");
  }
  return build;
}
