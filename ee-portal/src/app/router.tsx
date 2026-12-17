import LayersOutlined from "@mui/icons-material/LayersOutlined";
import { Alert, Button, LinearProgress } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { Component, Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { Overview } from "../features/overview/Overview";
import { AccountMenu } from "../features/tibuild/account/AccountMenu";
import { useAccount } from "../features/tibuild/account/useAccount";
import { expireSession, useExpired } from "../shared/api/session";
import { modules } from "./navigation";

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
  const client = useQueryClient();
  useEffect(() => { if (expired) client.clear(); }, [expired, client]);
  if (expired) return (
    <main>
      <h1>Session expired</h1>
      <p>Sign in again and check your builds before resubmitting a request.</p>
      <Button variant="contained" onClick={() => location.reload()}>Sign in again</Button>
    </main>
  );
  return <Workspace />;
}

function Workspace() {
  const { pathname } = useLocation();
  const { data, refetch } = useAccount();
  const [checking, setChecking] = useState(false);
  const identity = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (!data?.email) return;
    if (identity.current && identity.current !== data.email) {
      // Restart outside React so that outstanding writes cannot populate a new user's cache.
      window.location.reload();
    }
    identity.current = data.email;
  }, [data?.email]);

  useEffect(() => {
    // Hide MUI portals as well as the page while checking an inactive tab.
    let generation = 0;
    const verify = async () => {
      const current = ++generation;
      setChecking(true);
      if (document.hidden) return;
      const result = await refetch();
      if (current !== generation) return;
      if (result.isError || (identity.current && result.data?.email !== identity.current)) {
        expireSession();
        return;
      }
      setChecking(false);
    };
    const restore = (event: PageTransitionEvent) => { if (event.persisted) void verify(); };
    document.addEventListener("visibilitychange", verify);
    window.addEventListener("pageshow", restore);
    return () => {
      generation++;
      document.removeEventListener("visibilitychange", verify);
      window.removeEventListener("pageshow", restore);
    };
  }, [refetch]);

  return (
    <>
      {checking && <LinearProgress className="session-check" aria-label="Checking account" />}
      <header className="app-header">
        <a href="#main-content" className="skip-link">Skip to content</a>
        <Link to="/" className="brand">
          <span className="brand-mark"><LayersOutlined fontSize="small" aria-hidden="true" /></span>
          EE Portal
        </Link>
        <nav aria-label="Main navigation">
          {modules.map(module => <NavLink className="app-nav-link" key={module.id} to={module.path}>{module.label}</NavLink>)}
        </nav>
        {!checking && <AccountMenu />}
      </header>
      <main id="main-content">
        <ModuleBoundary key={pathname}>
          <Suspense fallback={<LinearProgress />}>
            <Routes>
              <Route index element={<Overview />} />
              {modules.map(({ id, path, Page }) => <Route key={id} path={`${path}/:id?`} element={<Page />} />)}
              <Route path="*" element={<><h1>Page not found</h1><Link to="/">Go home</Link></>} />
            </Routes>
          </Suspense>
        </ModuleBoundary>
      </main>
    </>
  );
}
