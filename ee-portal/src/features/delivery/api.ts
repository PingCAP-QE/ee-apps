import { APIError } from "../../shared/api/createClient";
import { expireSession, isSessionExpired } from "../../shared/api/session";
import { getBuild, type DevBuild } from "../tibuild/api/devbuild";
import type { components } from "./schema";

type Schema = components["schemas"];
export type Account = Schema["Account"];
export type Target = Schema["Target"];
export type Delivery = Schema["Request"];
export type Submission = Schema["Submission"];
// Enable only after the gateway binds Portal and Approval to the same
// verified session. Never fall back to shared mode on a failed identity check.
export const sharedDelivery =
  import.meta.env.VITE_DELIVERY === "true" && import.meta.env.VITE_DELIVERY_SHARED === "true";
export const sharedAccountKey = ["approval-account", "shared"] as const;
const base = "/dl/grants/api/v1";

export const approvalChanged = new EventTarget();
export function requireOnline() {
  if (!navigator.onLine) throw new APIError(0, "You are offline. No request was sent.");
}

export function targets(build: DevBuild): Target[] {
  if (build.status.status !== "SUCCESS") return [];
  const available = new Map<string, Target>();
  for (const { approvalURL, ociFile } of build.status.buildReport?.binaries ?? []) {
    if (!approvalURL || !ociFile?.file || !ociFile.repo || !ociFile.tag) continue;
    const file = { repository: ociFile.repo, tag: ociFile.tag, filename: ociFile.file };
    available.set(JSON.stringify(file), file);
  }
  return [...available.values()];
}

export async function loadTargets(id: number, signal: AbortSignal) {
  const build = await getBuild(id, signal);
  if (build.id !== id) throw new Error("Build changed. Check the build again.");
  return targets(build);
}

async function request(
  path: string,
  signal: AbortSignal,
  email?: string,
  body?: object,
  headers?: Record<string, string>,
): Promise<Response> {
  const response = await fetch(base + path, {
    signal,
    cache: "no-store",
    mode: "same-origin",
    credentials: "same-origin",
    redirect: "manual",
    headers: { ...(email ? { "X-Approval-Account": email } : {}), ...headers },
    ...(body && { method: "POST", body: JSON.stringify(body), referrerPolicy: "strict-origin" as const }),
  });
  if (
    email &&
    (response.type === "opaqueredirect" ||
      response.status === 401 ||
      response.headers.get("X-Approval-Account-Changed") === "true")
  )
    approvalChanged.dispatchEvent(new Event("change"));
  if (response.type === "opaqueredirect" || response.status === 401) {
    if (sharedDelivery) expireSession();
    throw new APIError(401, "Sign in to Delivery Approval.");
  }
  if (!response.ok) {
    const id = response.headers.get("x-request-id");
    const message =
      response.status === 403
        ? "Access denied. Check your approval account and permissions."
        : response.status === 404
          ? "This request or service is unavailable."
          : response.status === 429
            ? "Request limit reached. Check your existing requests."
            : response.status === 400
              ? "Check the repository, tag, filename, note and lifetime."
              : "Delivery Approval could not complete this request.";
    throw new APIError(response.status, id ? message + " Request ID " + id : message);
  }
  if (!response.headers.get("content-type")?.includes("application/json"))
    throw new Error("Unexpected approval service response.");
  return response;
}

async function json<T>(...args: Parameters<typeof request>): Promise<T> {
  return (await request(...args)).json();
}

export async function account(signal: AbortSignal) {
  const profile = await json<Account>("/me", signal);
  if (!profile?.email) throw new Error("No approval profile returned.");
  return { ...profile, name: undefined };
}
export async function fetchRequestPage(email: string, pending: boolean, signal: AbortSignal, cursor: string) {
  const path = pending ? "/pending" : "/requests";
  const search = cursor ? `?${new URLSearchParams({ cursor })}` : "";
  const response = await request(path + search, signal, email);
  const rows: Delivery[] = await response.json();
  return { rows, nextCursor: response.headers.get("X-Next-Cursor") || undefined };
}
export const detail = (email: string, id: string, signal: AbortSignal) =>
  json<Delivery>("/requests/" + encodeURIComponent(id), signal, email);

export async function write(
  email: string,
  path: string,
  body: Submission | Schema["Decision"] | Schema["Revocation"],
  key?: string,
) {
  requireOnline();
  const signal = AbortSignal.timeout(15000);
  const [portal, build, actor] = await Promise.all([
    fetch("/web", { method: "HEAD", redirect: "manual", cache: "no-store", signal }),
    sharedDelivery ? null : fetch("/tibuild/api/v2/me", { redirect: "manual", cache: "no-store", signal }),
    account(signal).catch((error) => {
      approvalChanged.dispatchEvent(new Event("change"));
      throw error;
    }),
  ]);
  if (!portal.ok || (build && (!build.ok || (await build.json()).email !== email))) {
    expireSession();
    throw new APIError(403, "Workspace account changed.");
  }
  if (actor.email !== email) {
    if (sharedDelivery) expireSession();
    approvalChanged.dispatchEvent(new Event("change"));
    throw new APIError(403, "Delivery account changed.");
  }
  const { token } = await json<Schema["CSRF"]>("/csrf", signal, email);
  if (!token || isSessionExpired() || document.hidden) throw new Error("Check your current session.");
  return json<Schema["Receipt"]>("/requests" + path, signal, email, body, {
    "Content-Type": "application/json",
    "X-CSRF-Token": token,
    ...(key && { "Idempotency-Key": key }),
  });
}
