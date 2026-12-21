import { Alert, Button, LinearProgress } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { Link, useMatch } from "react-router-dom";
import { APIError } from "../../shared/api/createClient";
import { useAccount } from "../tibuild/account/useAccount";
import { approvalChanged, account, sharedDelivery, sharedAccountKey, type Account } from "./api";

export function useApprovalAccount() {
  const build = useAccount();
  const shared = !!useMatch("/delivery/*") && sharedDelivery;
  const profile = useQuery({
    queryKey: shared ? sharedAccountKey : ["approval-account", build.data?.email],
    queryFn: ({ signal }) => account(signal),
    enabled: shared || build.isSuccess,
    retry: false,
    gcTime: 0,
  });
  return { build, profile };
}

export function Access({ children }: { children: (me: Account) => ReactNode }) {
  const { build, profile } = useApprovalAccount();
  const [lost, setLost] = useState(false);
  const [away, setAway] = useState(document.hidden);
  const refresh = profile.refetch;
  useEffect(() => {
    let generation = 0;
    const check = async () => {
      const id = ++generation;
      setAway(true);
      if (document.hidden) return;
      await refresh();
      if (generation === id) {
        setLost(false);
        setAway(false);
      }
    };
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) void check();
    };
    const changed = () => {
      setLost(true);
      void check();
    };
    approvalChanged.addEventListener("change", changed);
    document.addEventListener("visibilitychange", check);
    window.addEventListener("pageshow", restore);
    return () => {
      generation++;
      approvalChanged.removeEventListener("change", changed);
      document.removeEventListener("visibilitychange", check);
      window.removeEventListener("pageshow", restore);
    };
  }, [refresh]);
  if (!sharedDelivery && build.isError)
    return <Alert severity="error">Unable to verify your workspace account.</Alert>;
  if (profile.isPending || lost) return <LinearProgress aria-label="Checking approval account" />;
  if (profile.isError)
    return (
      <Alert severity="info">
        {profile.error instanceof APIError && profile.error.status === 401 ? (
          <Button href="/dl/grants/login" target="_blank" rel="noreferrer">
            Sign in to Delivery Approval
          </Button>
        ) : (
          "Delivery Approval is unavailable."
        )}
        <Button onClick={() => void refresh()}>Check again</Button>
      </Alert>
    );
  if (!profile.data.email || profile.data.email !== build.data?.email)
    return (
      <Alert severity="warning">
        Delivery Approval is using a different account.
        <Button href="/dl/grants/logout">Sign out of Delivery Approval</Button>
      </Alert>
    );
  return (
    <>
      {away && <LinearProgress aria-label="Checking approval account" />}
      <div key={profile.data.email} hidden={away} inert={away}>
        {children(profile.data)}
      </div>
    </>
  );
}

export function InboxLink() {
  const { build, profile } = useApprovalAccount();
  return profile.isSuccess && profile.data.approver && profile.data.email === build.data?.email ? (
    <Button component={Link} to="/delivery/pending">
      Review pending requests
    </Button>
  ) : null;
}
