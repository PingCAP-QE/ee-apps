// The original bundle remains usable during the pilot. Rebuild with the flag
// enabled only once the Portal audience includes every legacy browser user.
export function portalTarget(url: URL, enabled?: string): string | undefined {
  if (enabled !== "true" || url.origin !== "https://prow.pingcap.net" || url.pathname !== "/tibuild/web") return;
  if (url.searchParams.get("legacy") === "1") return;
  const ids = url.searchParams.getAll("build");
  if (ids.length > 1 || (ids.length && (!/^[1-9]\d*$/.test(ids[0]) || !Number.isSafeInteger(Number(ids[0]))))) return;
  const filters = new URLSearchParams();
  for (const [key, value] of url.searchParams) {
    if (["scope", "createdBy", "q", "status", "product", "direction", "page"].includes(key)) filters.set(key, value);
  }
  return "/web/tibuild" + (ids.length ? "/" + ids[0] : "") + (filters.size ? "?" + filters : "");
}

// Only hand off to an accessible Portal page. A Google redirect, a denial or
// a generic 200 from a fallback proxy must leave the original app available.
export async function accessiblePortalTarget(url: URL, enabled?: string) {
  const target = portalTarget(url, enabled);
  if (!target) return;
  try {
    const response = await fetch(target, {
      method: "HEAD", mode: "same-origin", credentials: "same-origin",
      redirect: "manual", cache: "no-store", signal: AbortSignal.timeout(3000),
    });
    if (response.status === 200 && response.headers.get("X-EE-Portal") === "tibuild-v1") return target;
  } catch {
    // A timeout or network failure falls back to the legacy app.
  }
}
