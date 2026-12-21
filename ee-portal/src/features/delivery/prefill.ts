// A legacy URL is an editable draft. Never infer approval, identity, lifetime
// or a destination from it. Reject the whole draft if any file is ambiguous.
export function legacyDraft(params: URLSearchParams) {
  const fields = ["repository", "tag", "file", "files", "note"];
  if (!fields.some((key) => params.has(key))) return { raw: "", note: "" };
  if (params.has("buildId") || fields.some((key) => key !== "file" && params.getAll(key).length > 1)) return null;
  const note = params.get("note")?.trim() ?? "";
  if (note.length > 1024) return null;
  if (!fields.slice(0, 4).some((key) => params.has(key))) return { raw: "", note };
  const repo = params.get("repository")?.trim() ?? "";
  const tag = params.get("tag")?.trim() ?? "";
  if (
    repo.length > 512 ||
    repo.includes("..") ||
    !/^[a-zA-Z0-9][\w.-]*(?::\d+)?(?:\/[\w.-]+)+$/.test(repo) ||
    !/^\w[\w.-]{0,127}$/.test(tag)
  )
    return null;
  const names = new Set<string>();
  for (const value of [...params.getAll("file"), ...params.getAll("files")]) {
    for (const part of value.split(/[,\n]/)) {
      const name = part.trim();
      if (!name) continue;
      if (
        name === "." ||
        name === ".." ||
        /[\s/\\\p{Cc}\uFFFD]/u.test(name) ||
        new TextEncoder().encode(name).length > 255
      )
        return null;
      names.add(name);
      if (names.size > 30) return null;
    }
  }
  if (!names.size) return null;
  return { raw: [...names].map((name) => [repo, tag, name].join(" ")).join("\n"), note };
}
