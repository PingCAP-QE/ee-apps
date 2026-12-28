import { Fragment, useEffect, useId, useRef, useState } from "react";

import {
  filterSyncRows, mergeSyncRows, SYNC_MODULE_LABELS, SYNC_MODULES, SYNC_SOURCES,
  SYNC_STATUSES, syncDate, syncDuration, syncTime, useDataSyncSections,
} from "../lib/dataSync";
import "./dataSync.css";

const SECTION_LABELS = { catalog: "Catalog", execution: "Execution", progress: "Data progress" };
const REASONS = {
  DeadlineExceeded: "Run timed out", BackoffLimitExceeded: "Retry limit reached",
  PodFailurePolicy: "Stopped by pod failure policy", FailedIndexes: "Some indexed tasks failed",
  MaxFailedIndexesExceeded: "Failed task limit exceeded", SuccessPolicy: "Success criteria met",
  CompletionsReached: "Run completed",
};
const latestScheduled = (step) => step.runs?.find((run) => run.source === "scheduled");
const latestSuccess = (step) => step.runs?.find((run) => run.status === "success");
const stepLabel = (step, index) => step.label || `Sync step ${index + 1}`;
const statusLabel = (row) => row.steps.length > 1 && row.status === "failed" ? "Step failed"
  : row.steps.length > 1 && row.status === "success" ? "Latest scheduled run of each step succeeded" : SYNC_STATUSES[row.status].label;
const stepStatus = (row, step) => row.executionUnavailable ? "unknown" : step.paused ? "paused"
  : SYNC_STATUSES[step.status] ? step.status : "unknown";
const runLabel = (run) => `${run.status === "success" ? "Succeeded" : run.status === "failed" ? "Failed" : SYNC_STATUSES[run.status]?.label || "Unknown"} · ${SYNC_SOURCES[run.source] || "Unknown source"}`;

function Badge({ status = "unknown", children }) {
  const value = SYNC_STATUSES[status] || SYNC_STATUSES.unknown;
  return <span className={`ds-badge ds-${status}`}><span aria-hidden="true">{value.icon}</span>{children || value.label}</span>;
}

function RunHistory({ step, index }) {
  const [selected, setSelected] = useState(null);
  const [position, setPosition] = useState({ left: 10, top: 10 });
  const id = useId();
  function showRun(index, event) {
    const rect = event?.currentTarget?.getBoundingClientRect?.();
    if (rect) setPosition({ left: Math.max(10, Math.min(rect.left - 18, globalThis.innerWidth - 295)), top: Math.max(10, rect.top - 220) });
    setSelected(index);
  }
  useEffect(() => {
    if (selected === null || typeof window === "undefined") return undefined;
    const hide = () => setSelected(null);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => { window.removeEventListener("scroll", hide, true); window.removeEventListener("resize", hide); };
  }, [selected]);
  const runs = (step.runs || []).slice(0, 14);
  return <div className="ds-history">
    <div className="ds-history-track" role="group" aria-label={`${stepLabel(step, index)} recent runs, oldest to newest; gaps do not indicate failure`}>
      {Array.from({ length: 14 - runs.length }, (_, gap) => <span key={`gap-${gap}`} className="ds-run-gap" aria-hidden="true" />)}
      {runs.map((run, runIndex) => ({ run, runIndex })).reverse().map(({ run, runIndex }) => <button
        key={`${run.name}-${runIndex}`} type="button" className={`ds-run ds-${run.status}`} data-source={run.source}
        aria-label={`${stepLabel(step, index)} · ${runLabel(run)} · Scheduled ${syncTime(run.scheduledAt, true)} · Started ${syncTime(run.startedAt, true)} · Finished ${syncTime(run.finishedAt, true)} · Duration ${syncDuration(run)}`}
        aria-describedby={selected === runIndex ? id : undefined}
        onMouseEnter={(event) => showRun(runIndex, event)} onMouseLeave={() => setSelected(null)}
        onFocus={(event) => showRun(runIndex, event)} onBlur={() => setSelected(null)} onClick={(event) => showRun(runIndex, event)}
        onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); setSelected(null); } }}
      >{run.source !== "scheduled" && <span className="ds-run-source" aria-hidden="true">{run.source === "manual" ? "M" : "?"}</span>}</button>)}
    </div>
    <span className="ds-subline ds-history-note">{runs.length ? `${runs.length} recent ${runs.length === 1 ? "run" : "runs"} · Limited history` : "No run history available"}</span>
    {selected !== null && runs[selected] && <div className="ds-run-popover" role="tooltip" id={id} style={position}>
      <strong>{runLabel(runs[selected])}</strong><br />Scheduled {syncTime(runs[selected].scheduledAt, true)}<br />
      Started {syncTime(runs[selected].startedAt, true)}<br />Finished {syncTime(runs[selected].finishedAt, true)}<br />Duration {syncDuration(runs[selected])}
      {runs[selected].reason && <><br />{REASONS[runs[selected].reason] || "Reason unverified"}</>}
    </div>}
  </div>;
}

function ScheduledResult({ row }) {
  if (row.status === "excluded") return <><Badge status="excluded" /><span className="ds-subline">Excluded from overdue checks</span></>;
  return <>
    {(row.steps.length !== 1 || row.executionUnavailable) && <><Badge status={row.status}>{statusLabel(row)}</Badge>
      {row.steps.length > 1 && <span className="ds-subline">Step results, not an end-to-end result</span>}</>}
    {row.steps.map((step, index) => {
      const success = latestSuccess(step);
      const scheduled = latestScheduled(step);
      const status = stepStatus(row, step);
      return <div className="ds-step-status" key={step.name}>
        {row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
        <Badge status={status}>{status === "success" ? "Last scheduled run succeeded" : status === "unknown" ? "Scheduled status unknown" : undefined}</Badge>
        {step.active && status !== "running" && <span className="ds-subline ds-active">Another run is active</span>}
        <span className="ds-subline">{step.paused ? "Paused; no overdue check" : `Last scheduled run ${syncTime(scheduled?.scheduledAt)}`}</span>
        <span className={`ds-subline ${success?.source === "manual" ? "ds-manual-note" : ""}`}>
          {success ? `Last success ${syncTime(success.finishedAt)} · ${SYNC_SOURCES[success.source] || "Unknown source"}` : "No successful runs in recent history"}
        </span>
      </div>;
    })}
  </>;
}

function DataSyncDetail({ row, sections, onClose }) {
  const dialogRef = useRef(null);
  useEffect(() => { dialogRef.current?.showModal?.(); }, []);
  return <dialog className="ds-dialog" ref={dialogRef} aria-labelledby="ds-detail-title" onClose={onClose}
    onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="ds-drawer">
      <header className="ds-drawer-header"><div><span className="ds-eyebrow">Sync target details · Read-only</span><h2 id="ds-detail-title">{row.name}</h2></div>
        <button className="ds-button" type="button" onClick={onClose} aria-label="Close details">×</button></header>
      <div className="ds-drawer-body">
        <section><h3>Sync target <Badge status={row.status}>{statusLabel(row)}</Badge></h3><dl className="ds-detail-grid">
          <dt>Module</dt><dd>{SYNC_MODULE_LABELS[row.module]}</dd><dt>Purpose</dt><dd>{row.purpose || "—"}</dd>
          <dt>Vendor</dt><dd>{row.vendor || "—"}</dd><dt>Full account ID</dt><dd><code>{row.accountId || "—"}</code></dd>
        </dl></section>
        <section><h3>Data progress and freshness</h3><dl className="ds-detail-grid">
          <dt>Data through</dt><dd>{syncDate(row.progress?.updatedThrough)}{sections.progress.data?.stale ? " · Stale" : ""}</dd>
          {row.module === "Cloud Cost" && <><dt>Summarized through</dt><dd>{syncDate(row.progress?.summaryDate)}</dd>
            <dt>Attributed through</dt><dd>{syncDate(row.progress?.attributionDate)}</dd><dt>Published through</dt><dd>{syncDate(row.progress?.publicationDate)}</dd></>}
          {row.module === "Roster" && <><dt>Employees last seen</dt><dd>{syncTime(row.progress?.employeesLastSeenAt, true)}</dd>
            <dt>Groups last seen</dt><dd>{syncTime(row.progress?.groupsLastSeenAt, true)}</dd></>}
          <dt>Freshness</dt><dd>Not assessed</dd><dt>Expected date / lag</dt><dd>— / —</dd>
        </dl><p className="ds-note">{row.module === "Cloud Cost" ? "The table shows the attribution date. Phases are tracked separately; matching dates do not mean publication is complete." : row.module === "Cloud Utilization" ? "Only valid metrics from the last 30 calendar days (Beijing time) are queried." : row.module === "Roster" ? "The table uses the earlier employee or group observation time. If either is missing, the date is unknown." : "Data progress is unknown without a reliable business date. Run times are not used as data dates."}
          {" "}Freshness is not assessed by comparing the data date with today.</p></section>
        <section><h3>Steps and recent runs</h3>
          {row.executionUnavailable && <p className="ds-note">Execution data is unavailable or stale; these results are not counted as healthy.</p>}
          {row.steps.length > 1 && <p className="ds-note">Each step has its own run history. Results, run charts, durations and success rates are not combined across steps.</p>}
          {row.steps.map((step, index) => <article className="ds-step-card" key={step.name}><h4>{stepLabel(step, index)}</h4>
            <Badge status={stepStatus(row, step)} /><dl className="ds-detail-grid">
              <dt>Cron schedule</dt><dd><code>{step.cron || "—"}</code></dd><dt>Explicit time zone</dt><dd>{step.zone || "Unknown; no local time zone assumed"}</dd>
              <dt>Next run</dt><dd>{step.paused ? "Paused" : syncTime(step.nextAt, true)}</dd>
              <dt>Last scheduled run duration</dt><dd>{syncDuration(latestScheduled(step))}</dd>
            </dl><RunHistory step={step} index={index} />
            {(step.runs || []).slice(0, 14).map((run, runIndex) => <div className="ds-run-record" key={`${run.name}-${runIndex}`}>
              <strong>{runLabel(run)}</strong><p>Scheduled {syncTime(run.scheduledAt, true)}<br />Started {syncTime(run.startedAt, true)}<br />
                Finished {syncTime(run.finishedAt, true)} · Duration {syncDuration(run)}</p>
              {run.reason && <p className="ds-reason">{REASONS[run.reason] || "Reason unverified"} ({run.reason})</p>}
            </div>)}
          </article>)}
          {!row.steps.length && <p className="ds-note">No step data available.</p>}
        </section>
        <section><h3>Run statistics</h3><dl className="ds-detail-grid"><dt>30-day success rate</dt><dd>— · Full schedule and configuration history required</dd>
          <dt>Successful run duration (P50)</dt><dd>— · Recent runs do not cover the full history</dd><dt>Consecutive failures</dt><dd>— · Consecutive scheduled cycles not verified</dd>
          <dt>No recent success</dt><dd>— · Not enough history to assess</dd></dl></section>
        <section><details><summary>Technical details and observation times</summary><dl className="ds-detail-grid">
          <dt>Stable target key</dt><dd><code>{row.key}</code></dd><dt>Step names</dt><dd>{row.steps.map((step) => <div key={step.name}><code>{step.name}</code></div>)}</dd>
          <dt>Recent run names</dt><dd>{row.steps.flatMap((step) => (step.runs || []).map((run, index) => <div key={`${step.name}-${index}`}><code>{run.name}</code></div>))}</dd>
          {Object.entries(SECTION_LABELS).map(([key, label]) => <Fragment key={key}><dt>{label} observed</dt><dd>{syncTime(sections[key].data?.observedAt, true)}{sections[key].data?.stale ? " · Stale" : ""}</dd></Fragment>)}
          <dt>Display time zone</dt><dd>Asia/Shanghai</dd><dt>Logs</dt><dd>No verified console link available</dd>
        </dl></details></section>
      </div><footer className="ds-drawer-footer"><span>Read-only; does not trigger a sync</span><button type="button" className="ds-button" disabled>Sync now (unavailable)</button></footer>
    </div>
  </dialog>;
}

export default function DataSyncPage({ onAccessDenied }) {
  const { sections, refresh } = useDataSyncSections(onAccessDenied);
  const [filters, setFilters] = useState({ module: "all", status: "all", query: "", priority: true });
  const [collapsed, setCollapsed] = useState({});
  const [detailKey, setDetailKey] = useState(null);
  const [copyNotice, setCopyNotice] = useState("");
  const rows = mergeSyncRows(sections);
  const selected = filterSyncRows(rows, filters);
  const detail = rows.find((row) => row.key === detailKey);
  const catalogReady = Boolean(sections.catalog.data);
  const executionReady = Boolean(sections.execution.data && !sections.execution.data.stale);
  const counts = Object.fromEntries(Object.keys(SYNC_STATUSES).map((status) => [status, rows.filter((row) => row.status === status).length]));
  const busy = Object.values(sections).some((section) => section.loading);
  const changeFilter = (key, value) => setFilters((current) => ({ ...current, [key]: value }));
  const observedTimes = Object.values(sections).map((section) => section.data?.observedAt).filter(Boolean).sort();
  const nextTimes = executionReady ? rows.flatMap((row) => row.steps.filter((step) => !step.paused && step.nextAt).map((step) => step.nextAt)).sort((a, b) => Date.parse(a) - Date.parse(b)) : [];
  const active = executionReady && rows.some((row) => row.status === "running" || row.steps.some((step) => step.active));
  const incomplete = Object.values(sections).some((section) => !section.data || section.data.stale || section.data.partial);
  async function copyId(value) {
    try { await navigator.clipboard.writeText(value); setCopyNotice("Full ID copied"); }
    catch { setCopyNotice("Clipboard unavailable. Select and copy the full ID from details."); }
  }

  return <div className="data-sync-page" lang="en">
    <header className="ds-page-header"><div className="ds-heading"><span className="ds-page-icon" aria-hidden="true">⟳</span><div>
      <span className="ds-eyebrow">Admin / Data Sync</span><h1>Data Sync</h1><p>Track scheduled runs and see how current your data is.</p></div></div>
      <div className="ds-header-actions"><div className="ds-observed"><span>Last observed · Beijing time</span><strong>{syncTime(observedTimes.at(-1), true)}</strong></div>
        <button type="button" className="ds-button" onClick={refresh} aria-busy={busy}>⟳ Refresh</button></div>
    </header>
    <div className="ds-read-only"><span>Read-only · Refresh reloads status; it does not trigger sync jobs.</span>
      <span>{active ? "Execution status refreshes every 15 seconds" : "Execution status refreshes every 60 seconds"} · Paused while the page is hidden</span></div>
    <div className="ds-section-notices" aria-live="polite">{Object.entries(SECTION_LABELS).map(([key, label]) => {
      const section = sections[key];
      return <span key={key} className={section.error ? "ds-notice ds-notice-error" : section.data?.stale || section.data?.partial ? "ds-notice ds-notice-warning" : "ds-notice"}>
        {label}: {section.loading && !section.data ? "Loading…" : section.error ? "Unavailable; refresh to retry" : section.data?.stale ? "Stale data; not counted as healthy" : section.data?.partial ? "Partial data" : section.data ? "Loaded" : "Not loaded"}
        {section.data?.stale && section.data?.partial ? " · Partial data" : ""}
      </span>;
    })}</div>
    <section className="ds-health" aria-label="Execution overview for all targets"><div className={`ds-health-summary ${counts.failed ? "ds-has-failure" : ""}`}>
      <span className="ds-eyebrow">Execution health · All targets{incomplete ? " · Incomplete data" : ""}</span>
      <h2>{!catalogReady ? "Waiting for catalog" : !rows.length ? "No sync targets; health is unknown" : !executionReady ? "Execution status unknown"
        : counts.failed ? <><strong>{counts.failed}</strong> {counts.failed === 1 ? "target has" : "targets have"} failed scheduled runs or steps</> : counts.unknown ? `${counts.unknown} ${counts.unknown === 1 ? "target has" : "targets have"} unknown execution status` : "No failures in the latest scheduled results"}</h2>
      <p>Run status and data freshness are separate. Manual success does not override a failed scheduled run.</p>
      <div className="ds-health-foot">Freshness not assessed: <strong>{catalogReady ? rows.length : "—"}</strong> {catalogReady && rows.length === 1 ? "target" : "targets"} · Data lag —<br />
        Next step {syncTime(nextTimes[0])} · Consecutive failures —</div>
    </div><div className="ds-stats" aria-label="Execution status counts for all targets">
      {[["total", "Sync targets"], ["success", "Scheduled run succeeded"], ["failed", "Scheduled run / step failed"], ["running", "Running"], ["paused", "Paused"], ["excluded", "Excluded"], ["unknown", "Unknown status"], ["consecutive", "Consecutive failures"]].map(([key, label]) =>
        <div className={`ds-stat ds-${key}`} key={key}><span>{label}</span><strong>{key === "consecutive" || !catalogReady || (key !== "total" && !executionReady) ? "—" : key === "total" ? `${sections.catalog.data.partial ? "At least " : ""}${rows.length}` : counts[key]}</strong></div>)}
    </div></section>
    <section className="ds-catalog" aria-labelledby="ds-catalog-title"><header className="ds-catalog-heading"><div><span className="ds-eyebrow">Sync catalog</span>
      <h2 id="ds-catalog-title">Sync targets <span className="ds-count">{catalogReady ? rows.length : "—"}</span></h2><p>Scheduled and manual results are shown separately for each target.</p></div><span className="ds-subline">Recent history only; older runs may be missing</span></header>
      <div className="ds-module-tabs" role="group" aria-label="Filter by module">{["all", ...SYNC_MODULES].map((module) => <button type="button" key={module}
        aria-pressed={filters.module === module} onClick={() => changeFilter("module", module)}>{module === "all" ? "All targets" : SYNC_MODULE_LABELS[module]}
        <span className="ds-count">{catalogReady ? module === "all" ? rows.length : rows.filter((row) => row.module === module).length : "—"}</span></button>)}</div>
      <div className="ds-toolbar"><label className="ds-search"><span aria-hidden="true">⌕</span><input type="search" placeholder="Search name, vendor or full ID" aria-label="Search name, vendor or full ID"
        value={filters.query} onChange={(event) => changeFilter("query", event.target.value)} /></label>
        <label>Execution status <select value={filters.status} onChange={(event) => changeFilter("status", event.target.value)}><option value="all">All statuses</option>
          {Object.entries(SYNC_STATUSES).map(([key, value]) => <option key={key} value={key}>{value.label}</option>)}</select></label>
        <label><input type="checkbox" checked={filters.priority} onChange={(event) => changeFilter("priority", event.target.checked)} />Needs attention first</label>
        <span className="ds-match-count" aria-live="polite">{catalogReady ? `Showing ${selected.length} of ${rows.length} ${rows.length === 1 ? "target" : "targets"}` : "Waiting for catalog"}</span>
      </div>
      {!catalogReady ? <div className="ds-empty" role="status">{sections.catalog.loading ? <><div className="ds-skeleton" /><div className="ds-skeleton" /><span>Loading sync targets…</span></> : "Catalog unavailable. Other sections load independently; refresh to retry."}</div>
        : <div className="ds-table-wrap"><table className="ds-table" aria-label="Data sync targets"><colgroup><col style={{ width: "27%" }} /><col style={{ width: "18%" }} /><col style={{ width: "12%" }} /><col style={{ width: "19%" }} /><col style={{ width: "14%" }} /><col style={{ width: "10%" }} /></colgroup>
          <thead><tr><th scope="col">Sync target / account</th><th scope="col">Last scheduled result<span>Last success and source</span></th><th scope="col">Data through</th>
            <th scope="col">Recent runs<span>Oldest → Newest · Up to 14 per step</span></th><th scope="col">Next run / duration<span>Beijing time</span></th><th scope="col">Actions</th></tr></thead>
          <tbody>{SYNC_MODULES.map((module) => {
            const group = selected.filter((row) => row.module === module);
            if (!group.length) return null;
            const failures = group.filter((row) => row.status === "failed").length;
            return <Fragment key={module}><tr className="ds-group"><th colSpan={6} scope="colgroup"><button type="button" aria-expanded={!collapsed[module]}
              onClick={() => setCollapsed((value) => ({ ...value, [module]: !value[module] }))}><span aria-hidden="true">{collapsed[module] ? "▸" : "▾"}</span>
              {SYNC_MODULE_LABELS[module]}<span className="ds-group-count">{group.length} {group.length === 1 ? "target" : "targets"}</span>{failures > 0 && <span className="ds-group-failed">{failures} failed</span>}</button></th></tr>
              {!collapsed[module] && group.map((row) => <tr key={row.key} className={row.status === "failed" ? "ds-failed-row" : ""}>
                <td><div className="ds-object-name">{row.name}</div>{row.accountId && <>{row.purpose && <div className="ds-purpose">{row.purpose}</div>}<div className="ds-account-line">
                  <code title={row.accountId}>{row.accountId}</code><button type="button" className="ds-copy" aria-label={`Copy ${row.accountId}`} onClick={() => copyId(row.accountId)}>⧉</button><span>· {row.vendor}</span></div></>}</td>
                <td><ScheduledResult row={row} /></td><td><span className="ds-progress">{syncDate(row.progress?.updatedThrough)}</span>
                  {sections.progress.data?.stale && <span className="ds-subline">Stale observation</span>}</td>
                <td>{row.steps.map((step, index) => <div className="ds-history-step" key={step.name}>{row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
                  <RunHistory step={step} index={index} /></div>)}{!row.steps.length && <span className="ds-subline">No run history available</span>}</td>
                <td>{row.steps.map((step, index) => <div className="ds-plan" key={step.name}>{row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
                  <span>{step.paused ? "Paused" : syncTime(step.nextAt)}</span><span className="ds-subline">Last scheduled duration {syncDuration(latestScheduled(step))}</span></div>)}{!row.steps.length && "—"}</td>
                <td className="ds-actions"><button type="button" className="ds-detail-button" onClick={() => setDetailKey(row.key)}>Details ↗</button>
                  <button type="button" className="ds-button" disabled title="Sync now is not available yet" aria-label="Sync now, not available yet">Sync now</button></td>
              </tr>)}</Fragment>;
          })}</tbody></table></div>}
      {catalogReady && selected.length === 0 && <div className="ds-empty"><h3>{rows.length ? "No matching sync targets" : "No sync targets in the current catalog"}</h3><p>An empty catalog does not mean everything is healthy.</p>
        <button type="button" className="ds-button" onClick={() => setFilters({ module: "all", status: "all", query: "", priority: true })}>Clear filters</button></div>}
      <footer className="ds-table-footer"><div className="ds-legend"><span><i className="ds-success" />Succeeded</span><span><i className="ds-failed" />Failed</span><span><i className="ds-running" />Running</span>
        <span><i className="ds-unknown" />Unknown</span><span>M Manual · ? Unknown source</span></div><span title="Full schedule and configuration history required; recent runs alone are not enough for these statistics">30-day success rate / P50: — ⓘ</span></footer>
    </section>
    <footer className="ds-page-footer"><span>Successful runs do not guarantee fresh data. Step results are not end-to-end results.</span><span>Asia/Shanghai · Read-only</span></footer>
    <div role="status" aria-live="polite" className="ds-copy-notice">{copyNotice}</div>
    {detail && <DataSyncDetail key={detail.key} row={detail} sections={sections} onClose={() => setDetailKey(null)} />}
  </div>;
}
