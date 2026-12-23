import { Alert, Button, Chip, LinearProgress, Paper, Stack, TextField } from "@mui/material";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, Navigate, Route, Routes, useParams } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { formatTimestamp } from "../tibuild/devbuild/display";
import { Access } from "./access";
import { detail, fetchRequestPage, write, type Account, type Delivery } from "./api";
import { formatLifetime } from "./lifetime";
import { NewRequest } from "./NewRequest";
import "./delivery.css";

export default function DeliveryPage() {
  return (
    <section className="delivery">
      <div className="page-heading">
        <h1>Delivery</h1>
      </div>
      <Access>
        {(me) => (
          <>
            <div className="delivery-nav">
              <Button component={Link} to="/delivery/requests">
                My requests
              </Button>
              {me.approver && (
                <Button component={Link} to="/delivery/pending">
                  Pending approval
                </Button>
              )}
              <Button component={Link} variant="contained" to="/delivery/new">
                New request
              </Button>
            </div>
            <Routes>
              <Route index element={<Navigate replace to="requests" />} />
              <Route path="requests" element={<Queue me={me} />} />
              <Route
                path="pending"
                element={
                  me.approver ? (
                    <Queue me={me} pending />
                  ) : (
                    <Alert severity="warning">Approver access required.</Alert>
                  )
                }
              />
              <Route path="approvals" element={<Navigate replace to="/delivery/pending" />} />
              <Route path="requests/:id" element={<RequestDetail me={me} />} />
              <Route path="new" element={<NewRequest me={me} />} />
              <Route path="*" element={<h2>Page not found</h2>} />
            </Routes>
          </>
        )}
      </Access>
    </section>
  );
}

function Status({ value }: { value: string }) {
  const color = ["failed", "rejected"].includes(value)
    ? "error"
    : ["approved", "delivered"].includes(value)
      ? "success"
      : "default";
  return <Chip size="small" color={color} label={value.charAt(0).toUpperCase() + value.slice(1)} />;
}

function Queue({ me, pending = false }: { me: Account; pending?: boolean }) {
  const query = useInfiniteQuery({
    queryKey: ["delivery", me.email, "list", pending],
    queryFn: ({ signal, pageParam }) => fetchRequestPage(me.email, pending, signal, pageParam),
    initialPageParam: "",
    getNextPageParam: (page) => page.nextCursor,
    gcTime: 0,
    retry: false,
  });
  const rows = query.data?.pages.flatMap((page) => page.rows) ?? [];
  const accessLost = query.error instanceof APIError && [401, 403].includes(query.error.status);
  const nextPageFailed = query.isFetchNextPageError && !accessLost;
  return (
    <Paper variant="outlined" className="delivery-panel">
      <div className="delivery-line">
        <h2>{pending ? "Awaiting your decision" : "My requests"}</h2>
        <Button disabled={query.isFetching} onClick={() => void query.refetch()}>
          Refresh
        </Button>
      </div>
      {query.isPending ? (
        <LinearProgress aria-label="Loading delivery requests" />
      ) : query.isError && !nextPageFailed ? (
        <Alert severity="error">{query.error.message}</Alert>
      ) : (
        <>
          {!rows.length && <p>No requests to show.</p>}
          {rows.map((row) => (
            <Link className="delivery-row" key={row.id} to={"/delivery/requests/" + encodeURIComponent(row.id)}>
              <div>
                <strong>
                  {row.files[0]?.filename}
                  {row.files.length > 1 && " +" + (row.files.length - 1)}
                </strong>
                <div className="muted">
                  {row.requester} · {formatTimestamp(row.createdAt)}
                </div>
              </div>
              <div>
                Approval <Status value={row.status} />
              </div>
              <div>
                Delivery <Status value={row.deliveryStatus} />
              </div>
            </Link>
          ))}
          {nextPageFailed && <Alert severity="warning">Could not load more requests.</Alert>}
          {query.hasNextPage && (
            <div>
              <Button disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
                {nextPageFailed ? "Retry loading more requests" : "Load more requests"}
              </Button>
            </div>
          )}
        </>
      )}
    </Paper>
  );
}

const actions = { approve: "Confirm approval", reject: "Confirm rejection", revoke: "Confirm revocation" };
type Action = keyof typeof actions;

function RequestDetail({ me }: { me: Account }) {
  const id = useParams().id!;
  const client = useQueryClient();
  const [confirmation, setConfirmation] = useState<{ action: Action; status: string }>();
  const cancel = () => {
    setConfirmation(undefined);
    setNote("");
  };
  const [note, setNote] = useState("");
  const [result, setResult] = useState("");
  const query = useQuery({
    queryKey: ["delivery", me.email, "detail", id],
    queryFn: ({ signal }) => detail(me.email, id, signal),
    enabled: /^[a-zA-Z0-9-]+$/.test(id),
    gcTime: 0,
    retry: false,
    refetchInterval: ({ state }) =>
      !state.error &&
      state.data?.status === "approved" &&
      ["pending", "delivering"].includes(state.data.deliveryStatus)
        ? 10000
        : false,
  });
  const decision = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: ({ request, action }: { request: Delivery; action: Action }) => {
      if (request.id !== id || (request.status !== "pending" && request.status !== "approved"))
        throw new Error("Request changed.");
      return write(
        me.email,
        "/" + encodeURIComponent(id) + "/" + action,
        action === "revoke" ? { expectedStatus: request.status } : { expectedStatus: "pending", note },
      );
    },
    onSettled: async (_, error) => {
      cancel();
      if (error instanceof APIError && error.status === 0) {
        setResult(error.message);
        return;
      }
      setResult(
        !error
          ? "Decision recorded."
          : error instanceof APIError && error.status === 409
            ? "This request changed. Review the latest decision below."
            : "Could not confirm the result. Check the current status before trying again.",
      );
      await client.invalidateQueries({ queryKey: ["delivery", me.email] });
    },
  });
  if (!query.isEnabled) return <Alert severity="warning">Invalid request ID.</Alert>;
  if (query.isError)
    return (
      <Alert severity="error" action={<Button onClick={() => void query.refetch()}>Retry</Button>}>
        {query.error.message}
      </Alert>
    );
  if (query.isPending) return <LinearProgress />;
  const row = query.data;
  const choice = confirmation?.status === row.status ? confirmation.action : undefined;
  const choose = (action: Action) => {
    setNote("");
    setConfirmation({ action, status: row.status });
  };
  const permitted = choice === "revoke" ? row.canRevoke : row.canDecide;
  return (
    <Paper variant="outlined" className="delivery-panel">
      <div className="delivery-line">
        <h2>Request details</h2>
        <Button disabled={query.isFetching || decision.isPending} onClick={() => void query.refetch()}>
          Refresh
        </Button>
      </div>
      <code>{row.id}</code>
      {row.cleanupPending && (
        <Alert severity="warning">Link revocation is pending. Links may still work. Refresh to check again.</Alert>
      )}
      {result && <Alert severity={decision.isSuccess ? "success" : "warning"}>{result}</Alert>}
      <div className="delivery-line">
        <div>
          Approval <Status value={row.status} />
        </div>
        <div>
          Delivery <Status value={row.deliveryStatus} />
        </div>
      </div>
      <dl>
        <dt>Requested by</dt>
        <dd>
          {row.requester} · {formatTimestamp(row.createdAt)}
        </dd>
        <dt>Purpose</dt>
        <dd>{row.purpose}</dd>
        <dt>Note</dt>
        <dd>{row.note || "—"}</dd>
        <dt>Lifetime</dt>
        <dd>
          {formatLifetime(row.ttlSeconds)} · Expires {formatTimestamp(row.expiresAt)}
        </dd>
        {row.approver && (
          <>
            <dt>Approver</dt>
            <dd>
              {row.approver} · {row.decisionNote || "No comment"}
            </dd>
          </>
        )}
      </dl>
      <h3>Files ({row.files.length})</h3>
      {row.files.map((file, i) => (
        <div className="delivery-target" key={i}>
          <strong>{file.filename}</strong>
          <code>
            {file.repository}:{file.tag}
          </code>
          {file.digest && (
            <code>
              {file.digest} · {file.size} bytes
            </code>
          )}
        </div>
      ))}
      {row.deliveryStatus === "failed" && (
        <Alert severity="error">Delivery failed. Contact the delivery team with the request ID.</Alert>
      )}
      {choice && permitted ? (
        <Stack spacing={2}>
          <Alert severity="warning">
            {choice === "revoke"
              ? "Withdraw access to all files in this request?"
              : choice === "approve"
                ? "Approve customer delivery of all files listed above?"
                : "Reject this request?"}
          </Alert>
          {choice !== "revoke" && (
            <TextField
              label="Decision note"
              value={note}
              slotProps={{ htmlInput: { maxLength: 1024 } }}
              onChange={(e) => setNote(e.target.value)}
            />
          )}
          <div>
            <Button
              variant="contained"
              disabled={decision.isPending || query.isFetching}
              onClick={() => decision.mutate({ request: row, action: choice })}
            >
              {actions[choice]}
            </Button>
            <Button disabled={decision.isPending} onClick={cancel}>
              Cancel
            </Button>
          </div>
        </Stack>
      ) : (
        <div>
          {row.canDecide && (
            <>
              <Button variant="contained" onClick={() => choose("approve")}>
                Approve
              </Button>
              <Button color="error" onClick={() => choose("reject")}>
                Reject
              </Button>
            </>
          )}
          {row.canRevoke && (
            <Button color="error" onClick={() => choose("revoke")}>
              Revoke
            </Button>
          )}
        </div>
      )}
    </Paper>
  );
}
