import ContentCopyRounded from "@mui/icons-material/ContentCopyRounded";
import OpenInNewRounded from "@mui/icons-material/OpenInNewRounded";
import { Alert, Button, Chip, IconButton, Link, Tooltip } from "@mui/material";
import { type ReactNode, useState } from "react";
import { APIError } from "../api/client";
import type { BuildStatus } from "../api/devbuild";
import { buildStatuses, externalURL, parseBuildStatus } from "./display";

const statusColors = {
  default: { light: { color: "#536259", bgcolor: "#edf1ed" }, dark: { color: "#afbfb4", bgcolor: "#29362e" } },
  info: { light: { color: "#23568c", bgcolor: "#eaf2fb" }, dark: { color: "#b5d5ff", bgcolor: "#223850" } },
  success: { light: { color: "#22603f", bgcolor: "#e9f4ec" }, dark: { color: "#ace1c1", bgcolor: "#243c30" } },
  error: { light: { color: "#a22f39", bgcolor: "#fbecef" }, dark: { color: "#ffc0c4", bgcolor: "#4b2930" } },
  warning: { light: { color: "#715416", bgcolor: "#f8f0de" }, dark: { color: "#f9d98e", bgcolor: "#47391e" } },
};

export function Status({ label, tone }: { label: string; tone: keyof typeof statusColors }) {
  const { light, dark } = statusColors[tone];
  return (
    <Chip
      size="small"
      label={label}
      icon={<span className="status-dot" />}
      sx={(theme) => ({ ...light, ...theme.applyStyles("dark", dark) })}
    />
  );
}

export function BuildStatusChip({ status }: { status: BuildStatus }) {
  const known = parseBuildStatus(status);
  return <Status {...(known ? buildStatuses[known] : { label: status || "Unknown", tone: "default" })} />;
}

export function ExternalLink({ href, hint, children }: { href?: string; hint?: string; children: ReactNode }) {
  const safeURL = externalURL(href);
  if (!safeURL) return null;
  const link = (
    <Link href={safeURL} target="_blank" rel="noreferrer" className="external-link">
      {children}<OpenInNewRounded aria-hidden="true" fontSize="inherit" />
    </Link>
  );
  return hint ? <Tooltip title={hint} describeChild>{link}</Tooltip> : link;
}

export function CopyValue({ value, label, display }: { value: string; label: string; display?: ReactNode }) {
  const [result, setResult] = useState<"copied" | "failed">();
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setResult("copied");
    } catch {
      setResult("failed");
    }
  }
  return (
    <span className="copy-value">
      <code title={display ? value : undefined}>{result === "failed" ? value : display ?? value}</code>
      <IconButton size="small" aria-label={`Copy ${label}`} onClick={copy}><ContentCopyRounded fontSize="inherit" /></IconButton>
      <span role="status">{result === "copied" ? "Copied" : result === "failed" && "Select the value to copy it."}</span>
    </span>
  );
}

export function LoadError({ error, retry }: { error: Error; retry: () => void }) {
  const sessionRequired = error instanceof APIError && error.status === 401;
  let message = error instanceof APIError ? error.message : "Could not load build data.";
  if (sessionRequired) message = "Your session has expired. Reload the page to sign in again.";
  if (error instanceof APIError && error.status === 403) message = "You don’t have access to build data.";
  return (
    <Alert severity="error" action={sessionRequired
      ? <Button color="inherit" onClick={() => window.location.reload()}>Reload</Button>
      : <Button color="inherit" onClick={retry}>Retry</Button>}>
      {message}
    </Alert>
  );
}
