import { APIError, createAPI } from "../../../shared/api/createClient";
import type { paths } from "./schema";

export { APIError };
export const api = createAPI<paths>("/tibuild");

export function read<T>({ data, error, response }: { data?: T; error?: unknown; response: Response }, fallbackMessage = `Request failed (HTTP ${response.status}).`) {
  if (!response.ok) {
    const message = error && typeof error === "object" && "message" in error && typeof error.message === "string"
      ? error.message
      : fallbackMessage;
    const field = error && typeof error === "object" && "field" in error && typeof error.field === "string"
      ? error.field : undefined;
    throw new APIError(response.status, message, field);
  }
  return data;
}
