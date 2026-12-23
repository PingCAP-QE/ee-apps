import { Alert, Button, Chip, LinearProgress, Paper } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { formatTimestamp } from "../tibuild/devbuild/display";
import { get, readerOptions, snapshotListPath } from "./access";
import type { components } from "./schema";
import { AdvisoryPreview, PolicyPreview } from "../changes/DiscoveryPreview";
import "./gsa.css";

type Item = components["schemas"]["Item"];
type Policy = components["schemas"]["Policy"];
const label = (s: string) => ({
  waiting_pr: "Waiting for PR", waiting_fork: "Waiting for fork", access_ready: "Previously verified",
  active: "Active lease", access_unavailable: "Access unavailable", backoff: "Retry scheduled",
} as Record<string, string>)[s] ?? s.replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
const time = (value?: string) => value ? formatTimestamp(value) : "Not recorded";
const old = (value?: string) => !value || !(Math.abs(Date.now() - Date.parse(value)) <= 180000);

function Failure({error}: {error: Error}) {
  const code = error instanceof APIError ? error.status : 0;
  const message = code === 403 ? "You have no access to this GSA scope." :
    code === 404 ? "This advisory is unavailable." : code === 401 ? "Sign in again." :
      "Could not load the GSA snapshot.";
  return <Alert severity="warning" action={<Button onClick={() => location.reload()}>Reload</Button>}>
    {message} {error instanceof APIError && code >= 500 && error.message && `Request ID ${error.message}`}
  </Alert>;
}

function Status({item}: {item: Item}) {
  const op = item.operation;
  return <div className="gsa-status">
    {item.paused && <Chip size="small" label="Paused" color="warning" />}
    {(!item.paused || item.status !== "paused") && <Chip size="small" label={label(item.status)} />}
    {op?.cleanupPending && item.status !== "cleanup_pending" && <Chip size="small" label="Cleanup pending" color="warning" />}
    {op?.state === "access_ready" && old(op.verifiedAt) && <Chip size="small" label="Verification stale" color="warning" />}
  </div>;
}

function Detail({item,preview}: {item: Item;preview:boolean}) {
  const op = item.operation;
  return <>
    <Paper variant="outlined">
      <h2>{item.advisory}</h2><Status item={item} />
      <dl>
        <dt>Upstream</dt><dd>{item.upstream}</dd>
        <dt>Source</dt><dd>{item.source === "fixed" ? "Fixed registration" : "Discovery"}</dd>
        <dt>Private fork</dt><dd>{item.fork ?? "Not observed"}</dd>
        <dt>Visible pull requests</dt><dd>{item.pulls?.length ? item.pulls.map(p =>
          <div key={p.number}><strong>PR #{p.number}</strong> · {label(p.state)}</div>) : "None recorded"}</dd>
        <dt>Last observation</dt><dd>{time(item.observedAt)}</dd>
      </dl>
      {preview && <AdvisoryPreview key={[item.id,item.paused,op?.cleanupPending].join("-")} item={item}/>}
    </Paper>
    <Paper variant="outlined">
      <h2>Operation progress</h2>
      {!op ? <p>No operation recorded yet.</p> : <dl>
        <dt>Recorded state</dt><dd>{label(op.state)}</dd>
        {op.reason && <><dt>Reason</dt><dd>{label(op.reason)}</dd></>}
        <dt>Last verification</dt><dd>{time(op.verifiedAt)}</dd>
        <dt>{op.leaseUntil ? "Automatic lease" : "Fixed deadline"}</dt><dd>{time(op.leaseUntil ?? op.fixedUntil)}</dd>
        {op.leaseUntil && <><dt>Last renewal</dt><dd>{time(op.renewedAt)}</dd><dt>Policy revision</dt><dd>{op.revision}</dd></>}
        {op.retryAt && <><dt>Retry after</dt><dd>{time(op.retryAt)}</dd></>}
        <dt>Remote cleanup</dt><dd>{op.cleanupPending ? "Pending" : "No pending cleanup recorded"}</dd>
      </dl>}
    </Paper>
  </>;
}

function discoveryState(p: Policy) {
  if (!p.revision) return "Disabled";
  return p.notAfter && Date.parse(p.notAfter) <= Date.now() ? "Expired" : "Configured";
}

function Policies({policies,preview}: {policies: Policy[];preview:boolean}) {
  return policies.map(p => <Paper key={p.upstream} variant="outlined">
    <h2>{p.upstream}</h2>
    <dl>
      <dt>Fixed registrations</dt><dd>{p.fixed}</dd>
      <dt>Discovery</dt><dd>{discoveryState(p)}</dd>
      {p.revision && <>
        <dt>Revision</dt><dd>{p.revision}</dd>
        <dt>Lease duration</dt><dd>{p.leaseSeconds?.toLocaleString()} seconds</dd>
        <dt>Renewal window</dt><dd>{p.renewBefore?.toLocaleString()} seconds</dd>
        <dt>Policy cutoff</dt><dd>{p.notAfter ? time(p.notAfter) : "No fixed cutoff"}</dd>
      </>}
    </dl>
    {preview && discoveryState(p)==="Configured" && <PolicyPreview key={JSON.stringify(p)} policy={p}/>}
  </Paper>);
}

async function load(id: string | undefined, page: number, signal: AbortSignal) {
  if (id === "policies") return get("/gsa-broker/api/v1/policies", signal);
  if (id) {
    if (!/^[a-f0-9]{32}$/.test(id)) throw new APIError(404, "");
    const data = await get("/gsa-broker/api/v1/advisories/{id}",signal,id);
    const op = data.item.operation;
    if (op) {
      const latest = await get("/gsa-broker/api/v1/operations/{id}",signal,op.id);
      if (latest.capturedAt !== data.capturedAt || latest.operation.id !== op.id) throw new APIError(409,"");
      data.item.operation = latest.operation;
    }
    return data;
  }
  const data = await get("/gsa-broker/api/v1/advisories",signal,`?page=${page}&limit=25`);
  const policy = await get("/gsa-broker/api/v1/policies",signal);
  if (data.capturedAt !== policy.capturedAt) throw new APIError(409,"");
  const states = policy.policies.map(discoveryState);
  const discovery = states.includes("Configured") ? "Configured" : states.includes("Expired") ? "Expired" : "Disabled";
  return {...data, discovery, incomplete: data.incomplete || policy.incomplete};
}

function Snapshot({email, page, goToPage}: {email:string; page:number; goToPage:(page:number) => void}) {
  const {id: routeID} = useParams();
  const id = routeID === "snapshots" ? undefined : routeID;
  const result = useQuery({
    queryKey:["gsa",email,id,page], queryFn:({signal})=>load(id,page,signal),
    retry: (i,e) => i < 1 && e instanceof APIError && e.status === 409,
    gcTime: 0, refetchInterval: 60000,
  });
  if (result.isError) return <Failure error={result.error}/>;
  if (result.isPending) return <LinearProgress aria-label="Loading snapshot"/>;
  const data = result.data;
  const preview = !data.incomplete && !old(data.capturedAt);
  return <>
    <div className="gsa-meta">
      <span>Snapshot · {time(data.capturedAt)}</span>
      <Button size="small" onClick={()=>void result.refetch()} disabled={result.isFetching}>Refresh</Button>
    </div>
    {(data.incomplete || old(data.capturedAt)) && <Alert severity="warning">
      {data.incomplete ? "Incomplete snapshot. Some observations may be missing." : "Snapshot is stale."}
    </Alert>}
    {"item" in data ? <Detail item={data.item} preview={preview}/> : "policies" in data ? <Policies policies={data.policies} preview={preview}/> :
      <>
        {data.discovery === "Disabled" && <Alert severity="info">Discovery is disabled.</Alert>}
        {data.discovery === "Expired" && <Alert severity="warning">Discovery policy expired.</Alert>}
        {data.items.length > 0 ? <Paper variant="outlined" className="gsa-list">
          {data.items.map(item=><div className="gsa-row" key={item.id}>
            <div><Link to={{pathname: `/gsa/${item.id}`, search: pageSearch(page)}}>{item.advisory}</Link><small>{item.upstream}</small></div>
            <Status item={item}/>
            <small>{item.source === "fixed" ? "Fixed" : "Discovered"} · {time(item.observedAt ?? item.operation?.verifiedAt)}</small>
          </div>)}
        </Paper> : !data.incomplete && !old(data.capturedAt) && data.discovery === "Configured" && page===1 &&
          <Paper variant="outlined">No advisories in your scope.</Paper>}
        {(data.total > 25 || page>1) && <div className="gsa-pages">
          <Button disabled={page===1} onClick={()=>goToPage(page-1)}>Previous</Button>
          <span>Page {page} · {data.total} total</span>
          <Button disabled={page*25>=data.total} onClick={()=>goToPage(page+1)}>Next</Button>
        </div>}
      </>}
  </>;
}

const pageSearch = (page: number) => page > 1 ? `?page=${page}` : "";

export default function Page() {
  const reader = useQuery(readerOptions);
  const {id} = useParams();
  const [params, setParams] = useSearchParams();
  const requestedPage = Number(params.get("page"));
  const page = Number.isInteger(requestedPage) && requestedPage > 0 && requestedPage <= 1000000 ? requestedPage : 1;
  const search = pageSearch(page);
  return <section className="gsa">
    <div className="page-heading"><h1>GSA {id==="policies" ? "policies" : "advisories"}</h1>
      <div>{id !== "snapshots" && id && <Button component={Link} to={{pathname:snapshotListPath, search}}>Advisories</Button>}
        {snapshotListPath !== "/gsa" && <Button component={Link} to="/gsa">Build advisories</Button>}
        {id!=="policies" && <Button component={Link} to={{pathname:"/gsa/policies", search}}>Policies</Button>}
      </div>
    </div>
    <p>Read only · The controller records past checks. Each credential request requires a fresh authorization decision.</p>
    {reader.isError ? <Failure error={reader.error}/> : reader.isPending || reader.isFetching ?
      <LinearProgress aria-label="Checking GSA access"/> : <Snapshot key={reader.data.email} email={reader.data.email}
        page={page} goToPage={(next) => setParams(pageSearch(next))}/>}
  </section>;
}
