// The original bundle remains usable during the pilot. Rebuild with the flag
// enabled only once the Portal audience includes every legacy browser user.
export function portalTarget(url: URL, enabled?: string): string | undefined {
  if (enabled !== "true" || url.origin !== "https://prow.pingcap.net" || url.pathname !== "/tibuild/web") return;
  const ids = url.searchParams.getAll("build");
  if (ids.length > 1 || (ids.length && (!/^[1-9]\d*$/.test(ids[0]) || !Number.isSafeInteger(Number(ids[0]))))) return;
  const filters = new URLSearchParams();
  for (const [key, value] of url.searchParams) {
    if (["scope", "createdBy", "q", "status", "product", "direction", "page"].includes(key)) filters.set(key, value);
  }
  return "/web/tibuild" + (ids.length ? "/" + ids[0] : "") + (filters.size ? "?" + filters : "");
}
