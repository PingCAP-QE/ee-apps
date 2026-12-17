import { CssBaseline, ThemeProvider, createTheme } from "@mui/material";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { Portal } from "./app/router";
import { APIError } from "./shared/api/createClient";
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

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <ThemeProvider theme={theme}>
      <CssBaseline />
      <QueryClientProvider client={queryClient}>
        <BrowserRouter basename="/web">
          <Portal />
        </BrowserRouter>
      </QueryClientProvider>
    </ThemeProvider>
  </React.StrictMode>,
);
