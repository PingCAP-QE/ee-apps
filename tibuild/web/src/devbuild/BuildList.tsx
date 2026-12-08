import { useQuery } from "@tanstack/react-query";
import ClearRounded from "@mui/icons-material/ClearRounded";
import SearchRounded from "@mui/icons-material/SearchRounded";
import { Alert, Button, IconButton, InputAdornment, LinearProgress, MenuItem, TextField, ToggleButton, ToggleButtonGroup } from "@mui/material";
import { Link, useSearchParams } from "react-router-dom";
import type { FormEvent } from "react";
import { useAccount } from "../account/useAccount";
import { APIError } from "../api/client";
import { listBuilds, listProducts, type DevBuild } from "../api/devbuild";
import { BuildSuccessRate } from "./BuildSuccessRate";
import { BuildStatusChip, LoadError } from "./BuildUI";
import { buildStatuses, formatTimestamp, isActiveBuild, parseBuildStatus } from "./display";

const pageSize = 30;

export function BuildList() {
  const [params, setParams] = useSearchParams();
  const account = useAccount();
  const scope = params.get("scope") === "all" ? "all" : "mine";
  const createdBy = scope === "all" ? params.get("createdBy") ?? "" : "";
  const search = params.get("q") ?? "";
  const status = parseBuildStatus(params.get("status"));
  const product = params.get("product") ?? "";
  const requestedPage = Number(params.get("page"));
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1;
  const choices = useQuery({
    queryKey: ["devbuild-products"],
    queryFn: ({ signal }) => listProducts(signal),
    staleTime: 5 * 60_000,
  });
  const labels = new Map(choices.data?.map(({ id, label }) => [id, label]));
  const builds = useQuery({
    queryKey: ["devbuilds", { page, scope, createdBy, search, status, product, account: scope === "mine" ? account.data?.email : undefined }],
    queryFn: ({ signal }) => listBuilds({
      page, pageSize, scope, createdBy: createdBy || undefined, q: search || undefined, status, product: product || undefined,
    }, signal),
    enabled: scope === "all" || account.isSuccess,
    refetchInterval: ({ state }) => state.data?.some((build) => isActiveBuild(build.status.status)) ? 10_000 : false,
  });
  const rows = builds.data ?? [];
  const accountRequired = scope === "mine" && account.isError;

  function update(filters: Record<string, string>) {
    const next = new URLSearchParams(params);
    if (!Object.hasOwn(filters, "page")) next.delete("page");
    for (const [name, value] of Object.entries(filters)) {
      if (value) next.set(name, value);
      else next.delete(name);
    }
    if (next.toString() !== params.toString()) setParams(next);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    update({ q: String(form.get("q") ?? "").trim(), createdBy: String(form.get("createdBy") ?? "").trim() });
  }

  function creatorFilter(creator: string) {
    return creator && (
      <button className="creator creator-filter" type="button" onClick={() => update({ scope: "all", createdBy: creator })}>
        {creator}
      </button>
    );
  }

  function buildLink(build: DevBuild) {
    const detailParams = new URLSearchParams(params);
    detailParams.set("build", String(build.id));
    return (
      <Link to={{ search: detailParams.toString() }} className="build-id">
        #{build.id}
      </Link>
    );
  }

  return (
    <>
      <div className="page-heading"><h1>Development builds</h1></div>
      <BuildSuccessRate rows={accountRequired ? undefined : builds.data} />
      <ToggleButtonGroup
        className="build-scope"
        value={scope}
        exclusive
        size="small"
        aria-label="Build scope"
        onChange={(_, next) => {
          if (next) update({ scope: next === "all" ? "all" : "", createdBy: "" });
        }}
      >
        <ToggleButton value="mine">My builds</ToggleButton>
        <ToggleButton value="all">All builds</ToggleButton>
      </ToggleButtonGroup>
      <form className="build-filters" onSubmit={submit}>
        <div className="build-search">
          <TextField key={search} defaultValue={search} name="q" type="search" placeholder="Build ID, Git ref, or creator" size="small" fullWidth
            slotProps={{
              htmlInput: { "aria-label": "Search builds" },
              input: { startAdornment: <InputAdornment position="start"><SearchRounded fontSize="small" /></InputAdornment> },
            }}
          />
          <Button type="submit" variant="outlined" title={scope === "all" ? "Apply search and creator filters" : undefined}>Search</Button>
        </div>
        {scope === "all" && (
          <TextField key={createdBy} className="creator-field" defaultValue={createdBy} name="createdBy" label="Created by"
            placeholder="name@example.com" size="small"
            slotProps={{
              inputLabel: { shrink: true },
              input: { endAdornment: createdBy && (
                <InputAdornment position="end">
                  <IconButton aria-label="Clear creator filter" size="small" edge="end" onClick={() => update({ createdBy: "" })}><ClearRounded fontSize="small" /></IconButton>
                </InputAdornment>
              ) },
            }}
          />
        )}
        <TextField select label="Status" value={status ?? ""} size="small" slotProps={{ inputLabel: { shrink: true }, select: { displayEmpty: true } }} onChange={(event) => update({ status: event.target.value })}>
          <MenuItem value="">All statuses</MenuItem>
          {Object.entries(buildStatuses).map(([value, { label }]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
        </TextField>
        <TextField select label="Product" value={product} size="small" slotProps={{ inputLabel: { shrink: true }, select: { displayEmpty: true } }} onChange={(event) => update({ product: event.target.value })}>
          <MenuItem value="">All products</MenuItem>
          {product && !labels.has(product) && <MenuItem value={product}>{product}</MenuItem>}
          {choices.data?.map(({ id, label }) => <MenuItem key={id} value={id}>{label}</MenuItem>)}
        </TextField>
        {(search || status || product) && <Button onClick={() => setParams(scope === "all" ? { scope } : {})}>Clear filters</Button>}
      </form>
      {choices.isError && <p className="muted" role="status">Product filters are unavailable. <Button size="small" onClick={() => void choices.refetch()}>Retry</Button></p>}
      {accountRequired && (
        <Alert severity="error" action={
          account.error instanceof APIError && account.error.status === 401
            ? <Button color="inherit" onClick={() => window.location.reload()}>Sign in</Button>
            : <Button color="inherit" onClick={() => void account.refetch()}>Retry</Button>
        }>
          Could not verify your account to load your builds.
        </Alert>
      )}
      {!accountRequired && builds.isPending && <LinearProgress aria-label="Loading builds" />}
      {!accountRequired && builds.isError && <LoadError error={builds.error} retry={() => void builds.refetch()} />}
      {!accountRequired && builds.data && (
        <section className="build-list" aria-label="Build results">
          {rows.length ? (
            <>
              <table className="desktop-table">
                <thead>
                  <tr><th scope="col">Build / Git ref</th><th scope="col">Product</th><th scope="col">Status</th><th scope="col">Platform</th><th scope="col">Created</th></tr>
                </thead>
                <tbody>
                  {rows.map((build) => (
                    <tr key={build.id}>
                      <td>{buildLink(build)}<code className="git-ref">{build.spec.gitRef}</code></td>
                      <td>{labels.get(build.spec.product) ?? build.spec.product}</td>
                      <td><BuildStatusChip status={build.status.status} /></td>
                      <td><code>{build.spec.platform ?? "—"}</code></td>
                      <td><time dateTime={build.meta.createdAt}>{formatTimestamp(build.meta.createdAt)}</time>{creatorFilter(build.meta.createdBy)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <ul className="mobile-cards">
                {rows.map((build) => (
                  <li key={build.id}>
                    <div className="mobile-card-heading">{buildLink(build)}<BuildStatusChip status={build.status.status} /></div>
                    <code className="git-ref">{build.spec.gitRef}</code>
                    <div className="mobile-card-meta">
                      <span>{labels.get(build.spec.product) ?? build.spec.product}</span>
                      <code>{build.spec.platform ?? "—"}</code>
                      <time dateTime={build.meta.createdAt}>{formatTimestamp(build.meta.createdAt)}</time>
                    </div>
                    {creatorFilter(build.meta.createdBy)}
                  </li>
                ))}
              </ul>
            </>
          ) : <p className="empty-state" role="status">No builds found.</p>}
          {(page > 1 || rows.length === pageSize) && (
            <nav className="build-pagination" aria-label="Build pages">
              <Button disabled={page === 1} onClick={() => update({ page: page === 2 ? "" : String(page - 1) })}>Previous</Button>
              <span>Page {page}</span>
              <Button disabled={rows.length < pageSize} onClick={() => update({ page: String(page + 1) })}>Next</Button>
            </nav>
          )}
        </section>
      )}
    </>
  );
}
