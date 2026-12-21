import createClient from "openapi-fetch";
import { expireSession } from "./session";

export class APIError extends Error {
  constructor(readonly status: number, message: string, readonly field?: string) {
    super(message);
  }
}

export function createAPI<Paths extends object>(prefix: "/tibuild") {
  return createClient<Paths>({
    baseUrl: prefix,
    cache: "no-store",
    credentials: "same-origin",
    mode: "same-origin",
    redirect: "manual",
    async fetch(request) {
      const response = await fetch(request);
      if (response.status === 401 || response.type === "opaqueredirect" ||
        (response.status >= 300 && response.status < 400)) {
        expireSession();
        throw new APIError(401, "Session expired.");
      }
      if (response.status === 403 && request.method === "POST" &&
          response.headers.get("content-type")?.startsWith("text/plain") &&
          (await response.clone().text()).trim() === "Invalid origin") {
        throw new APIError(403, "The gateway rejected the request origin. Reload EE Portal before trying again.");
      }
      if (response.ok && response.status !== 204 && !response.headers.get("content-type")?.includes("json")) {
        const id = response.headers.get("x-request-id");
        const reason = "Unexpected API response.";
        throw new APIError(502, id ? `${reason} Request ID ${id}` : reason);
      }
      return response;
    },
  });
}
