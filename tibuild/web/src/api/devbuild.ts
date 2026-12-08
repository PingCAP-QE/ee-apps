import { api, read } from "./client";
import type { components, operations } from "./schema";

export type DevBuild = components["schemas"]["DevBuild"];
export type BuildStatus = DevBuild["status"]["status"];
export type PipelineStatus = components["schemas"]["TektonPipeline"]["status"];
export type BuildQuery = NonNullable<operations["devbuild/list"]["parameters"]["query"]>;

export async function listBuilds(query: BuildQuery, signal: AbortSignal): Promise<DevBuild[]> {
  return read(await api.GET("/api/v2/devbuilds", { params: { query }, signal })) ?? [];
}

export async function getBuild(id: number, signal: AbortSignal): Promise<DevBuild> {
  const build = read(await api.GET("/api/v2/devbuilds/{id}", { params: { path: { id } }, signal }));
  if (!build) throw new Error("The server returned no build data.");
  return build;
}

export async function listProducts(signal: AbortSignal) {
  return read(await api.GET("/api/v2/devbuilds/capabilities", { signal }))?.products ?? [];
}
