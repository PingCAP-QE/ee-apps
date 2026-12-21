import LayersOutlined from "@mui/icons-material/LayersOutlined";
import { createTheme, CssBaseline, ThemeProvider } from "@mui/material";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, Link, Route, Routes, useSearchParams } from "react-router-dom";
import { AccountMenu } from "./account/AccountMenu";
import { APIError } from "./api/client";
import { accessiblePortalTarget } from "./portal";
import { mountPath } from "./base";
import { BuildDetail } from "./devbuild/BuildDetail";
import { BuildList } from "./devbuild/BuildList";
import "./styles.css";

const theme = createTheme({
  colorSchemes: {
    light: {
      palette: {
        primary: { main: "#176048" },
        background: { default: "#f4f7f5", paper: "#ffffff" },
        text: { primary: "#15251d", secondary: "#506258" },
        divider: "#dce5df",
      },
    },
    dark: {
      palette: {
        primary: { main: "#87d8b1", contrastText: "#12261c" },
        background: { default: "#121916", paper: "#1a231f" },
        text: { primary: "#e0eae3", secondary: "#9fada5" },
        divider: "#34423a",
      },
    },
  },
  cssVariables: true,
  shape: { borderRadius: 8 },
  typography: {
    fontFamily: 'Geist, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif',
    button: { fontWeight: 600, textTransform: "none" },
  },
  components: {
    MuiButton: { defaultProps: { disableElevation: true } },
    MuiChip: { styleOverrides: { root: { borderRadius: 5, fontWeight: 600 } } },
  },
});

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (failures, error) => failures < 1 && (!(error instanceof APIError) || error.status >= 500),
    },
  },
});

function DevBuildPage() {
  const [params] = useSearchParams();
  const build = params.get("build");
  return build === null ? <BuildList /> : <BuildDetail buildID={build} />;
}

void accessiblePortalTarget(new URL(window.location.href), import.meta.env.VITE_EE_PORTAL_REDIRECT)
  .then(target => {
    if (target) window.location.replace(target);
    else renderLegacy();
  });

function renderLegacy() {
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <QueryClientProvider client={queryClient}>
          <BrowserRouter basename={mountPath}>
            <header className="app-header">
              <a href="#main-content" className="skip-link">Skip to content</a>
              <Link to="/web" className="brand">
                <span className="brand-mark"><LayersOutlined fontSize="small" aria-hidden="true" /></span>
                TiBuild
              </Link>
              <nav aria-label="Main navigation"><Link className="app-nav-link" to="/web">DevBuilds</Link></nav>
              <AccountMenu />
            </header>
            <main id="main-content">
              <Routes>
                <Route path="web" element={<DevBuildPage />} />
                <Route path="*" element={<><h1>Page not found</h1><Link to="/web">Development builds</Link></>} />
              </Routes>
            </main>
          </BrowserRouter>
        </QueryClientProvider>
      </ThemeProvider>
    </React.StrictMode>,
  );
}
