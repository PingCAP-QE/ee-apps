import type { Schema } from "./access";
import { request } from "./access";
import { APIError } from "../../shared/api/createClient";

// Keep private filters out of URLs. Never combine pages from different snapshots.
export async function snapshot({signal}: {signal: AbortSignal}) {
  const first = await request("policies", signal, 1);
  if (!first.digest || first.total < 0 || first.total > 100000) throw new Error("Invalid snapshot");
  const entries = [...first.entries];
  for (let page = 2; entries.length < first.total; page++) {
    const next = await request("policies", signal, page);
    if (next.digest !== first.digest || next.total !== first.total || !next.entries.length) {
      throw new APIError(409, "Snapshot changed");
    }
    entries.push(...next.entries);
  }
  if (entries.length !== first.total) throw new Error("Invalid snapshot");
  return {...first, entries};
}

export const callerName = (g: Schema["Grant"]) => g.caller.namespace + "/" + g.caller.serviceAccount;

// Single-segment Go path.Match syntax. Track reachable positions instead of
// building a backtracking regex from policy data. Only the broker authorizes.
export function matches(pattern: string, repo: string) {
  const p = pattern.toLowerCase(), name = repo.toLowerCase();
  let positions = new Set([0]);
  let i = 0;
  const take = () => { if (p[i] === "\\") i++; return p[i++]; };
  while (i < p.length && positions.size) {
    const token = p[i++];
    if (token === "*") {
      for (let n = Math.min(...positions); n <= name.length; n++) positions.add(n);
      continue;
    }
    const ranges: [string,string][] = [];
    let negate = false;
    if (token === "[") {
      if (p[i] === "^") { negate = true; i++; }
      while (i < p.length && p[i] !== "]") {
        const lo = take();
        if (p[i] === "-") { i++; ranges.push([lo,take()]); }
        else ranges.push([lo,lo]);
      }
      if (p[i++] !== "]") return false;
    } else if (token !== "?") {
      const c = token === "\\" ? p[i++] : token;
      ranges.push([c,c]);
    }
    const next = new Set<number>();
    for (const n of positions) {
      if (n < name.length && (token === "?" || ranges.some(([lo,hi]) => lo <= name[n] && name[n] <= hi) !== negate)) next.add(n+1);
    }
    positions = next;
  }
  return positions.has(name.length);
}

export function includesRepo(g: Schema["Grant"], target: string) {
  const [owner, repo] = target.toLowerCase().split("/");
  return (g.owner === "*" || g.owner.toLowerCase() === owner) && g.repositories.some(pattern => matches(pattern, repo));
}

export function coverage(s: Schema["Status"], digest: string, now: number) {
  const rows = s.reports ?? [];
  const stale = (time: string) => !(Math.abs(now - Date.parse(time)) <= 30000);
  if (s.cluster !== "gcp" || !s.expected || s.expected !== s.discovered || rows.length !== s.expected ||
      rows.some(r => !r.instance) || new Set(rows.map(r => r.instance)).size !== s.expected) return "Partial coverage";
  if (stale(s.observedAt) || rows.some(r => stale(r.observedAt)) || s.coverage === "stale") return "Stale report";
  if (rows.some(r => r.failure || !r.target) || s.coverage === "failed") return "Load failed";
  if (rows.some(r => r.digest !== digest || r.target !== digest) || s.coverage === "different") return "Digest mismatch";
  return s.coverage === "consistent" ? "Observed replicas agree" : "Partial coverage";
}
