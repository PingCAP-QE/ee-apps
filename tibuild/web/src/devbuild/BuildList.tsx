import { useQuery } from "@tanstack/react-query";
import { Button, LinearProgress, MenuItem, TextField } from "@mui/material";
import { Link, useSearchParams } from "react-router-dom";
import type { FormEvent } from "react";
import { listBuilds, listProducts, type DevBuild } from "../api/devbuild";
import { BuildStatusChip, LoadError } from "./BuildUI";
import { buildStatuses, formatTimestamp, isActiveBuild, parseBuildStatus } from "./display";

const pageSize = 30;

export function BuildList() {
  const [params, setParams] = useSearchParams();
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
    queryKey: ["devbuilds", { page, search, status, product }],
    queryFn: ({ signal }) => listBuilds({ page, pageSize, scope: "all", q: search || undefined, status, product: product || undefined }, signal),
    refetchInterval: ({ state }) => state.data?.some((build) => isActiveBuild(build.status.status)) ? 10_000 : false,
  });
  const rows = builds.data ?? [];

  function update(name: string, value: string) {
    const next = new URLSearchParams(params);
    if (name !== "page") next.delete("page");
    if (value) next.set(name, value);
    else next.delete(name);
    if (next.toString() !== params.toString()) setParams(next);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = new FormData(event.currentTarget).get("q");
    if (typeof value === "string") update("q", value.trim());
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
      <div className="build-filters">
        <form className="build-search" onSubmit={submit}>
          <TextField key={search} defaultValue={search} name="q" type="search" label="Search builds" placeholder="Build ID, Git ref, or creator" size="small" fullWidth />
          <Button type="submit" variant="outlined">Search</Button>
        </form>
        <TextField select label="Status" value={status ?? ""} size="small" onChange={(event) => update("status", event.target.value)}>
          <MenuItem value="">All statuses</MenuItem>
          {Object.entries(buildStatuses).map(([value, { label }]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
        </TextField>
        <TextField select label="Product" value={product} size="small" onChange={(event) => update("product", event.target.value)}>
          <MenuItem value="">All products</MenuItem>
          {product && !labels.has(product) && <MenuItem value={product}>{product}</MenuItem>}
          {choices.data?.map(({ id, label }) => <MenuItem key={id} value={id}>{label}</MenuItem>)}
        </TextField>
        {(search || status || product) && <Button onClick={() => setParams({})}>Clear filters</Button>}
      </div>
      {choices.isError && <p className="muted" role="status">Product filters are unavailable. <Button size="small" onClick={() => void choices.refetch()}>Retry</Button></p>}
      {builds.isPending && <LinearProgress aria-label="Loading builds" />}
      {builds.isError && <LoadError error={builds.error} retry={() => void builds.refetch()} />}
      {builds.data && (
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
                      <td><time dateTime={build.meta.createdAt}>{formatTimestamp(build.meta.createdAt)}</time><span className="creator">{build.meta.createdBy}</span></td>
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
                  </li>
                ))}
              </ul>
            </>
          ) : <p className="empty-state" role="status">No builds found.</p>}
          {(page > 1 || rows.length === pageSize) && (
            <nav className="build-pagination" aria-label="Build pages">
              <Button disabled={page === 1} onClick={() => update("page", page === 2 ? "" : String(page - 1))}>Previous</Button>
              <span>Page {page}</span>
              <Button disabled={rows.length < pageSize} onClick={() => update("page", String(page + 1))}>Next</Button>
            </nav>
          )}
        </section>
      )}
    </>
  );
}
