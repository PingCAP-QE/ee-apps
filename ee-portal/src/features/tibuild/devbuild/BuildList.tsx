import { useQuery, useQueryClient } from "@tanstack/react-query";
import AddRounded from "@mui/icons-material/AddRounded";
import SearchRounded from "@mui/icons-material/SearchRounded";
import { Alert, Button, InputAdornment, LinearProgress, MenuItem, Pagination, PaginationItem, TextField, ToggleButton, ToggleButtonGroup } from "@mui/material";
import { useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useAccount } from "../account/useAccount";
import { APIError } from "../api/client";
import { getBuildCapabilities, listBuilds, type DevBuild } from "../api/devbuild";
import { BuildFilter } from "./BuildFilter";
import { BuildSuccessRate } from "./BuildSuccessRate";
import { BuildTable } from "./BuildTable";
import { CreateBuildDrawer } from "./CreateBuildDrawer";
import { BuildStatusChip, LoadError } from "./BuildUI";
import type { Direction } from "./buildColumns";
import { buildScenarios, gsaBuildsEnabled, type BuildScenario } from "./buildScenarios";
import { buildStatuses, formatTimestamp, isActiveBuild, parseBuildStatus } from "./display";

const pageSize = 30;
const statusOptions = Object.entries(buildStatuses).map(([value, { label }]) => ({ value, label }));

export function BuildList({ creating, scenario }: { creating: boolean; scenario: BuildScenario }) {
  const [params, setParams] = useSearchParams();
  const [searchReset, setSearchReset] = useState(0);
  const queryClient = useQueryClient();
  const account = useAccount();
  const navigate = useNavigate();
  const { path, label } = buildScenarios[scenario];
  const gsa = scenario === "gsa";
  const setCreating = (open: boolean) => navigate({
    pathname: open ? `${path}/new` : path, search: params.toString(),
  }, { replace: !open });
  const scope = params.get("scope") === "all" ? "all" : "mine";
  const createdBy = scope === "all" ? params.get("createdBy") ?? "" : "";
  const search = params.get("q") ?? "";
  const status = parseBuildStatus(params.get("status"));
  const product = params.get("product") ?? "";
  const direction = params.get("direction") === "asc" ? "asc" : "desc";
  const requestedPage = Number(params.get("page"));
  const page = Number.isSafeInteger(requestedPage) && requestedPage > 0 ? requestedPage : 1;
  const choices = useQuery({
    queryKey: ["devbuild-capabilities", account.data?.email],
    queryFn: ({ signal }) => getBuildCapabilities(signal),
    enabled: !account.isPending,
  });
  const products = choices.isError ? [] : choices.data?.products ?? [];
  const labels = new Map(products.map(({ id, label }) => [id, label]));
  const productOptions = Array.from(labels, ([value, label]) => ({ value, label }));
  if (product && !labels.has(product)) productOptions.unshift({ value: product, label: product });

  const needsAccount = gsa || scenario === "refresh" || scope === "mine";
  const listKey = ["devbuilds", {
    scenario, scope, createdBy, search, status, product, direction, account: needsAccount ? account.data?.email : undefined,
  }] as const;
  const builds = useQuery({
    queryKey: [...listKey, page],
    queryFn: ({ signal }) => listBuilds(scenario, {
      page, pageSize, scope, createdBy: createdBy || undefined, q: search || undefined, status, product: product || undefined,
      sort: "createdAt", direction,
    }, signal),
    enabled: !needsAccount || account.isSuccess,
    refetchInterval: ({ state }) => state.data?.some((build) => isActiveBuild(build.status.status)) ? 10_000 : false,
  });
  const rows = builds.isError ? [] : builds.data ?? [];
  const accountRequired = needsAccount && account.isError;
  const cachedPages = queryClient.getQueriesData<DevBuild[]>({ queryKey: listKey });
  const lastKnownPage = cachedPages.reduce((last, [key, data]) => data?.length ? Math.max(last, Number(key[2])) : last, page);
  const knownEmptyNextPage = cachedPages.some(([key, data]) => key[2] === page + 1 && data?.length === 0);
  const canGoNext = rows.length === pageSize && !knownEmptyNextPage;

  function update(filters: Record<string, string>) {
    const next = new URLSearchParams(params);
    if (!Object.hasOwn(filters, "page")) next.delete("page");
    for (const [name, value] of Object.entries(filters)) {
      if (value) next.set(name, value);
      else next.delete(name);
    }
    if (next.toString() !== params.toString()) setParams(next);
  }

  function goToPage(next: number) {
    update({ page: next === 1 ? "" : String(next) });
  }

  function sort(next: Direction) {
    if (next !== direction) update({ direction: next === "asc" ? next : "" });
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    update({ q: String(form.get("q") ?? "").trim() });
  }

  function creatorFilter(creator: string) {
    return creator && (
      <button className="creator creator-filter" type="button" onClick={() => update({ scope: "all", createdBy: creator })}>
        {creator}
      </button>
    );
  }

  function openCreatedBuild(build: DevBuild) {
    void queryClient.invalidateQueries({ queryKey: ["devbuilds"] });
    navigate({ pathname: `${path}/${build.id}`, search: params.toString() },
      { replace: true, state: { createdBuildID: build.id } });
  }

  function buildLink(build: DevBuild) {
    return <Link to={{ pathname: `${path}/${build.id}`, search: params.toString() }} className="build-id">#{build.id}</Link>;
  }

  const filters = {
    product: <BuildFilter label="Product" value={product} options={productOptions} anyLabel="Any product" onChange={(value) => update({ product: value })} />,
    status: <BuildFilter label="Status" value={status ?? ""} options={statusOptions} anyLabel="Any status" onChange={(value) => update({ status: value })} />,
    creator: <BuildFilter label="Created by" value={createdBy} disabled={scope === "mine"} onChange={(value) => update({ createdBy: value })} />,
  };

  return (
    <>
      <div className="page-heading">
        <h1>{label}</h1>
        {gsa
          ? <Button component={Link} to="/gsa" variant="outlined">Browse GSA advisories</Button>
          : <Button variant="contained" startIcon={<AddRounded />} onClick={() => setCreating(true)}>New build</Button>}
      </div>
      <nav className="build-scenarios" aria-label="Build scenario">
        {Object.entries(buildScenarios).filter(([name]) => name !== "gsa" || gsaBuildsEnabled).map(([, { path: listPath, label: listLabel }]) => (
          <Link key={listPath} to={listPath} aria-current={listPath === path ? "page" : undefined}>{listLabel}</Link>
        ))}
      </nav>
      {creating && !gsa && (
        <CreateBuildDrawer key={scenario} scenario={scenario} products={products} onClose={() => setCreating(false)} onCreated={openCreatedBuild}
          optionsError={choices.error} retryOptions={() => void choices.refetch()} />
      )}
      <BuildSuccessRate rows={accountRequired || builds.isError ? undefined : builds.data} />
      <div className="build-toolbar">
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
        <form className="build-search" onSubmit={submit}>
          <TextField key={`${searchReset}:${search}`} defaultValue={search} name="q" type="search" placeholder="Build ID, Git ref, or creator" size="small" fullWidth
            slotProps={{
              htmlInput: { "aria-label": "Search builds" },
              input: { startAdornment: <InputAdornment position="start"><SearchRounded fontSize="small" /></InputAdornment> },
            }}
          />
          <Button type="submit" variant="outlined">Search</Button>
        </form>
      </div>
      <div className="build-list-controls">
        <div className="mobile-build-controls">
          <span>Product {filters.product}</span>
          <span>Status {filters.status}</span>
          {scope === "all" && <span>Created by {filters.creator}</span>}
          <TextField select label="Sort by created" value={direction} size="small" onChange={(event) => sort(event.target.value as Direction)}>
            <MenuItem value="desc">Newest first</MenuItem>
            <MenuItem value="asc">Oldest first</MenuItem>
          </TextField>
        </div>
        {(search || status || product || createdBy) && (
          <Button onClick={() => {
            setSearchReset(value => value + 1);
            update({ q: "", status: "", product: "", createdBy: "" });
          }}>Clear filters</Button>
        )}
      </div>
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
      {!accountRequired && (
        <section className="build-list" aria-label="Build results" aria-busy={builds.isPending}>
          <BuildTable rows={rows} label={label} direction={direction} onSort={sort} filters={filters} productLabels={labels}
            buildLink={buildLink} creatorLink={creatorFilter}
          />
          {builds.isPending && <LinearProgress aria-label="Loading builds" />}
          {builds.isError && <LoadError error={builds.error} retry={() => void builds.refetch()} />}
          {builds.isSuccess && (
            <>
              {rows.length ? (
                <ul className="mobile-cards">
                  {rows.map((build) => (
                    <li key={build.id}>
                      <div className="mobile-card-heading">{buildLink(build)}<BuildStatusChip status={build.status.status} /></div>
                      <code className="git-ref">{build.spec.gitRef}</code>
                      {gsa && build.spec.githubRepo && <code className="git-ref">{build.spec.githubRepo}</code>}
                      <div className="mobile-card-meta">
                        <span>{labels.get(build.spec.product) ?? build.spec.product}</span>
                        <code>{build.spec.platform ?? "—"}</code>
                        <time dateTime={build.meta.createdAt}>{formatTimestamp(build.meta.createdAt)}</time>
                      </div>
                      {creatorFilter(build.meta.createdBy)}
                    </li>
                  ))}
                </ul>
              ) : <p className="empty-state" role="status">No builds found.</p>}
              {(rows.length > 0 || page > 1) && (
                <div className="build-pagination">
                  {rows.length > 0 && <span>Showing {(page - 1) * pageSize + 1}–{(page - 1) * pageSize + rows.length}</span>}
                  <Pagination
                    aria-label="Build pages"
                    count={lastKnownPage}
                    page={page}
                    siblingCount={1}
                    size="small"
                    shape="rounded"
                    color="primary"
                    getItemAriaLabel={(type, number, selected) => type === "page"
                      ? `${selected ? "Current page" : "Go to page"} ${number}`
                      : type === "previous" ? "Previous page" : "Next page"}
                    onChange={(_, next) => goToPage(next)}
                    renderItem={(item) => item.type === "next"
                      ? <PaginationItem {...item} disabled={!canGoNext} onClick={() => goToPage(page + 1)} />
                      : <PaginationItem {...item} />}
                  />
                </div>
              )}
            </>
          )}
        </section>
      )}
    </>
  );
}
