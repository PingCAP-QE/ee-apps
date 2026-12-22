import { Button, LinearProgress, Paper } from "@mui/material";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useAccount } from "../tibuild/account/useAccount";
import { getBuildCapabilities, type DevBuild } from "../tibuild/api/devbuild";
import { getGSABuildSources, type GSABuildSelection } from "../tibuild/api/gsa";
import { LoadError } from "../tibuild/devbuild/BuildUI";
import { CreateBuildDrawer } from "../tibuild/devbuild/CreateBuildDrawer";
import { editionRepositories, gsaEditions } from "../tibuild/devbuild/createBuildForm";
import { gsaEnabled, readerOptions } from "./access";
import "./gsa.css";

function SnapshotLink() {
  const reader = useQuery(readerOptions);
  return reader.isSuccess ? <Button component={Link} to="/gsa/snapshots">Controller snapshots</Button> : null;
}

export default function BuildAdvisories() {
  const account = useAccount();
  const client = useQueryClient();
  const navigate = useNavigate();
  const [selection, setSelection] = useState<GSABuildSelection>();
  const choices = useQuery({
    queryKey: ["devbuild-capabilities", account.data?.email],
    queryFn: ({ signal }) => getBuildCapabilities(signal),
    enabled: account.isSuccess,
  });
  const products = choices.data?.products ?? [];
  const upstreams = [...new Set(products.flatMap((product) =>
    product.editions.flatMap((edition) => editionRepositories(product, edition).map((repo) => repo.toLowerCase()))))];
  const catalog = useQuery({
    queryKey: ["gsa-build-sources", account.data?.email, upstreams],
    queryFn: ({ signal }) => getGSABuildSources(upstreams, signal),
    enabled: account.isSuccess && choices.isSuccess && upstreams.length > 0,
    retry: false,
    gcTime: 0,
  });

  function openCreatedBuild(build: DevBuild) {
    client.setQueryData(["devbuild", build.id], build);
    void client.invalidateQueries({ queryKey: ["devbuilds"] });
    navigate(`/tibuild/${build.id}`, { replace: true, state: { createdBuildID: build.id } });
  }

  return <section className="gsa">
    <div className="page-heading">
      <h1>GSA advisories</h1>
      <div>
        {gsaEnabled && <SnapshotLink />}
        <Button component={Link} to="/tibuild/gsa">GSA builds</Button>
      </div>
    </div>
    {account.isError ? <LoadError error={account.error} retry={() => void account.refetch()} />
      : choices.isError ? <LoadError error={choices.error} retry={() => void choices.refetch()} />
      : catalog.isError ? <LoadError error={catalog.error} retry={() => void catalog.refetch()} />
      : account.isPending || choices.isPending || (upstreams.length > 0 && catalog.isPending)
        ? <LinearProgress aria-label="Loading buildable advisories" />
        : !catalog.data?.length ? <Paper variant="outlined">No advisories with open pull requests in your build scope.</Paper>
        : <Paper variant="outlined" className="gsa-list">
          {catalog.data.map((source) => <div className="gsa-row gsa-build-row" key={source.repository} role="group" aria-label={source.advisoryId}>
            <div>
              <strong>{source.advisoryId}</strong>
              <small>{source.repository}</small>
            </div>
            <div className="gsa-status">
              {source.pullNumbers.map((pullNumber) => (
                <Button key={pullNumber} size="small" variant="outlined"
                  onClick={() => setSelection({ source, pullNumber })}>Build PR #{pullNumber}</Button>
              ))}
            </div>
          </div>)}
        </Paper>}
    {selection && account.isSuccess && choices.isSuccess && !catalog.isError && (
      <CreateBuildDrawer selection={selection}
        products={products.filter((product) => gsaEditions(product, selection.source.upstream).length > 0)}
        optionsError={choices.error} retryOptions={() => void choices.refetch()}
        onClose={() => setSelection(undefined)} onCreated={openCreatedBuild} />
    )}
  </section>;
}
