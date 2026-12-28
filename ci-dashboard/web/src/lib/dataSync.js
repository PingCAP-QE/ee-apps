import { useEffect, useRef, useState } from "react";

import { fetchJson } from "./api";

export const SYNC_MODULES = ["Cloud Cost", "CI", "Cloud Utilization", "Roster"];
export const SYNC_MODULE_LABELS = { "Cloud Cost": "Cloud Cost", CI: "CI Data", "Cloud Utilization": "Resource Utilization", Roster: "Roster" };
export const SYNC_STATUSES = {
  failed: { label: "Scheduled run failed", icon: "!", rank: 0 },
  unknown: { label: "Unknown status", icon: "?", rank: 1 },
  running: { label: "Running", icon: "↻", rank: 2 },
  success: { label: "Last success", icon: "✓", rank: 3 },
  paused: { label: "Paused", icon: "Ⅱ", rank: 4 },
  excluded: { label: "Excluded", icon: "−", rank: 5 },
};
export const SYNC_SOURCES = { scheduled: "Scheduled", manual: "Manual", unknown: "Unknown source" };
const SECTIONS = ["catalog", "progress", "execution"];
const initialSections = () => Object.fromEntries(SECTIONS.map((key) => [key, { data: null, loading: true, error: false }]));
const timestamp = (value) => typeof value === "string" && /T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;

const timeFormatter = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

export function syncTime(value, full = false) {
  if (!Number.isFinite(timestamp(value))) return "—";
  const parts = timeFormatter.formatToParts(new Date(value));
  const part = (type) => parts.find((item) => item.type === type).value;
  return `${full ? `${part("year")}-` : ""}${part("month")}-${part("day")} ${part("hour")}:${part("minute")}${full ? `:${part("second")}` : ""}`;
}

export function syncDate(value) {
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  return syncTime(value, true).split(" ")[0];
}

export function syncDuration(run) {
  const seconds = Math.floor((timestamp(run?.finishedAt) - timestamp(run?.startedAt)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0 || !["success", "failed"].includes(run?.status)) return "—";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds % 3600 / 60)}m`;
}

export function mergeSyncRows(sections) {
  const execution = new Map((sections.execution.data?.rows || []).map((row) => [row.key, row]));
  const progress = new Map((sections.progress.data?.rows || []).map((row) => [row.key, row]));
  return (sections.catalog.data?.rows || []).map((row) => {
    const evidence = execution.get(row.key);
    const executionUnavailable = !sections.execution.data || sections.execution.data.stale;
    return {
      ...row,
      progress: progress.get(row.key),
      steps: evidence?.steps || [],
      status: !executionUnavailable && SYNC_STATUSES[evidence?.status] ? evidence.status : "unknown",
      executionUnavailable,
    };
  });
}

export function filterSyncRows(rows, { module = "all", status = "all", query = "", priority = true } = {}) {
  const search = query.trim().toLocaleLowerCase();
  const filtered = rows.filter((row) => (module === "all" || row.module === module)
    && (status === "all" || row.status === status)
    && (!search || [row.name, row.purpose, row.vendor, row.accountId, SYNC_MODULE_LABELS[row.module]].some((value) => (value || "").toLocaleLowerCase().includes(search))));
  return priority ? filtered.sort((a, b) => SYNC_STATUSES[a.status].rank - SYNC_STATUSES[b.status].rank) : filtered;
}

// Each section has its own request generation, cancellation and polling clock.
export function useDataSyncSections(onAccessDenied) {
  const [sections, setSections] = useState(initialSections);
  const accessDenied = useRef(onAccessDenied);
  accessDenied.current = onAccessDenied;
  const refreshRef = useRef(() => {});

  useEffect(() => {
    let active = true;
    let current = initialSections();
    const requests = {};
    const timers = {};
    const deadlines = {};
    const visible = () => typeof document === "undefined" || document.visibilityState !== "hidden";
    const publish = () => { if (active) setSections({ ...current }); };
    const stop = () => {
      SECTIONS.forEach((section) => {
        clearTimeout(timers[section]);
        clearTimeout(deadlines[section]);
        requests[section]?.abort();
        delete requests[section];
      });
    };
    async function load(section, refresh = false) {
      if (!active || !visible()) return;
      clearTimeout(timers[section]);
      clearTimeout(deadlines[section]);
      requests[section]?.abort();
      const controller = new AbortController();
      requests[section] = controller;
      current[section] = { ...current[section], loading: true };
      publish();
      let timedOut = false;
      const deadline = setTimeout(() => { timedOut = true; controller.abort(); }, 12000);
      deadlines[section] = deadline;
      try {
        const data = await fetchJson("/api/v1/admin/data-sync", { section, ...(refresh ? { refresh: true } : {}) }, controller.signal);
        if (!active || requests[section] !== controller || controller.signal.aborted) return;
        if (data?.section !== section || !Array.isArray(data.rows)) throw new Error("Invalid response");
        const previous = current[section].data;
        // Keep newer evidence without discarding another replica's expiry warning.
        const older = Number.isFinite(timestamp(previous?.observedAt))
          && (!Number.isFinite(timestamp(data.observedAt)) || timestamp(data.observedAt) < timestamp(previous.observedAt));
        current[section] = {
          data: older ? { ...previous, stale: previous.stale || data.stale } : data,
          loading: false, error: false,
        };
      } catch (error) {
        if (!active || requests[section] !== controller || (controller.signal.aborted && !timedOut)) return;
        if (/^(401|403)\b/.test(error?.message || "")) {
          active = false;
          stop();
          setSections(initialSections());
          accessDenied.current?.();
          return;
        }
        current[section] = { data: null, loading: false, error: true };
      } finally {
        clearTimeout(deadline);
      }
      if (!active || requests[section] !== controller) return;
      delete requests[section];
      publish();
      const data = current[section].data;
      const hasActivity = data?.rows.some((row) => row.status === "running" || row.steps?.some((step) => step.active));
      const delay = data?.stale ? 2000 : section === "execution" ? (hasActivity ? 15000 : 60000) : section === "catalog" ? 600000 : 300000;
      if (visible()) timers[section] = setTimeout(() => load(section), delay);
    }
    refreshRef.current = () => SECTIONS.forEach((section) => load(section, true));
    function visibilityChanged() {
      stop();
      if (visible()) SECTIONS.forEach((section) => load(section));
      else {
        SECTIONS.forEach((section) => { current[section] = { ...current[section], loading: false }; });
        publish();
      }
    }
    if (visible()) SECTIONS.forEach((section) => load(section));
    globalThis.document?.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      active = false;
      stop();
      refreshRef.current = () => {};
      globalThis.document?.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, []);

  return { sections, refresh: () => refreshRef.current() };
}
