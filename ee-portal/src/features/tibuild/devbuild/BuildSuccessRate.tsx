import CheckCircleOutlineRounded from "@mui/icons-material/CheckCircleOutlineRounded";
import InfoOutlined from "@mui/icons-material/InfoOutlined";
import { IconButton, Tooltip } from "@mui/material";
import type { DevBuild } from "../api/devbuild";
import { countBuildOutcomes } from "./display";

const formatRate = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

export function BuildSuccessRate({ rows }: { rows: DevBuild[] | undefined }) {
  const { succeeded, completed } = countBuildOutcomes(rows ?? []);
  const label = "Current page success rate";
  const help = "Succeeded builds divided by succeeded, failed, and errored builds on this page. Queued, running, and aborted builds are excluded.";
  return (
    <section className="build-summary" aria-label={label}>
      <CheckCircleOutlineRounded aria-hidden="true" />
      <div>
        <div className="summary-label">
          <h2>{label}</h2>
          <Tooltip title={help} describeChild>
            <IconButton size="small" color="inherit" aria-label="How success rate is calculated"><InfoOutlined fontSize="inherit" /></IconButton>
          </Tooltip>
        </div>
        <div className="summary-value">
          <strong>{completed ? formatRate.format(succeeded / completed) : "—"}</strong>
          {rows && <span>{completed ? `${succeeded} of ${completed} completed` : "No completed builds"}</span>}
        </div>
      </div>
    </section>
  );
}
