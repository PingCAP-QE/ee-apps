import { deliveryEnabled } from "../../app/navigation";
import { InboxLink } from "../delivery/access";
import AddRounded from "@mui/icons-material/AddRounded";
import { Button, LinearProgress, Paper } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { useAccount } from "../tibuild/account/useAccount";
import { listBuilds } from "../tibuild/api/devbuild";
import { BuildStatusChip, LoadError } from "../tibuild/devbuild/BuildUI";
import { formatTimestamp, isActiveBuild } from "../tibuild/devbuild/display";

export function Overview() {
  const account = useAccount();
  const recent = useQuery({
    queryKey: ["devbuilds", "recent", account.data?.email],
    queryFn: ({ signal }) => listBuilds("dev", { scope: "mine", page: 1, pageSize: 5, sort: "createdAt", direction: "desc" }, signal),
    enabled: account.isSuccess,
    refetchInterval: ({ state }) => state.data?.some(row => isActiveBuild(row.status.status)) ? 10000 : false,
  });
  return (
    <section className="overview">
      <div className="page-heading">
        <h1>My builds</h1>
        <Button variant="contained" component={Link} to="/tibuild/new" startIcon={<AddRounded />}>New build</Button>
      </div>
      <Paper variant="outlined" className="recent">
        {account.isError ? <LoadError error={account.error} retry={() => void account.refetch()} />
          : recent.isError ? <LoadError error={recent.error} retry={() => void recent.refetch()} />
          : recent.isPending ? <LinearProgress aria-label="Loading builds" />
          : recent.data.length === 0 ? <p>No builds yet</p>
          : recent.data.map(row => (
            <Link key={row.id} to={`/tibuild/${row.id}`} className="recent-row">
              <strong>#{row.id} · {row.spec.product}</strong>
              <code>{row.spec.gitRef}</code>
              <time>{formatTimestamp(row.meta.createdAt)}</time>
              <BuildStatusChip status={row.status.status} />
            </Link>
          ))}
        <Button component={Link} to="/tibuild">Browse builds →</Button>
      </Paper>
      {deliveryEnabled && <InboxLink />}
    </section>
  );
}
