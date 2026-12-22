import { Alert, Button, Paper, TextField } from "@mui/material";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { APIError } from "../../shared/api/createClient";
import { request, type Schema } from "./access";
import { callerName, includesRepo } from "./policy";

const pair = /^[\w.-]{1,253}\/[\w.-]{1,253}$/;
const split = (s:string) => s.trim().split(/[,\s]+/).filter(Boolean);

function parse(form: HTMLFormElement, digest: string): Schema["Simulation"] | undefined {
  const fields = new FormData(form);
  const value = (key: string) => String(fields.get(key) ?? "").trim();
  const caller = value("caller"), repo = value("repo");
  if (!pair.test(caller) || !pair.test(repo)) return;
  const [namespace, serviceAccount] = caller.split("/");
  const extra = split(value("extra"));
  if (!extra.every(r => /^[\w.-]{1,253}$/.test(r))) return;
  const permissions: Record<string,string> = Object.create(null);
  for (const p of split(value("permissions"))) {
    const match = /^([\w.-]+):(read|write)$/.exec(p.toLowerCase());
    if (!match || match[1] in permissions) return;
    permissions[match[1]] = match[2];
  }
  if (!Object.keys(permissions).length) return;
  return {digest, caller:{namespace,serviceAccount}, repo, permissions,
    ...(extra.length && {repositories:[repo.split("/")[1],...extra]})};
}

function Comparison({input, decision, entries}: {input: Schema["Simulation"]; decision: Schema["Decision"]; entries: Schema["Grant"][]}) {
  const candidates = decision.match ? [decision.match] : entries.filter(g =>
    callerName(g) === input.caller.namespace + "/" + input.caller.serviceAccount && includesRepo(g,input.repo));
  const explanation: Record<string,string> = {
    caller_or_owner: "No grant for this caller and owner.",
    repository: "No single grant covers this repository set. Extra repositories must be explicit.",
    permission: "Requested permissions exceed the available ceiling.",
  };
  return <Paper variant="outlined" className="gh-result" aria-live="polite">
    <Alert severity={decision.allowed ? "info" : "warning"}>
      <strong>{decision.allowed ? "App policy allows this request" : "App policy denies this request"}</strong>
      {!decision.allowed && <div>{explanation[decision.reason] ?? "No matching grant."}</div>}
    </Alert>
    <p>{decision.gsaCandidate ? "GSA requires runtime checks. A delegation pattern is not an authorization." :
      "This request is not eligible for GSA delegation."} Installation coverage is checked at runtime.</p>
    <div>Requested {Object.entries(decision.permissions).map(([key,v]) => key+":"+v).join(", ")}</div>
    {!decision.match && !!candidates.length && <p>Primary repository candidates only. Grants cannot be combined.</p>}
    {candidates.map(g => <div className="gh-instance" key={g.rule+"-"+g.entry}>
      <strong>{decision.match ? "Matched" : "Candidate"} rule {g.rule} · Entry {g.entry}</strong>
      {input.repositories?.filter(repo => repo.toLowerCase() !== input.repo.split("/")[1].toLowerCase() &&
        !g.repositories.some(name => name.toLowerCase() === repo.toLowerCase()))
        .map((repo,i) => <div key={i}>Missing explicit grant: {repo}</div>)}
      {Object.entries(decision.permissions).map(([key,value]) => {
        const max = Object.hasOwn(g.maxPermissions,key) ? g.maxPermissions[key] : undefined;
        const over = !max || (value === "write" && max !== "write");
        return <div key={key}>{key} · requested {value} · ceiling {max ?? "none"}{over && " · exceeds ceiling"}</div>;
      })}
    </div>)}
    <div>Simulated snapshot <code>{decision.digest}</code></div>
  </Paper>;
}

export function Simulation({entries,digest}: {entries: Schema["Grant"][];digest: string}) {
  const [result,setResult] = useState<{input: Schema["Simulation"]; decision: Schema["Decision"]}>();
  const [error,setError] = useState("");
  const [busy,setBusy] = useState(false);
  const current = useRef<AbortController | null>(null);
  useEffect(() => () => current.current?.abort(), []);
  const clear = () => { current.current?.abort(); setBusy(false); setResult(undefined); setError(""); };
  async function run(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    clear();
    const input = parse(e.currentTarget,digest);
    if (!input) { setError("Check the caller, repository names and permission levels."); return; }
    const controller = current.current = new AbortController();
    setBusy(true);
    try {
      const decision = await request("simulations",controller.signal,input);
      if (decision.digest !== digest) throw new APIError(409,"Snapshot changed");
      if (!controller.signal.aborted) setResult({input,decision});
    } catch (err) {
      const code = err instanceof APIError ? err.status : 0;
      if (!controller.signal.aborted) setError(code === 403 ? "Simulation access denied" :
        code === 409 ? "Snapshot changed. Refresh before simulating again." :
        code === 400 ? "Invalid request. Check the caller and repository set." : "Simulation unavailable");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return <>
    <p>Evaluate the loaded App policy without issuing a token, fetching credentials or changing grants.</p>
    <form autoComplete="off" onSubmit={run} onChange={clear}>
      <div className="gh-grid">
        <TextField name="caller" label="Caller" helperText="namespace/service-account" />
        <TextField name="repo" label="Target repository" helperText="owner/repository" />
        <TextField name="extra" label="Additional repositories" helperText="Optional · names under the same owner, separated by commas" />
        <TextField name="permissions" label="Permissions" defaultValue="contents:read" helperText="Comma-separated, e.g. contents:read, issues:write" />
      </div>
      <Button type="submit" variant="contained" disabled={busy}>Run simulation</Button>
    </form>
    {error && <Alert severity="warning">{error}</Alert>}
    {result && <Comparison {...result} entries={entries} />}
  </>;
}
