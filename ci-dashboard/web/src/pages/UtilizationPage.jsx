import { useEffect, useRef, useState } from "react";

import { EmptyState, ErrorState, LoadingState, PageIntro, Panel, StatCard } from "../components/charts";
import MachineUtilizationReport from "../components/MachineUtilizationReport";
import { formatSampleDuration, useApiData } from "../lib/api";
import { awsMonitoringLink } from "../lib/awsMonitoring";
import { tencentMonitoringLink } from "../lib/tencentMonitoring";

const REASONS = {
  disabled: "Utilization is disabled. An operator must opt in with CI_DASHBOARD_UTILIZATION_ENABLED=true after collection readiness checks.",
  missing_schema: "V3 utilization tables are not installed. Existing dashboard pages are unaffected.",
  database_unavailable: "The utilization database is unavailable. No measurements are assumed to be zero.",
  unconfigured: "V3 utilization collection is not configured. No measurements are available yet.",
  pod_collection_disabled: "Pod collection is not enabled and no retained workload statistics are available.",
  query_too_large: "More than 10,000 workload label-set rows match. Narrow the dates or label filter; no partial aggregation is shown.",
  report_too_large: "Too many machines for this report. Narrow the dates; partial fleet averages are not shown.",
  invalid_data: "Stored measurements are invalid. No partial aggregation is shown.",
};

export function utilizationPercent(value, fraction = false, digits = 1) {
  return value == null ? "N/A" : `${(Number(value) * (fraction ? 100 : 1)).toFixed(digits)}%`;
}

function numeric(value) {
  return value == null ? "N/A" : Number(value).toLocaleString("en-US", { maximumFractionDigits: 1 });
}

export function isUtilizationReady(status) {
  const data = status.data;
  return data?.version === 3 && Boolean(data.available && data.configured && data.machine_report_window && data.machine_window);
}

function getWorkloadWindow(dates, bounds) {
  if (!dates.start_date || !dates.end_date || !bounds) return null;
  const start_date = dates.start_date < bounds.start_date ? bounds.start_date : dates.start_date;
  const end_date = dates.end_date > bounds.end_date ? bounds.end_date : dates.end_date;
  return start_date <= end_date ? { start_date, end_date } : null;
}

function useScopedPage(scope) {
  const key = JSON.stringify(scope);
  const [state, setState] = useState({ key, page: 1 });
  if (state.key !== key) setState({ key, page: 1 });
  return [state.key === key ? state.page : 1, (page) => setState({ key, page })];
}

export function UtilizationDetailFilters({ filters, onFilterChange, status }) {
  const isAws = status.data.vendor === "aws";
  const isAzure = status.data.vendor === "azure";
  const labels = status.data.label_keys || [];
  const workloadWindow = !isAws && !isAzure && getWorkloadWindow(filters, status.data.workload_window);
  function bind(key) {
    return { value: filters[key], onChange: (event) => onFilterChange(key, event.target.value) };
  }
  return (
    <details className="filter-bar__note utilization-report__detail-filters">
      <summary>Detail table filters</summary>
      <div className="filter-grid">
        <Field label="Machine ID"><input {...bind("machine_id")} maxLength={512} placeholder="All machines" /></Field>
        <Field label="Region"><input {...bind("region")} maxLength={512} placeholder="All regions" /></Field>
        {!isAws && !isAzure && <Field label="Cluster ID"><input {...bind("cluster_id")} maxLength={512} placeholder="All clusters" /></Field>}
        <Field label="Machine class"><select {...bind("resource_class")}>
          <option value="">All classes</option>
          {isAws ? <option value="ec2">EC2</option> : isAzure ? <>
            <option value="azure_vm">Azure VM</option><option value="azure_vmss">Azure VMSS instance</option>
          </> : <>
            <option value="cvm">CVM</option><option value="tke_native">TKE native node</option>
          </>}
        </select></Field>
      </div>
      {workloadWindow && <div className="filter-grid filter-grid--advanced">
        <Field label="Label key"><select {...bind("label_key")}>
          <option value="">No label filter</option>{labels.map((key) => <option key={key} value={key}>{key}</option>)}
        </select></Field>
        <Field label="Label value"><input {...bind("label_value")} disabled={!filters.label_key} maxLength={512} placeholder="Exact label value" /></Field>
        <Field label="Group by label"><select {...bind("group_by")}>
          <option value="">All matched workloads</option>{labels.map((key) => <option key={key} value={key}>{key}</option>)}
        </select></Field>
      </div>}
    </details>
  );
}

export default function UtilizationPage({ account, status, filters }) {
  const ready = isUtilizationReady(status);
  const isAws = (status.data?.vendor || account.vendor) === "aws";
  const isAzure = (status.data?.vendor || account.vendor) === "azure";
  const podEnabled = status.data?.pod_collection_enabled;
  const podStopped = status.data?.pod_collection_stopped;
  const workloadDraining = status.data?.workload_draining;
  const workloadHistory = status.data?.workload_history_available;
  const workloadReady = ready && !isAws && !isAzure && Boolean(podEnabled || workloadDraining || workloadHistory);
  const { account_id, start_date, end_date, machine_id, region, cluster_id, resource_class, label_key, label_value, group_by } = filters;
  const dates = { start_date, end_date };
  const hasDates = Boolean(start_date && end_date);
  const workloadWindow = workloadReady ? getWorkloadWindow(dates, status.data.workload_window) : null;
  const machineScope = { kind: "machine", ...dates, account_id, machine_id, region, cluster_id, resource_class };
  const workloadScope = {
    kind: "workload", ...workloadWindow, account_id, group_by,
    ...(label_key && label_value ? { label_key, label_value } : {}),
  };
  const [machineSort, setMachineSort] = useState(null);
  const [workloadPage, setWorkloadPage] = useScopedPage(workloadScope);
  const workloadParams = { ...workloadScope, page: workloadPage, page_size: 50 };
  const workload = useApiData("/api/v1/utilization/daily", workloadParams, workloadReady && Boolean(workloadWindow));
  const workloadLoading = workload.loading || workload.responseKey !== JSON.stringify(workloadParams);

  return (
    <div className="page-stack">
      <PageIntro eyebrow="Resource Utilization" title={`${account.label} · ${account_id}`}
        description={isAzure ? "Beijing dates. Billing candidates, not a complete inventory of running machines. CPU uses native daily statistics; memory uses the Azure available-memory complement, not Linux used memory. Billed compute duration is approximate; unknown duration is N/A, not uptime or monitoring coverage. Billing and collection can lag."
          : isAws ? "Beijing dates. EC2 CPU only: CloudWatch daily mean and maximum. Billing and collection can lag. Memory is not collected; missing CPU measurements are N/A, not zero."
          : "Beijing dates. Machine-day facts are retained for one year; workload label statistics are retained for the current and previous Beijing week. Missing measurements are not zero."} />
      {ready && hasDates && <MachineUtilizationReport dates={dates} accountId={account_id} isAws={isAws} isAzure={isAzure} reasons={REASONS} />}
      <Panel title={isAws || isAzure ? "Observation status" : "Collection status"} loading={status.loading} error={status.error}>
        {!ready ? <EmptyState message={REASONS[status.data?.reason] || "Utilization is not ready."} /> : <>
          <p>Latest saved machine observation (Beijing date): {status.data.latest_machine_usage_date ?? "None saved"}. This is not a measure of data completeness.</p>
          {isAzure && <>
            <p>Retained billing candidate machine-days: {numeric(status.data.candidate_machine_days)} · Both metrics saved: {numeric(status.data.complete_machine_days)} · One metric missing: {numeric(status.data.partial_machine_days)} · Both metrics missing: {numeric(status.data.missing_machine_days)}.</p>
            <p>These counts cover {status.data.machine_window.start_date} – {status.data.machine_window.end_date}; metric completion does not establish billing completeness.</p>
            <p>Unsettled metric tasks: pending {numeric(status.data.task_backlog?.pending)}, running {numeric(status.data.task_backlog?.running)}, retry {numeric(status.data.task_backlog?.retry)}.</p>
          </>}
          {!isAws && !isAzure && <>
            <p>Collection: {status.data.collection_enabled ? "enabled" : "disabled"} · Maintenance: {status.data.maintenance_stale ? "stale / missing" : "current"} · Health: {status.data.healthy ? "healthy" : "unhealthy"}</p>
            {!status.data.healthy && <p>Health checks: {status.data.health_reasons?.join(", ") || "unavailable"}</p>}
            {status.data.paused && <p role="status">Collection paused: {(status.data.pause_reasons || []).join(", ") || "reason unavailable"}</p>}
            <p>Pod collection: {podEnabled ? "enabled" : podStopped ? "stopped" : "not enabled"}
              {workloadDraining ? " · Still settling confirmed workload windows" : !podEnabled && workloadHistory && " · Workload results are retained history"}
            </p>
            {podEnabled && <p>Active Pod contexts: {numeric(status.data.active_contexts)}</p>}
            <p>Task backlog: {podEnabled || workloadDraining ? "machines and Pods" : "machines only"} · pending {numeric(status.data.task_backlog?.pending)}, running {numeric(status.data.task_backlog?.running)}, retry {numeric(status.data.task_backlog?.retry)}</p>
          </>}
        </>}
      </Panel>
      {ready && hasDates && (
        <Panel title="Machine daily detail" subtitle={isAzure ? "Billing candidates. Native daily means and peaks; missing metrics and unknown billed compute duration are N/A. No low-utilization or Focus rule is defined for Azure." : `${isAws
          ? "Low CPU: unrounded daily Max CPU below 1%."
          : "Low CPU & Memory: unrounded daily CPU mean and peak both below 1%, and memory mean and peak both below 10%."} Missing required metrics are not flagged. A flag is not proof of idle time.`}>
          <MachineDailyDetail key={JSON.stringify(machineScope)} scope={machineScope} isAws={isAws} isAzure={isAzure}
            sort={machineSort} onSort={setMachineSort} />
        </Panel>
      )}
      {workloadReady && (
        <Panel title="Workload business labels" subtitle="Filter any approved business label and optionally group by one label across the selected dates. Mean utilization divides total usage by total requests for Pod minutes with observations and positive requests.">
          <p>Coverage is matched Pod minutes divided by expected Pod minutes. Missing labels appear as an unlabelled group. These statistics do not measure machine utilization or allocate costs.</p>
          {!workloadWindow ? <EmptyState message="The selected dates do not overlap retained workload history." /> : <>
          <p>Workload dates within retention: {workloadWindow.start_date} – {workloadWindow.end_date}.</p>
          <Panel title="Workload CPU / memory" loading={workloadLoading} error={workloadLoading ? null : workload.error}>
            {workload.data?.partial && <p role="status">Partial data: some workload windows in these dates are not settled. Coverage shown is for settled windows only.</p>}
            <Measurements data={workload.data} empty="No retained workload statistics for these dates and labels.">
              <div className="table-scroll"><table className="data-table data-table--compact" aria-label="Workload utilization">
                <thead><tr><th>Dates / business group</th><th>CPU</th><th>Memory</th></tr></thead>
                <tbody>{(workload.data?.items || []).map((item) => <tr key={JSON.stringify(item.group_value)}>
                  <td>{workload.data.start_date} – {workload.data.end_date}<br />{workload.data.group_by ? `${workload.data.group_by}: ${item.group_value ?? "(unlabelled)"}` : "All matched workloads"}</td>
                  <td><WorkloadMetric value={item.metrics?.cpu} /></td><td><WorkloadMetric value={item.metrics?.memory} /></td>
                </tr>)}</tbody>
              </table></div>
            </Measurements>
            <Pagination page={workloadPage} hasMore={workload.data?.has_more} onChange={setWorkloadPage} />
          </Panel>
          </>}
        </Panel>
      )}
    </div>
  );
}

function Field({ label, children }) {
  return <label className="filter-field"><span>{label}</span>{children}</label>;
}

function MachineDailyDetail({ scope, isAws, isAzure, sort, onSort }) {
  const [previous, setPrevious] = useState(null);
  const [selected, setSelected] = useState(null);
  const [focusOnly, setFocusOnly] = useState(false);
  const [scopeSummary, setScopeSummary] = useState(null);
  const page = (previous?.page ?? 0) + 1;
  const params = { ...scope, ...sort, ...(!isAzure && { focus_only: focusOnly }), page, page_size: 50,
    ...(page === 1 && !isAzure && { include_review_summary: true }) };
  const machine = useApiData("/api/v1/utilization/daily", params);
  const loading = machine.loading || machine.responseKey !== JSON.stringify(params);
  const error = loading ? null : machine.error;
  const current = loading ? null : machine.data;
  // Keep completed pages while the next request is pending. Only the matching response may append.
  const data = previous && current && current.available !== false
    ? { ...previous.data, ...current, items: [...previous.data.items, ...current.items] }
    : current || previous?.data;
  const refreshing = loading && page === 1 && (sort || scopeSummary);
  const summaryData = {
    start_date: data?.start_date ?? scopeSummary?.start_date,
    end_date: data?.end_date ?? scopeSummary?.end_date,
    review_summary: data?.review_summary || scopeSummary?.review_summary,
    interval_summary: data?.interval_summary || scopeSummary?.interval_summary,
  };

  function changeSort(field) {
    setScopeSummary(summaryData);
    setPrevious(null);
    onSort({ sort_by: field, sort_direction: sort?.sort_by === field && sort.sort_direction === "desc" ? "asc" : "desc" });
  }

  function changeFocus() {
    setScopeSummary(summaryData);
    setPrevious(null);
    setSelected(null);
    setFocusOnly(!focusOnly);
  }

  return (
    <Panel title={isAws ? "EC2 CPU" : "Machine CPU / memory"} loading={loading && page === 1 && !refreshing} error={page === 1 && error}>
      {summaryData?.review_summary && <ReviewSummary summary={summaryData.review_summary} isAws={isAws} />}
      <MachineIntervalSummary data={summaryData} isAws={isAws} isAzure={isAzure} />
      {!isAzure && <><button type="button" className="ghost-button ghost-button--compact" aria-label="Focus only" aria-pressed={focusOnly} onClick={changeFocus}>Focus only: {focusOnly ? "on" : "off"}</button>
      <p>{isAws ? "Duration > 2 hours and Max CPU < 1%." : "Duration > 2 hours, Max CPU < 1%, and Max Memory < 10%."}</p></>}
      <Measurements data={data} pending={refreshing} empty={focusOnly ? "No machines match the focus rule for these dates and filters." : "No machine facts for these dates and filters."}>
        <div className="table-scroll"><table className="data-table data-table--compact" aria-label="Machine utilization" aria-busy={loading}>
          <thead><tr>
            <th>Beijing date</th><th>Machine identity</th><th>Class</th>
            <th title={isAzure ? "Billed compute duration (approximate); unknown is N/A, not uptime or monitoring coverage" : isAws ? "Billed runtime estimate in whole minutes when available, not CloudWatch measurement coverage" : "Recorded minutes: billed for daily imports or sampled for legacy data. Not full monitoring coverage."}>Duration</th>
            <SortableCpuHeader field="cpu_avg" sort={sort} onSort={changeSort} label="Average CPU"
              title={isAzure ? "Azure native daily CPU mean" : isAws ? "CloudWatch daily CPU mean" : "Daily CPU mean (source-provided or calculated over observed minutes)"} />
            <SortableCpuHeader field="cpu_peak" sort={sort} onSort={changeSort} label="Max CPU"
              title={isAws ? "CloudWatch daily CPU maximum" : "Recorded daily CPU peak"} />
            <th title={isAzure ? "100 minus Azure Available Memory Percentage daily average" : undefined}>Average Memory</th><th title={isAzure ? "100 minus Azure Available Memory Percentage daily minimum" : isAws ? "Memory is not collected" : "Recorded daily memory peak"}>Max Memory</th>
          </tr></thead>
          <tbody>{(data?.items || []).map((item) => {
            const { cpu, memory } = item.metrics || {};
            const cpuMinutes = cpu?.sample_minutes ?? null;
            const memoryMinutes = memory?.sample_minutes ?? null;
            return <tr key={`${item.usage_date}:${item.region}:${item.cluster_id}:${item.machine_id}`}>
              <td>{item.usage_date}</td><td>
                {isAzure ? <span>{item.machine_id}</span> : <button type="button" className="utilization-machine-id" aria-haspopup="dialog"
                  aria-label={`View metadata for ${item.machine_id} on ${item.usage_date}`}
                  onClick={(event) => { event.currentTarget.focus(); setSelected(item); }}>{item.machine_id}</button>}
                <br />{item.region}{!isAws && !isAzure && <>
                <br />{item.cluster_id || "No cluster (CVM)"}
                {item.review_candidate && <><br /><ReviewBadge /></>}
              </>}</td>
              <td>{item.resource_class}</td>
              <td>{isAws || cpuMinutes === memoryMinutes ? formatSampleDuration(cpuMinutes)
                : <>CPU: {formatSampleDuration(cpuMinutes)}<br />Memory: {formatSampleDuration(memoryMinutes)}</>}</td>
              <td className="weekly-cost__number">{utilizationPercent(cpu?.avg)}</td>
              <td className="weekly-cost__number">
                {utilizationPercent(cpu?.peak)}
                {isAws && item.review_candidate && <><br /><ReviewBadge isAws /></>}
              </td>
              <td>{utilizationPercent(memory?.avg)}</td><td>{utilizationPercent(memory?.peak)}</td>
            </tr>;
          })}</tbody>
        </table></div>
      </Measurements>
      {refreshing && <LoadingState />}
      {page > 1 && error && <ErrorState error={error} />}
      {data?.has_more && data.available !== false && page < 1000 && !error && (
        <button type="button" className="donut-card__action" disabled={loading} onClick={() => setPrevious({ page, data })}>
          {loading ? "Loading…" : "Load more"}
        </button>
      )}
      {selected && <MachineMetadataDialog item={selected} accountId={scope.account_id} isAws={isAws}
        onClose={() => setSelected(null)} />}
    </Panel>
  );
}

const METADATA_REASONS = {
  disabled: "Utilization is disabled.",
  database_unavailable: "The utilization database is unavailable.",
  unconfigured: "Utilization collection is not configured for this account.",
  missing_schema: "The required utilization or billing tables are missing.",
  machine_not_found: "No matching machine was found for this date and identity.",
  ambiguous_machine: "More than one machine matched the billing identity.",
  metadata_too_large: "The billing metadata is too large to display.",
};

function MachineMetadataDialog({ item, accountId, isAws, onClose }) {
  const { usage_date, region, cluster_id, machine_id } = item;
  const dialogRef = useRef(null);
  const [copyState, setCopyState] = useState(null);
  const monitor = isAws ? awsMonitoringLink(item) : tencentMonitoringLink(item);
  const { data, loading, error } = useApiData("/api/v1/utilization/machine-metadata", {
    account_id: accountId, usage_date, region, cluster_id, machine_id,
  });
  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  async function copyNodeId() {
    setCopyState(null);
    try {
      await navigator.clipboard.writeText(machine_id);
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
  }

  return <dialog ref={dialogRef} className="modal-card utilization-machine-dialog" aria-label="Machine metadata" onClose={onClose}>
    <header className="modal-card__header">
      <div><h3>Machine metadata</h3><p>{machine_id}</p></div>
      <form method="dialog"><button type="submit" className="ghost-button ghost-button--compact">Close</button></form>
    </header>
    <div className="modal-card__body">
      <p>Account {accountId} · {usage_date} Beijing · {item.resource_class} · {region}{cluster_id && ` · ${cluster_id}`}</p>
      <p>CPU: <MachineMetric value={item.metrics?.cpu} /></p>
      {!isAws && <p>Memory: <MachineMetric value={item.metrics?.memory} /></p>}
      <section aria-label={isAws ? "AWS monitoring" : "Tencent monitoring"}>
        {monitor ? <>
          <a href={monitor.href} target="_blank" rel="noopener noreferrer"
            onClick={monitor.kind === "tke_native" ? copyNodeId : undefined}
            onAuxClick={monitor.kind === "tke_native" ? (event) => { if (event.button === 1) copyNodeId(); } : undefined}>
            {monitor.kind === "tke_native" ? "Copy node ID and open TKE monitoring" : "View this day's monitoring"}
          </a>
          <p>Use {isAws ? "AWS" : "Tencent Cloud"} account {accountId}.</p>
          {isAws && <p>The selected Beijing day is passed as a UTC time range to CloudWatch.</p>}
          {monitor.kind === "tke_native" && <>
            <p>Paste the node ID into the node-list search, press Enter, select the matching row, then click Monitor.
              Choose {usage_date} (Beijing) manually. Nodes no longer in the list cannot be selected here.</p>
            <div role="status">{copyState === "copied" ? "Node ID copied." : ""}</div>
            <div role="alert">{copyState === "failed" ? `Could not copy the node ID. Copy ${machine_id} manually.` : ""}</div>
          </>}
        </> : <p>Monitoring link unavailable for this machine identity or region.</p>}
      </section>
      {loading ? <p role="status">Loading machine metadata…</p>
        : error ? <p role="alert">Could not load machine metadata: {error}</p>
        : !data?.available ? <p role="status">Machine metadata unavailable. {METADATA_REASONS[data?.reason]}</p>
        : <>
          <p><strong>Name:</strong> {data.name || "Not recorded"}</p>
          <h4>{data.source === "aws_billing" ? "AWS billing tags" : "Tencent billing tags"}</h4>
          <p>Billing tags may be incomplete and are not Kubernetes Node labels.</p>
          {data.tags?.length ? <dl>{data.tags.map(({ key, values }) => <div key={key} className="utilization-machine-tag">
            <dt>{key}</dt><dd>{values.map((value) => <div key={value}>{value || "(empty)"}</div>)}</dd>
          </div>)}</dl> : <p>No billing tags recorded.</p>}
        </>}
    </div>
  </dialog>;
}

function ReviewBadge({ isAws }) {
  return <span className="status-pill status-pill--low-cpu" title={isAws
    ? "Unrounded daily Max CPU is below 1%."
    : "Unrounded daily CPU mean and peak are below 1%, and memory mean and peak are below 10%."}>
    {isAws ? "Low CPU" : "Low CPU & Memory"}
  </span>;
}

function ReviewSummary({ summary, isAws }) {
  const { machines, machine_days, selected_days, avg_machines_per_day, total_machines,
    total_machine_days, assessable_machine_days, recorded_days, avg_total_machines_per_day, daily_counts } = summary;
  const assessable = assessable_machine_days > 0;
  return <section aria-label="Machine review summary">
    <div className="stats-grid">
      <StatCard label="Machines to review" value={`${assessable ? numeric(machines) : "N/A"} / ${numeric(total_machines)}`}
        detail={`${assessable ? numeric(machine_days) : "N/A"} flagged machine-days · distinct machines counted once per account, region, cluster and machine identity`} />
      <StatCard label="Average flagged machines per day" value={`${assessable ? numeric(avg_machines_per_day) : "N/A"} / ${numeric(avg_total_machines_per_day)}`}
        detail="Flagged / total machines per day, averaged over the same recorded dates" />
    </div>
    <p>{numeric(assessable_machine_days)} of {numeric(total_machine_days)} recorded machine-days had {isAws ? "Max CPU" : "paired CPU and memory measurements"}.
      {!assessable && " No observations with all required metrics; flagged counts are N/A."}</p>
    <p>{numeric(recorded_days)} of {numeric(selected_days)} selected Beijing days had stored rows. Unrecorded dates are not zero machines or proof that no machines were running.</p>
    <details className="filter-bar__note">
      <summary>Daily flagged / total machines</summary>
      <div className="table-scroll"><table className="data-table data-table--compact" aria-label="Daily machine review counts">
        <thead><tr><th>Beijing date</th><th>Flagged / total machines</th></tr></thead>
        <tbody>{(daily_counts || []).map((day) => <tr key={day.usage_date}>
          <td>{day.usage_date}</td><td>{day.assessable_machines > 0 ? numeric(day.flagged_machines) : "N/A"} / {numeric(day.total_machines)}</td>
        </tr>)}</tbody>
      </table></div>
    </details>
  </section>;
}

function SortableCpuHeader({ field, sort, onSort, label, title }) {
  const direction = sort?.sort_by === field ? sort.sort_direction : null;
  return (
    <th scope="col" className="weekly-cost__number weekly-cost__sortable-header" title={title}
      aria-sort={direction === "desc" ? "descending" : direction === "asc" ? "ascending" : undefined}>
      <button type="button" className="weekly-cost__sort-button" aria-pressed={Boolean(direction)}
        aria-label={`Sort ${label} ${direction === "desc" ? "ascending" : "descending"}`} onClick={() => onSort(field)}>
        <span>{label}</span>
        <span className="weekly-cost__sort-indicator" aria-hidden="true">{direction === "desc" ? "↓" : direction === "asc" ? "↑" : "↕"}</span>
      </button>
    </th>
  );
}

function MachineIntervalSummary({ data, isAws, isAzure }) {
  const summary = data?.interval_summary;
  if (!summary) return null;
  if (summary.reason === "ambiguous_machine") {
    return <p>More than one physical machine matches. Narrow by {isAws ? "region" : "region, cluster ID, or class"} to see an interval summary.</p>;
  }
  if (summary.reason) return <p>Interval summary unavailable: stored measurements are invalid.</p>;
  const usesNativeDaily = !isAws && Object.values(summary.metrics ?? {}).some((metric) => metric.valid_days != null);
  return <section aria-label="Machine interval summary">
    <h4>Machine interval summary</h4>
    <p>{summary.machine_id} · {summary.region}{!isAws && !isAzure && ` · ${summary.cluster_id || "No cluster (CVM)"}`}</p>
    <p>{data.start_date} – {data.end_date} Beijing · {isAzure
      ? "Each metric mean weights its observed days equally; peak is the largest daily peak. Billed compute duration is approximate and N/A if any selected day is unrecorded or has unknown duration. Unrecorded days are not proof of no runtime."
      : isAws
      ? `Observed CPU days: ${numeric(summary.metrics?.cpu?.observed_days)}. CPU mean weights each observed day equally; peak is the largest daily maximum.`
      : `Days with facts: ${summary.days_with_facts}. ${usesNativeDaily
        ? "The interval mean weights each observed day equally per metric. Interval peak and duration are N/A."
        : "Interval means weight daily values by billed minutes or, for older minute data, observed minutes."}`}</p>
    {[["CPU", "cpu"], ["Memory", "memory"]].map(([label, key]) => <p key={key}>
      {label}: <MachineMetric value={summary.metrics?.[key]} digits={2} />
      {(usesNativeDaily || isAzure) && ` · Observed days: ${numeric(summary.metrics?.[key]?.valid_days ?? summary.metrics?.[key]?.observed_days)}`}
    </p>)}
  </section>;
}

function Measurements({ data, empty, children, pending = false }) {
  if (data?.available === false) return <EmptyState message={REASONS[data.reason] || "Measurements unavailable."} />;
  if (!pending && !data?.items?.length) return <EmptyState message={`${empty} Missing measurements are not 0%.`} />;
  return children;
}

function Pagination({ page, hasMore, onChange }) {
  return <div className="panel__actions"><button disabled={page <= 1} onClick={() => onChange(page - 1)}>Previous</button><span>Page {page}</span><button disabled={!hasMore || page >= 1000} onClick={() => onChange(page + 1)}>Next</button></div>;
}

function MachineMetric({ value, digits = 1 }) {
  return <>Mean {utilizationPercent(value?.avg, false, digits)} · Peak {utilizationPercent(value?.peak, false, digits)} · Duration: {formatSampleDuration(value?.sample_minutes)}</>;
}

function WorkloadMetric({ value }) {
  return <>Mean {utilizationPercent(value?.avg)} · Coverage {utilizationPercent(value?.coverage, true)}</>;
}
