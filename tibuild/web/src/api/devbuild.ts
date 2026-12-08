import createClient from "openapi-fetch";
import { mountPath } from "../base";
import type { components, operations, paths } from "./schema";

export type DevBuild = components["schemas"]["DevBuild"];
export type BuildStatus = DevBuild["status"]["status"];
export type PipelineStatus = components["schemas"]["TektonPipeline"]["status"];
export type BuildQuery = NonNullable<operations["devbuild/list"]["parameters"]["query"]>;

const api = createClient<paths>({ baseUrl: mountPath, cache: "no-store" });

export class APIError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

function read<T>({ data, error, response }: { data?: T; error?: unknown; response: Response }) {
  if (!response.ok) {
    const message = error && typeof error === "object" && "message" in error && typeof error.message === "string"
      ? error.message
      : `Request failed (HTTP ${response.status}).`;
    throw new APIError(response.status, message);
  }
  return data;
}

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
