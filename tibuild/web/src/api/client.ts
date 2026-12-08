import createClient from "openapi-fetch";
import { mountPath } from "../base";
import type { paths } from "./schema";

export const api = createClient<paths>({ baseUrl: mountPath, cache: "no-store" });

export class APIError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

export function read<T>({ data, error, response }: { data?: T; error?: unknown; response: Response }) {
  if (!response.ok) {
    const message = error && typeof error === "object" && "message" in error && typeof error.message === "string"
      ? error.message
      : `Request failed (HTTP ${response.status}).`;
    throw new APIError(response.status, message);
  }
  return data;
}
