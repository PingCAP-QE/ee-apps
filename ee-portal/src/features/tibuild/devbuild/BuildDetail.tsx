import { deliveryEnabled } from "../../../app/navigation";
import { targets } from "../../delivery/api";
import ArrowBackRounded from "@mui/icons-material/ArrowBackRounded";
import { Alert, Button, Chip, LinearProgress } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { APIError } from "../api/client";
import { useAccount } from "../account/useAccount";
import { getBuild, type DevBuild } from "../api/devbuild";
import { BuildStatusChip, CopyValue, ExternalLink, LoadError, Status } from "./BuildUI";
import { buildScenarios, type BuildScenario } from "./buildScenarios";
import { externalURL, formatTimestamp, isActiveBuild, pipelineStatuses } from "./display";

export function BuildDetail({ buildID, scenario }: { buildID: string; scenario?: BuildScenario }) {
  const id = Number(buildID);
  const valid = /^\d+$/.test(buildID) && Number.isSafeInteger(id) && id > 0;
  const [params] = useSearchParams();
  const account = useAccount();
  const submitted = useLocation().state?.createdBuildID === id;
  const listParams = new URLSearchParams(params);
  listParams.delete("build");
  const query = useQuery({
    queryKey: ["devbuild", id, scenario, account.data?.email],
    queryFn: ({ signal }) => getBuild(id, signal, scenario),
    enabled: valid && account.isSuccess,
    refetchInterval: ({ state }) => {
      if (isActiveBuild(state.data?.status.status)) return state.error ? 30_000 : 5_000;
      return false;
    },
  });
  const build = query.isError || !account.isSuccess ? undefined : query.data;
  const gsa = build?.spec.scenario === "gsa";
  const { path, label } = buildScenarios[build?.spec.scenario ?? scenario ?? "dev"];
  const missing = !valid || (query.error instanceof APIError && query.error.status === 404);
  return (
    <>
      <Link to={{ pathname: path, search: listParams.toString() }} className="back-link">
        <ArrowBackRounded aria-hidden="true" fontSize="inherit" /> {label}
      </Link>
      <div className="page-heading">
        <div className="heading-with-status">
          <h1>{missing ? "Build not found" : `Build #${id}`}</h1>
          {gsa && <Chip label="GSA" size="small" variant="outlined" />}
          {build && !missing && <BuildStatusChip status={build.status.status} />}
        </div>
        {build && !missing && (
          <Button variant="outlined" disabled={query.isFetching} onClick={() => void query.refetch()}>Refresh</Button>
        )}
      </div>
      {submitted && build && <Alert severity="success" className="create-build-success">Build request submitted.</Alert>}
      {missing ? <p>The requested build could not be found.</p> : (
        <>
          {account.isError && <LoadError error={account.error} retry={() => void account.refetch()} />}
          {!account.isError && query.isPending && <LinearProgress aria-label="Loading build" />}
          {query.isError && <LoadError error={query.error} retry={() => void query.refetch()} />}
          {build && <BuildResults build={build} />}
        </>
      )}
    </>
  );
}

function BuildResults({ build }: { build: DevBuild }) {
  const { meta, spec, status } = build;
  const pipelines = status.tektonStatus?.pipelines ?? [];
  const pipelineLinks = [...new Set(status.pipelineViewURLs ?? [])]
    .filter((href) => externalURL(href));
  const images = status.buildReport?.images ?? [];
  const binaries = status.buildReport?.binaries ?? [];
  const commit = spec.gitHash || status.buildReport?.gitHash;
  const failed = status.status === "FAILURE" || status.status === "ERROR";

  return (
    <div className="build-detail">
      <div className="build-results">
        {(failed || status.errMsg) && <Alert severity={failed ? "error" : "warning"}>{status.errMsg || "The build failed. Open the pipeline run for details."}</Alert>}
        <section className="detail-panel" aria-labelledby="pipeline-heading">
          <h2 id="pipeline-heading">Pipeline runs</h2>
          {pipelines.length > 0 && (
            <ul className="detail-rows">
              {pipelines.map((pipeline) => (
                <li key={`${pipeline.namespace}/${pipeline.name}`}>
                  <div className="pipeline-row">
                    <code>{pipeline.name}</code>
                    <Status {...(pipelineStatuses[pipeline.status] ?? { label: pipeline.status, tone: "default" })} />
                  </div>
                  <div className="row-meta">
                    {pipeline.platform && <code>{pipeline.platform}</code>}
                    {pipeline.startAt && <time dateTime={pipeline.startAt}>{formatTimestamp(pipeline.startAt)}</time>}
                    <ExternalLink href={pipeline.url}>Open pipeline</ExternalLink>
                  </div>
                </li>
              ))}
            </ul>
          )}
          {!pipelines.some((pipeline) => externalURL(pipeline.url)) && pipelineLinks.map((url, index) => (
            <ExternalLink key={url} href={url}>Open pipeline{pipelineLinks.length > 1 ? ` ${index + 1}` : ""}</ExternalLink>
          ))}
          {!pipelines.length && !pipelineLinks.length && (
            <p className="muted">{isActiveBuild(status.status) ? "Waiting for pipeline runs." : "No pipeline runs reported."}</p>
          )}
        </section>
        <section className="detail-panel" aria-labelledby="artifacts-heading">
          <h2 id="artifacts-heading">Artifacts</h2>
          {images.length > 0 && (
            <>
              <h3>Container images</h3>
              <ul className="detail-rows">
                {images.map((image, index) => (
                  <li key={`${image.platform}/${image.url}/${index}`}>
                    <span className="muted">{image.platform}</span>
                    <CopyValue value={image.url} label="image reference" />
                    {image.internalURL && <CopyValue value={image.internalURL} label="internal image reference" />}
                    <ExternalLink href={image.syncURL} hint="Sync image to cloud registry for testing">[🧪] Sync image</ExternalLink>
                  </li>
                ))}
              </ul>
            </>
          )}
          {binaries.length > 0 && (
            <>
              <h3>Binary downloads</h3>
              {deliveryEnabled && targets(build).length > 0 &&
                <Button component={Link} to={"/delivery/new?buildId="+build.id}>Request delivery</Button>}
              <ul className="detail-rows">
                {binaries.map((binary, index) => (
                  <li key={`${binary.platform}/${binary.url}/${index}`}>
                    <div className="pipeline-row">
                      <span>{binary.ociFile?.file || binary.component || "Binary artifact"}</span>
                      <code>{binary.platform}</code>
                    </div>
                    <div className="row-meta">
                      {binary.ociFile?.tag && <code>{binary.ociFile.tag}</code>}
                      <ExternalLink href={binary.url}>Download for employees</ExternalLink>
                      <ExternalLink href={binary.sha256URL}>SHA256</ExternalLink>
                      <ExternalLink href={binary.approvalURL}>Request customer download</ExternalLink>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          )}
          {!images.length && !binaries.length && (
            <p className="muted">{isActiveBuild(status.status) ? "Artifacts will appear when available." : "No artifacts available."}</p>
          )}
        </section>
      </div>
      <aside className="detail-panel" aria-labelledby="input-heading">
        <h2 id="input-heading">Build input</h2>
        <dl>
          <dt>Product</dt><dd>{spec.product}</dd>
          {spec.githubRepo && <><dt>Repository</dt><dd><code>{spec.githubRepo}</code></dd></>}
          <dt>Git ref</dt><dd><code>{spec.gitRef}</code></dd>
          {commit && <><dt>Commit</dt><dd><CopyValue value={commit} label="commit SHA" /></dd></>}
          <dt>Edition</dt><dd>{spec.edition}</dd>
          <dt>Platform</dt><dd><code>{spec.platform ?? "—"}</code></dd>
          {spec.version && <><dt>Requested version</dt><dd><code>{spec.version}</code></dd></>}
          {status.buildReport?.printedVersion && <><dt>Artifact version</dt><dd><code>{status.buildReport.printedVersion}</code></dd></>}
          <dt>Created by</dt><dd>{meta.createdBy}</dd>
          <dt>Created</dt><dd><time dateTime={meta.createdAt}>{formatTimestamp(meta.createdAt)}</time></dd>
          <dt>Updated</dt><dd><time dateTime={meta.updatedAt}>{formatTimestamp(meta.updatedAt)}</time></dd>
        </dl>
      </aside>
    </div>
  );
}
