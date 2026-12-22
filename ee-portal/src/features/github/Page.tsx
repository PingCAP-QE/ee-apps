import { Alert, Button, Chip, LinearProgress, Pagination, Paper, TextField } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { NavLink, useParams } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { formatTimestamp } from "../tibuild/devbuild/display";
import { githubReader, request, type Schema } from "./access";
import { callerName, coverage, includesRepo, snapshot } from "./policy";
import { Simulation } from "./Simulation";
import { GrantPreview } from "../changes/GrantPreview";
import "./github.css";

function Failure({error}: {error: Error}) {
  const code = error instanceof APIError ? error.status : 0;
  return <Alert severity="warning" action={<Button onClick={() => location.reload()}>Reload</Button>}>
    {code === 403 ? "GitHub policy access denied" : code === 409 ? "Snapshot changed. Reload before continuing." : "GitHub policy unavailable"}
  </Alert>;
}

function Reports({status, digest}: {status: Schema["Status"]; digest: string}) {
  const [,tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick(n => n+1), 5000);
    return () => clearInterval(timer);
  }, []);
  const state = coverage(status, digest, Date.now());
  const rows = status.reports ?? [];
  return <details className="gh-reports">
    <summary><strong>GCP</strong> · {rows.length}/{status.expected} reports · <Chip size="small" label={state}
      color={state === "Observed replicas agree" ? "default" : "warning"} /> <span>Replica details</span></summary>
    <p>Observed {formatTimestamp(status.observedAt)} · {status.discovered} discovered. Targets are local projections.
      These observations do not verify the external source or every running replica.</p>
    {rows.map((r,i) => <div key={i} className="gh-instance">
      <strong>{r.instance}</strong> · {r.failure || "Loaded"} · {formatTimestamp(r.loadedAt)}
      <div>Last attempt {formatTimestamp(r.attemptedAt)} · Reported {formatTimestamp(r.observedAt)}</div>
      <div>Target <code>{r.target || "Unknown"}</code></div>
      <div>Loaded <code>{r.digest}</code></div>
    </div>)}
  </details>;
}

function Grants({entries}: {entries: Schema["Grant"][]}) {
  const [caller, setCaller] = useState("");
  const [repo, setRepo] = useState("");
  const [page, setPage] = useState(1);
  const target = repo.trim();
  const invalid = !!target && !/^[\w.-]{1,253}\/[\w.-]{1,253}$/.test(target);
  const rows = entries.filter(g => callerName(g).includes(caller.trim()) && (!target || (!invalid && includesRepo(g, target))));
  return <>
    <div className="gh-grid">
      <TextField label="Filter by caller" placeholder="namespace/service-account" autoComplete="off" value={caller}
        onChange={e => {setCaller(e.target.value);setPage(1);}} />
      <TextField label="Filter by repository" placeholder="owner/repository" autoComplete="off" value={repo}
        error={invalid} helperText={invalid && "Enter owner/repository"} onChange={e => {setRepo(e.target.value);setPage(1);}} />
    </div>
    <p>{rows.length} of {entries.length} grants · Patterns apply to the primary repository only. Additional repositories must be named explicitly.</p>
    <Paper variant="outlined" className="gh-grants">
      <div className="gh-grant gh-head"><span>Caller</span><span>Owner / repository patterns</span><span>Permission ceiling</span></div>
      {!rows.length && <p>No matching grants</p>}
      {rows.slice((page-1)*20,page*20).map(g => <div className="gh-grant" key={g.rule+"-"+g.entry}>
        <div><strong>{callerName(g)}</strong><small>Rule {g.rule} · Entry {g.entry}</small></div>
        <div>{g.repositories.map((pattern,i) => <code key={i}>{g.owner}/{pattern}</code>)}</div>
        <div>{Object.entries(g.maxPermissions).map(([key,level]) => <Chip key={key} size="small" label={key+" · "+level} />)}</div>
      </div>)}
    </Paper>
    {rows.length > 20 && <Pagination count={Math.ceil(rows.length/20)} page={page} onChange={(_,v) => setPage(v)} size="small" siblingCount={0} />}
  </>;
}

function Diagnostics({email}: {email: string}) {
  const {tab} = useParams();
  const options = {retry:false, gcTime:0, refetchOnWindowFocus:false} as const;
  const policies = useQuery({...options,queryKey:["github",email,"policies"],queryFn:snapshot});
  const status = useQuery({...options,queryKey:["github",email,"status"],queryFn:({signal}) => request("status", signal),refetchInterval:20000});
  if (policies.isError) return <Failure error={policies.error} />;
  if (status.error instanceof APIError && status.error.status === 403) return <Failure error={status.error} />;
  if (!policies.data) return <LinearProgress />;
  const {entries,digest} = policies.data;
  return <section className="gh-page">
    <div className="gh-bar">
      <div><h1>GitHub policy</h1><span>Read-only diagnostics · GCP</span></div>
      <Button variant="outlined" onClick={() => location.reload()}>Refresh snapshot</Button>
    </div>
    <Paper variant="outlined" className="gh-summary">
      {status.isError ? <Alert severity="warning">GCP · Status unknown</Alert> :
        status.data ? <Reports status={status.data} digest={digest} /> : <LinearProgress />}
      <div>Tencent Cloud · Not connected</div>
      <div>Snapshot <code>{digest}</code></div>
    </Paper>
    <nav aria-label="GitHub policy">
      <NavLink to="/github/policies" aria-current={tab !== "permissions" ? "page" : undefined}>Grants</NavLink>
      <NavLink to="/github/permissions">Simulation</NavLink>
    </nav>
    {tab === "permissions" ? <Simulation key={digest} digest={digest} entries={entries} /> : <><GrantPreview key={digest} entries={entries} /><Grants entries={entries} /></>}
  </section>;
}

export default function Page() {
  const reader = useQuery(githubReader);
  if (reader.isError) return <Failure error={reader.error} />;
  if (!reader.data || reader.isFetching) return <LinearProgress />;
  return <Diagnostics key={reader.data.email} email={reader.data.email} />;
}
