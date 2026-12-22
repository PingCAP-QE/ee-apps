import LayersOutlined from "@mui/icons-material/LayersOutlined";
import { Alert, Button, Dialog, DialogContent, LinearProgress } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { Component, Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { sharedDelivery } from "../features/delivery/api";
import { Overview } from "../features/overview/Overview";
import { AccountMenu, PortalLogout } from "../features/tibuild/account/AccountMenu";
import { useAccount } from "../features/tibuild/account/useAccount";
import { expireSession, useExpired } from "../shared/api/session";
import { gsaEnabled, GsaLink, isGsaSnapshotPath } from "../features/gsa/access";
import { githubEnabled, GitHubLink } from "../features/github/access";
import { gsaBuildsEnabled } from "../features/tibuild/devbuild/buildScenarios";
import { deliveryEnabled, DeliveryPage, GitHubPage, GsaBuildAdvisories, GsaPage, modules } from "./navigation";

class ModuleBoundary extends Component<{ children: ReactNode }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? (
      <Alert severity="error" action={<Button onClick={() => location.reload()}>Reload</Button>}>
        This page could not be loaded. Reload to get the latest version.
      </Alert>
    ) : this.props.children;
  }
}

export function Portal() {
  const expired = useExpired();
  const { pathname } = useLocation();
  const client = useQueryClient();
  useEffect(() => { if (expired) client.clear(); }, [expired, client]);
  if (expired && githubEnabled && /^\/github(?:\/|$)/.test(pathname)) {
    return <main><h1>Check your GitHub policy account</h1>
      <Button onClick={() => location.reload()}>Sign in again</Button><PortalLogout />
    </main>;
  }
  if (expired && (gsaEnabled || gsaBuildsEnabled) && /^\/gsa(?:\/|$)/.test(pathname)) {
    return <main><h1>Check your GSA account</h1>
      <Button onClick={() => location.reload()}>Sign in again</Button><PortalLogout />
    </main>;
  }
  if (expired && sharedDelivery && /^\/delivery(?:\/|$)/.test(pathname)) {
    return <main><h1>Check your Delivery Approval account</h1>
      <p>Your session expired or the account changed. Check the current request before trying again.</p>
      <Button onClick={() => location.reload()}>Sign in again</Button><PortalLogout />
    </main>;
  }
  return expired ? <Reconnect /> : <Workspace />;
}

function Reconnect() {
  const [connecting, setConnecting] = useState(false);
  useEffect(() => {
    if (!connecting) return;
    // Independent sessions can still require a separate login. Only retry a read.
    const controller = new AbortController();
    const check = async () => {
      if (document.hidden) return;
      try {
        const response = await fetch("/tibuild/api/v2/me", {
          redirect: "manual", cache: "no-store", signal: controller.signal,
        });
        if (response.ok && (await response.json()).email && !controller.signal.aborted) location.reload();
      } catch { /* Keep the manual sign-in actions available. */ }
    };
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    return () => {
      controller.abort();
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
    };
  }, [connecting]);
  return (
    <main>
      <h1>Connect your TiBuild account</h1>
      <p>Sign in again to refresh this page. If TiBuild still needs a separate login,
        sign in to TiBuild in a new tab. Once your account details appear, close that tab
        and return here. Check your builds before resubmitting a request.</p>
      <p>Signing out of a shared session signs you out of both EE Portal and TiBuild.</p>
      <Button variant="contained" href="/tibuild/api/v2/me" target="_blank" rel="noopener noreferrer"
        onClick={() => setConnecting(true)}>Sign in to TiBuild</Button>
      <Button onClick={() => location.reload()}>Sign in again</Button>
      <PortalLogout />
    </main>
  );
}

function Workspace() {
  const { pathname } = useLocation();
  const github = githubEnabled && /^\/github(?:\/|$)/.test(pathname);
  const gsa = isGsaSnapshotPath(pathname);
  const { data, refetch } = useAccount();
  const [checking, setChecking] = useState(false);
  const [failed, setFailed] = useState(false);
  const identity = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (!data?.email) return;
    if (identity.current && identity.current !== data.email) {
      // Restart outside React so that outstanding writes cannot populate a new user's cache.
      if (sharedDelivery && /^\/delivery(?:\/|$)/.test(pathname)) expireSession();
      else window.location.reload();
    }
    identity.current = data.email;
  }, [data?.email, pathname]);

  const retry = useRef<() => void>(() => {});
  useEffect(() => {
    // Hide MUI portals as well as the page while checking an inactive tab.
    let generation = 0;
    const verify = async () => {
      const current = ++generation;
      setChecking(true);
      if (document.hidden) return;
      setFailed(false);
      const portal = await fetch("/web", {method: "HEAD", redirect: "manual", cache: "no-store"}).catch(() => null);
      if (current !== generation) return;
      if (!portal || portal.status >= 500) {
        setFailed(true);
        return;
      }
      if (!portal.ok) {
        expireSession();
        return;
      }
      const result = await refetch();
      if (current !== generation) return;
      if (result.isError && (gsa || github)) {
        // A denied reader may indicate an account switch. Drop every module cache.
        expireSession();
        return;
      }
      if (result.isError) {
        setFailed(true);
        return;
      }
      if (identity.current && result.data?.email !== identity.current) {
        expireSession();
        return;
      }
      setChecking(false);
    };
    retry.current = verify;
    const restore = (event: PageTransitionEvent) => { if (event.persisted) void verify(); };
    document.addEventListener("visibilitychange", verify);
    window.addEventListener("pageshow", restore);
    return () => {
      generation++;
      document.removeEventListener("visibilitychange", verify);
      window.removeEventListener("pageshow", restore);
    };
  }, [refetch, gsa, github]);

  return (
    <>
      <Dialog open={failed} aria-label="Account unavailable">
        <DialogContent>
          <p>Cannot verify your account right now. Your work is hidden until we can verify it.</p>
          <Button onClick={() => retry.current()}>Retry account</Button>
          <PortalLogout />
        </DialogContent>
      </Dialog>
      {checking && <LinearProgress className="session-check" aria-label="Checking account" />}
      <header className="app-header">
        <a href="#main-content" className="skip-link">Skip to content</a>
        <Link to="/" className="brand">
          <span className="brand-mark"><LayersOutlined fontSize="small" aria-hidden="true" /></span>
          EE Portal
        </Link>
        <nav aria-label="Main navigation">
          {modules.map(module => <NavLink className="app-nav-link" key={module.id} to={module.path}>{module.label}</NavLink>)}
          {deliveryEnabled && <NavLink className="app-nav-link delivery-link" to="/delivery">Delivery</NavLink>}
          {gsaBuildsEnabled
            ? <NavLink className="app-nav-link gsa-link" to="/gsa">GSA</NavLink>
            : gsaEnabled && <GsaLink />}
          {githubEnabled && <GitHubLink />}
        </nav>
        {!checking && <AccountMenu />}
      </header>
      <main id="main-content">
        <ModuleBoundary key={pathname}>
          <Suspense fallback={<LinearProgress />}>
            <Routes>
              <Route index element={<Overview />} />
              {modules.map(({ id, path, Page }) => <Route key={id} path={`${path}/*`} element={<Page />} />)}
              {deliveryEnabled && <Route path="/delivery/*" element={<DeliveryPage />} />}
              {githubEnabled && <Route path="/github/:tab?" element={checking ? null : <GitHubPage />} />}
              {gsaBuildsEnabled && <Route path="/gsa" element={checking ? null : <GsaBuildAdvisories />} />}
              {gsaEnabled && <Route path={gsaBuildsEnabled ? "/gsa/:id" : "/gsa/:id?"} element={checking ? null : <GsaPage />} />}
              <Route path="*" element={<><h1>Page not found</h1><Link to="/">Go home</Link></>} />
            </Routes>
          </Suspense>
        </ModuleBoundary>
      </main>
    </>
  );
}
