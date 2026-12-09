import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { after, before, test } from "node:test";

import React from "react";
import TestRenderer, { act } from "react-test-renderer";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createServer } from "vite";

let server;
let cacheDir;
let App;
let utilizationPercent;

before(async () => {
  cacheDir = await mkdtemp("/tmp/ci-utilization-vite-");
  server = await createServer({
    root: process.cwd(), appType: "custom", logLevel: "silent", server: { middlewareMode: true },
    configLoader: "runner", cacheDir,
  });
  ({ utilizationPercent } = await server.ssrLoadModule("/src/pages/UtilizationPage.jsx"));
  ({ default: App } = await server.ssrLoadModule("/src/App.jsx"));
});

after(async () => {
  await server?.close();
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true });
});

function LocationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return React.createElement("output", { id: "location", navigate }, `${location.pathname}${location.search}`);
}

function mountUtilization(entry = "/utilization", options) {
  return TestRenderer.create(React.createElement(MemoryRouter, { initialEntries: [entry] },
    React.createElement(App), React.createElement(LocationProbe)), options);
}

const tencentAccount = { account_id: "100050658403", label: "Tencent CICD", vendor: "tencent" };
const awsAccount = { account_id: "946646677266", label: "AWS qa-infra-dev", vendor: "aws" };
const azureAccount = { account_id: "aaa5414d-7537-4e24-99bd-a7a841221810", label: "Azure Dev", vendor: "azure" };
const accounts = [tencentAccount, awsAccount, azureAccount];
const accessUrl = "/api/v1/utilization/access";
const statusUrl = `/api/v1/utilization/status?account_id=${tencentAccount.account_id}`;
const jsonResponse = (data) => ({ ok: true, json: async () => data });
const readyStatus = {
  ...tencentAccount, accounts,
  version: 3, available: true, configured: true, collection_enabled: true, healthy: false,
  latest_machine_usage_date: "2026-11-23", pod_collection_enabled: true, workload_history_available: false,
  maintenance_stale: false, paused: true, pause_reasons: ["budget"], active_contexts: 12,
  task_backlog: { pending: 2, running: 1, retry: 3 },
  label_keys: ["repo", "job", "test_project", "test_plan", "environment", "project", "service"],
  machine_window: { start_date: "2025-11-25", end_date: "2026-11-24" },
  machine_report_window: { start_date: "2026-10-26", end_date: "2026-11-24" },
  default_window: { start_date: "2026-11-16", end_date: "2026-11-24" },
  workload_window: { start_date: "2026-11-16", end_date: "2026-11-24" },
};
const missingMachineMetric = { avg: null, peak: null, sample_minutes: 0 };
const machineData = {
  available: true, has_more: true, kind: "machine", items: [{
    usage_date: "2026-11-23", machine_id: "np-actual-machine", region: "ap-beijing",
    cluster_id: "cls-example", resource_class: "tke_native",
    metrics: { cpu: { avg: 0, peak: 0, sample_minutes: 17 }, memory: missingMachineMetric },
  }],
};
const workloadData = {
  available: true, has_more: false, kind: "workload", group_by: null,
  start_date: "2026-11-16", end_date: "2026-11-24",
  items: [{ group_value: null, metrics: { cpu: { avg: 55.5, coverage: 0.53 }, memory: { avg: null, coverage: 0 } } }],
};

function text(node) {
  return typeof node === "string" ? node : node.children.map(text).join("");
}

function field(renderer, label) {
  return renderer.root.findAllByType("label").find((node) => node.findByType("span").children.join("") === label)
    .findAll((node) => node.type === "input" || node.type === "select")[0];
}

const machineTable = (renderer) => renderer.root.findByProps({ "aria-label": "Machine utilization" });
const machineMetadataButtons = (renderer) => machineTable(renderer).findAllByProps({ "aria-haspopup": "dialog" });
const machineIds = (renderer) => machineMetadataButtons(renderer).map(text);
const loadMore = (renderer) => renderer.root.findByProps({ className: "donut-card__action" });

const reportData = {
  available: true, start_date: "2026-11-16", end_date: "2026-11-22",
  metrics: { cpu: { avg: null, machines: 0 }, memory: { avg: null, machines: 0 } }, items: [], daily_trend: [],
};

function response(url, machine = machineData, workload = workloadData, status = readyStatus) {
  const parsed = new URL(url, "http://localhost");
  return jsonResponse(parsed.pathname === accessUrl ? { allowed: true }
    : parsed.pathname.endsWith("/status") ? status
    : parsed.pathname.endsWith("/machine-report") ? reportData
    : parsed.searchParams.get("kind") === "machine" ? machine : workload);
}

test("Azure account reuses machine views without Tencent screening, workloads, or metadata", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  const machineId = `/subscriptions/${azureAccount.account_id}/resourcegroups/ci/providers/microsoft.compute/virtualmachines/vm-a`;
  const metrics = { cpu: { avg: 0, peak: 0, sample_minutes: null, observed_days: 1 },
    memory: { avg: 14, peak: 14, sample_minutes: null, observed_days: 1 } };
  const azureStatus = { ...azureAccount, accounts, version: 3, available: true, configured: true,
    machine_window: readyStatus.machine_window, machine_report_window: readyStatus.machine_report_window,
    candidate_machine_days: 3, complete_machine_days: 1, partial_machine_days: 1, missing_machine_days: 1,
    task_backlog: { pending: 0, running: 0, retry: 1 }, latest_machine_usage_date: "2026-11-23" };
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    if (parsed.pathname.endsWith("/machine-report")) return jsonResponse({
      ...reportData, items: [{ machine_id: machineId, region: "westus3", cluster_id: "", resource_class: "azure_vm", metrics, status: null }],
      metrics: { cpu: { avg: 0, machines: 1 }, memory: { avg: 14, machines: 1 } },
    });
    return response(url, { ...machineData, has_more: false, items: [{ ...machineData.items[0], machine_id: machineId,
      region: "westus3", cluster_id: "", resource_class: "azure_vm", metrics, review_candidate: false, focus_candidate: false }] }, {}, azureStatus);
  };
  try {
    await act(async () => { renderer = mountUtilization(`/utilization?account_id=${azureAccount.account_id}&resource_class=azure_vm&cluster_id=old&label_key=repo&label_value=x&group_by=repo`); });
    const content = text(renderer.root.findByType("main"));
    assert.match(content, /billing candidates/i);
    assert.match(content, /available-memory complement/i);
    assert.match(content, /billed compute.*approximate/i);
    assert.match(content, /equal.*observed.*day|observed.*day.*equal/i);
    assert.doesNotMatch(content, /Focus only|Screening signals|How screening|Low CPU|Pod collection|Maintenance:|No cluster \(CVM\)/);
    assert.equal(machineMetadataButtons(renderer).length, 0);
    assert.match(text(machineTable(renderer)), /0\.0%.*0\.0%.*14\.0%.*14\.0%/);
    assert.equal(field(renderer, "Account").props.value, azureAccount.account_id);
    assert.equal(field(renderer, "Machine class").props.value, "azure_vm");
    assert.deepEqual(field(renderer, "Machine class").findAllByType("option").map((node) => node.props.value), ["", "azure_vm", "azure_vmss"]);
    assert.equal(renderer.root.findAllByType("label").some((node) => text(node).startsWith("Cluster ID")), false);
    const dot = renderer.root.findAll((node) => node.type === "circle" && node.props.role === "button")[0];
    assert.ok(dot, "reuse existing average scatter without screening");
    await act(async () => dot.props.onClick());
    assert.ok(requests.every((url) => !url.pathname.endsWith("/machine-metadata") && url.searchParams.get("kind") !== "workload"));
    const daily = requests.filter((url) => url.pathname.endsWith("/daily"));
    assert.ok(daily.every((url) => url.searchParams.get("include_review_summary") !== "true" && url.searchParams.get("focus_only") !== "true"));
    assert.ok(daily.every((url) => !url.searchParams.get("cluster_id") && !url.searchParams.has("label_key") && !url.searchParams.has("group_by")));
    await act(async () => field(renderer, "Machine class").props.onChange({ target: { value: "azure_vmss" } }));
    assert.equal(field(renderer, "Machine class").props.value, "azure_vmss");
    assert.equal(requests.at(-1).searchParams.get("resource_class"), "azure_vmss");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const reason of ["disabled", "missing_schema", "database_unavailable", "unconfigured", "legacy_backend"]) {
  test(`${reason} is informative, queries only status, and preserves other App routes`, async () => {
    const originalFetch = globalThis.fetch;
    const requests = [];
    let renderer;
    globalThis.fetch = async (url) => {
      requests.push(String(url));
      if (url === accessUrl) return response(url);
      const status = reason === "legacy_backend" ? { ...readyStatus, version: 2 } : {
        version: 3, available: reason === "unconfigured", configured: false, reason,
        pod_collection_enabled: true, workload_history_available: false,
      };
      return { ok: true, json: async () => status };
    };
    try {
      await act(async () => {
        renderer = TestRenderer.create(React.createElement(MemoryRouter, { initialEntries: ["/utilization"] }, React.createElement(App)));
      });
      assert.deepEqual(requests, [accessUrl, statusUrl]);
      const content = JSON.stringify(renderer.toJSON());
      assert.match(content, /Resource Utilization/);
      assert.match(content, /AWS EC2 CPU/);
      assert.match(content, /Tencent CICD/);
      assert.equal(field(renderer, "Account").props.value, tencentAccount.account_id);
      assert.doesNotMatch(content, /Mean 0\.0%|Workload business labels/);
      const dateInputs = renderer.root.findAllByType("input");
      assert.deepEqual(dateInputs.map((node) => node.props.type), ["date", "date"], "dates, but no unrelated CI filters");
      assert.ok(dateInputs.every((node) => /^\d{4}-\d{2}-\d{2}$/.test(node.props.value)));
      const links = renderer.root.findAllByType("a");
      assert.ok(links.some((node) => node.props.href.startsWith(`/utilization?account_id=${tencentAccount.account_id}`)));
      assert.ok(links.some((node) => node.props.href.startsWith("/cost")));
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

test("Weekly Summary shows both utilization links only after access is granted, without loading utilization data", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  let finishAccess;
  globalThis.fetch = async (url) => {
    requests.push(String(url));
    if (url === accessUrl) return new Promise((resolve) => { finishAccess = resolve; });
    return jsonResponse({});
  };
  try {
    await act(async () => { renderer = mountUtilization("/"); });
    const intro = renderer.root.findByProps({ className: "page-intro__kicker" });
    const nav = renderer.root.findByProps({ "aria-label": "Primary" });
    assert.equal(intro.findAllByType("a").length, 0);
    assert.ok(nav.findAllByType("a").every((node) => node.props.href !== "/utilization"));
    assert.match(text(renderer.root.findByType("main")), /The last complete CI week/);

    await act(async () => finishAccess(jsonResponse({ allowed: true })));
    assert.equal(intro.findByType("a").props.href, "/utilization");
    assert.ok(nav.findAllByType("a").some((node) => node.props.href === "/utilization"));
    assert.deepEqual(requests.filter((url) => url.includes("/utilization/")), [accessUrl]);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const [name, path, accessResponse] of [
  ["denied", "/utilization", jsonResponse({ allowed: false })],
  ["malformed", "/utilization/", jsonResponse({ allowed: "true" })],
  ["failed", "/utilization", { ok: false, status: 503, statusText: "Unavailable" }],
]) {
  test(`${name} utilization access hides both links and prevents direct-route data requests`, async () => {
    const originalFetch = globalThis.fetch;
    const requests = [];
    let renderer;
    let finishAccess;
    globalThis.fetch = async (url) => {
      requests.push(String(url));
      if (url === accessUrl) return new Promise((resolve) => { finishAccess = resolve; });
      return jsonResponse({});
    };
    try {
      const entry = `${path}?account_id=${awsAccount.account_id}`;
      await act(async () => { renderer = mountUtilization(entry); });
      const location = renderer.root.findByProps({ id: "location" });
      assert.match(text(renderer.root.findByType("main")), /Checking access/);
      assert.equal(renderer.root.findAllByType("label").length, 0);
      assert.deepEqual(requests, [accessUrl]);

      await act(async () => finishAccess(accessResponse));
      assert.equal(text(location), entry);
      assert.match(text(renderer.root.findByType("main")), /This page is restricted/);
      assert.equal(renderer.root.findAllByType("label").length, 0);
      assert.deepEqual(requests, [accessUrl]);

      await act(async () => location.props.navigate("/"));
      assert.match(text(renderer.root.findByType("main")), /The last complete CI week/);
      const links = renderer.root.findAllByType("a").map((node) => text(node));
      assert.deepEqual(links, [
        "Weekly Summary", "CI Status", "Flaky", "Tencent Migration",
        "QA Cost Weekly", "CI Cost Weekly", "Cost", "CI details insight",
      ]);
      assert.ok(requests.some((url) => url.startsWith("/api/v1/pages/ci-status?")));
      assert.deepEqual(requests.filter((url) => url.includes("/utilization/")), [accessUrl]);
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

test("V3 machine observations and workload ratios stay separate while filters and paging are preserved", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = async (url) => {
    requests.push(String(url));
    const machine = new URL(url, "http://localhost").searchParams.get("page") === "2"
      ? { ...machineData, has_more: false, items: [{ ...machineData.items[0], usage_date: "2026-11-22" }] }
      : machineData;
    return response(url, machine, { ...workloadData, partial: true });
  };
  try {
    await act(async () => { renderer = mountUtilization(); });
    const location = () => renderer.root.findByProps({ id: "location" });
    assert.equal(text(location()), "/utilization?account_id=100050658403&start_date=2026-10-26&end_date=2026-11-24");
    assert.deepEqual(requests.slice(0, 2), [accessUrl, statusUrl]);
    assert.ok(requests.slice(1).every((url) => new URL(url, "http://localhost").searchParams.get("account_id") === tencentAccount.account_id));
    assert.deepEqual(requests.slice(2).map((url) => url.split("?")[0]).sort(), [
      "/api/v1/utilization/daily", "/api/v1/utilization/daily", "/api/v1/utilization/machine-report",
    ]);
    assert.ok(requests.some((url) => url.includes("kind=machine") && url.includes("start_date=2026-10-26")));
    assert.ok(requests.some((url) => url.includes("kind=workload")));
    const content = JSON.stringify(renderer.toJSON());
    for (const text of ["np-actual-machine", "cls-example", "ap-beijing", "tke_native", "Collection paused:", "Maintenance: ", "Health: ", "Task backlog:", "Active Pod contexts:", "machines and Pods", "CPU mean and peak both below 1%", "Missing required metrics are not flagged"]) {
      assert.ok(content.includes(text), text);
    }
    assert.match(content, /Latest saved machine observation \(Beijing date\): .*2026-11-23.*This is not a measure of data completeness/);
    assert.doesNotMatch(content, /cutoff|refresh window|absolute usage|expected capacity|historical spec|core·s|byte·s/i);
    assert.match(content, /do not measure machine utilization or allocate costs/);
    assert.match(content, /Partial data:.*Coverage shown is for settled windows only/);
    const table = machineTable(renderer);
    assert.deepEqual(table.findAllByType("th").map((header) =>
      text(header.findAllByType("button")[0]?.findAllByType("span")[0] || header)), [
      "Beijing date", "Machine identity", "Class", "Duration", "Average CPU", "Max CPU", "Average Memory", "Max Memory",
    ]);
    const machineCells = table.findAllByType("td");
    assert.equal(text(machineCells[0]), "2026-11-23");
    assert.deepEqual(machineCells.slice(3).map(text), ["CPU: 0.3 hMemory: 0.0 h", "0.0%", "0.0%", "N/A", "N/A"]);
    const workloadCells = renderer.root.findByProps({ "aria-label": "Workload utilization" }).findAllByType("td");
    assert.equal(workloadCells.length, 3);
    assert.equal(text(workloadCells[1]), "Mean 55.5% · Coverage 53.0%");
    assert.equal(text(workloadCells[2]), "Mean N/A · Coverage 0.0%");
    assert.equal(utilizationPercent(null), "N/A");
    assert.equal(utilizationPercent(0), "0.0%");
    assert.equal(utilizationPercent(1.43, true), "143.0%");

    const bar = renderer.root.findByProps({ className: "filter-bar" });
    const column = renderer.root.findByProps({ className: "main-column" });
    assert.equal(column.findByType("main").findAllByProps({ className: "filter-bar" }).length, 0);
    assert.equal(bar.parent.parent, column, "the same layout mounts the shared filter bar before main");
    assert.deepEqual(renderer.root.findAll((node) => node.type === "input" && node.props.type === "date"),
      [field(renderer, "Start"), field(renderer, "End")]);
    assert.equal(bar.findAll((node) => node.type === "input" && node.props.type === "date").length, 2);
    assert.doesNotMatch(content, /Apply dates|Last complete week|Trend machine|Trend metric/);
    assert.equal(field(renderer, "Start").props.min, "2025-11-25");
    assert.equal(field(renderer, "Start").props.value, "2026-10-26");
    assert.equal(field(renderer, "End").props.value, "2026-11-24");
    await act(async () => field(renderer, "Start").props.onChange({ target: { value: "2026-11-05" } }));
    assert.ok(requests.slice(-2).some((url) => /kind=machine.*start_date=2026-11-05/.test(url)));
    assert.ok(requests.slice(-2).some((url) => /machine-report\?start_date=2026-11-05/.test(url)));
    assert.equal(text(location()), "/utilization?account_id=100050658403&start_date=2026-11-05&end_date=2026-11-24");
    await act(async () => field(renderer, "Machine ID").props.onChange({ target: { value: "ins-actual" } }));
    assert.match(requests.at(-1), /machine_id=ins-actual/);
    assert.match(text(location()), /[?&]machine_id=ins-actual/);
    await act(async () => field(renderer, "Machine class").props.onChange({ target: { value: "cvm" } }));
    assert.match(requests.at(-1), /resource_class=cvm/);
    await act(async () => loadMore(renderer).props.onClick());
    assert.match(requests.at(-1), /page=2/);
    await act(async () => field(renderer, "Region").props.onChange({ target: { value: "ap-hongkong" } }));
    assert.match(requests.at(-1), /region=ap-hongkong/);
    assert.match(requests.at(-1), /page=1/);

    const beforeKey = requests.length;
    await act(async () => field(renderer, "Label key").props.onChange({ target: { value: "test_project" } }));
    assert.equal(requests.length, beforeKey, "do not send a partial label filter");
    await act(async () => field(renderer, "Label value").props.onChange({ target: { value: "tidb/test" } }));
    assert.match(requests.at(-1), /kind=workload.*label_key=test_project&label_value=tidb%2Ftest/);
    await act(async () => field(renderer, "Group by label").props.onChange({ target: { value: "service" } }));
    assert.match(requests.at(-1), /group_by=service/);
    assert.doesNotMatch(requests.at(-1), /machine_id|resource_class|job_name/);
    const filterLabels = renderer.root.findAllByType("label").map((node) => node.findByType("span").children.join(""));
    assert.ok(!filterLabels.includes("Repo") && !filterLabels.includes("Stable Job"));
    assert.ok(requests.every((url) => url.startsWith("/api/v1/utilization/")));
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("fleet charts use the full account report and drill down by exact machine identity", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  const sample = (avg, peak = avg) => ({ avg, peak, sample_minutes: 17 });
  const first = { ...machineData.items[0], cluster_id: "cls-one", metrics: { cpu: sample(0), memory: sample(20) }, status: "thin" };
  const second = { ...first, cluster_id: "cls-two", metrics: { cpu: sample(80, 96), memory: sample(80, 93) }, status: "load" };
  const third = { ...first, machine_id: "np-memory-missing", metrics: { cpu: sample(25), memory: missingMachineMetric }, status: "thin" };
  const fleet = {
    ...reportData, start_date: "2026-11-20", end_date: "2026-11-22",
    metrics: { cpu: { avg: 35, machines: 3 }, memory: { avg: 50, machines: 2 } }, items: [first, second, third],
    daily_trend: [
      { usage_date: "2026-11-20", metrics: { cpu: { avg: 0, machines: 2 }, memory: { avg: 30, machines: 1 } } },
      { usage_date: "2026-11-22", metrics: { cpu: { avg: 90, machines: 1 }, memory: { avg: 60, machines: 1 } } },
    ],
  };
  let renderer;
  let resolveDelayed;
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    const json = (data) => ({ ok: true, json: async () => data });
    if (parsed.pathname.endsWith("/machine-report")) {
      if (parsed.searchParams.get("start_date") !== fleet.start_date) return new Promise((resolve) => { resolveDelayed = resolve; });
      return json(fleet);
    }
    if (parsed.searchParams.has("machine_id")) {
      const item = parsed.searchParams.get("cluster_id") === "cls-two" ? second : first;
      return json({ ...machineData, has_more: false, items: ["2026-11-20", "2026-11-22"].map((usage_date) => ({
        ...item, usage_date, metrics: { ...item.metrics, cpu: sample(6, 12) },
      })) });
    }
    return response(url, machineData, workloadData, { ...readyStatus,
      machine_report_window: { start_date: fleet.start_date, end_date: fleet.end_date } });
  };
  try {
    await act(async () => { renderer = mountUtilization("/utilization/?start_date=2026-11-20&end_date=2026-11-22&repo=ignored&granularity=day"); });
    assert.equal(text(renderer.root.findByProps({ id: "location" })), "/utilization?account_id=100050658403&start_date=2026-11-20&end_date=2026-11-22");
    assert.equal(field(renderer, "Start").props.value, "2026-11-20");
    assert.equal(field(renderer, "End").props.value, "2026-11-22");
    const report = () => renderer.root.findByProps({ "aria-label": "Machine utilization report" });
    assert.deepEqual(report().findAllByType("strong").slice(0, 2).map(text), ["35.0%", "50.0%"]);
    const distribution = report().findAll((node) => node.type === "div" && node.props.role === "img");
    assert.match(distribution[0].props["aria-label"], /CPU: <20%: 1, 20–<40%: 1.*≥80%: 1, N\/A: 0/);
    assert.match(distribution[1].props["aria-label"], /Memory: <20%: 0, 20–<40%: 1.*≥80%: 1, N\/A: 1/);
    const dots = report().findAllByProps({ className: "utilization-report__dot" });
    assert.equal(dots.length, 2, "do not plot machines missing one of the axes");
    assert.match(text(report()), /2 machines plotted across 3 selected Beijing days/);
    const fleetTrend = report().findByProps({ "aria-label": "Fleet daily utilization trend" });
    assert.deepEqual(fleetTrend.findAllByProps({ className: "chart-axis-label chart-axis-label--bottom" }).map(text), ["11-20", "11-21", "11-22"]);
    const tencentTooltip = report().findByProps({ ariaLabel: "Fleet daily utilization trend" }).props.tooltipLabelFormatter;
    assert.equal(tencentTooltip("2026-11-20"), "2026-11-20 · CPU 2 / Memory 1 machines");
    assert.equal(tencentTooltip("2026-11-21"), "2026-11-21 · No observation");
    assert.ok(report().findByProps({ "aria-label": "Fleet daily utilization trend" }));
    assert.equal(report().findAllByType("select").length, 0);
    const lines = report().findAllByType("polyline");
    assert.equal(lines.length, 4, "both fleet series break over a missing calendar day, while retaining 0%");
    assert.ok(lines.every((line) => !line.props.strokeDasharray), "fleet trend has no peak series");
    assert.ok(requests.every((url) => !url.searchParams.has("machine_id")), "fleet is the default and does not fetch a machine");
    await act(async () => dots.find((node) => text(node).includes("cls-two")).props.onClick());
    assert.equal(requests.at(-1).searchParams.get("start_date"), fleet.start_date);
    assert.equal(requests.at(-1).searchParams.get("end_date"), fleet.end_date);
    assert.equal(requests.at(-1).searchParams.get("page_size"), "31");
    assert.equal(requests.at(-1).searchParams.get("account_id"), tencentAccount.account_id);
    assert.equal(requests.at(-1).searchParams.get("cluster_id"), "cls-two");
    assert.equal(requests.at(-1).searchParams.get("region"), "ap-beijing");
    assert.equal(requests.at(-1).searchParams.get("resource_class"), "tke_native");
    assert.ok(report().findAllByType("polyline").some((node) => node.props.strokeDasharray === "7 6"));
    const machineCpu = report().findByProps({ "aria-label": "np-actual-machine · CPU daily trend" });
    assert.equal(text(machineCpu.findAllByProps({ className: "chart-axis-label" }).at(-1)), "15.0%", "drilldown scale includes the peak series");
    assert.ok(report().findByProps({ "aria-label": "np-actual-machine · Memory daily trend" }));
    assert.ok(report().findByProps({ "aria-label": "Fleet daily utilization trend" }), "scatter drilldown does not replace fleet trend");
    const beforeToggle = requests.length;
    await act(async () => report().findAllByProps({ className: "utilization-report__dot" }).find((node) => node.props["aria-pressed"]).props.onClick());
    assert.equal(report().findAllByProps({ "aria-label": "np-actual-machine · Memory daily trend" }).length, 0);
    assert.equal(requests.length, beforeToggle);

    await act(async () => field(renderer, "Start").props.onChange({ target: { value: "" } }));
    assert.equal(requests.length, beforeToggle, "clearing a date does not issue a request");
    await act(async () => field(renderer, "Start").props.onChange({ target: { value: "2026-10-01" } }));
    const reportRequest = () => requests.findLast((url) => url.pathname.endsWith("/machine-report"));
    assert.equal(reportRequest().searchParams.get("start_date"), "2026-10-01");
    assert.equal(reportRequest().searchParams.get("end_date"), "2026-10-31", "a distant date shifts the opposite boundary");
    assert.match(JSON.stringify(renderer.toJSON()), /do not overlap retained workload history/);
    await act(async () => field(renderer, "End").props.onChange({ target: { value: "2026-11-22" } }));
    assert.equal(reportRequest().searchParams.get("start_date"), "2026-10-23");
    assert.equal(reportRequest().searchParams.get("end_date"), "2026-11-22");
    assert.equal(requests.findLast((url) => url.searchParams.get("kind") === "workload").searchParams.get("start_date"), "2026-11-16");
    assert.equal(report().findAllByProps({ className: "stat-card__value" }).length, 0, "hide stale KPIs during date changes");
    await act(async () => resolveDelayed({ ok: true, json: async () => ({ ...reportData, start_date: "2026-10-23" }) }));
    assert.deepEqual(report().findAllByProps({ className: "stat-card__value" }).map(text), ["N/A", "N/A"]);
    assert.match(text(report()), /No saved machine observations/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("Tencent daily detail and drilldown keep mean-only days, billed duration, peaks and gaps distinct", async () => {
  const originalFetch = globalThis.fetch;
  const dates = { start_date: "2026-11-20", end_date: "2026-11-22" };
  const native = (avg) => ({ avg, peak: null, sample_minutes: null });
  const cpu = native(0);
  const memory = native(26);
  const first = { ...machineData.items[0], usage_date: dates.start_date, metrics: { cpu, memory } };
  const details = { ...dates, ...machineData, has_more: false, items: [
    first,
    { ...first, usage_date: "2026-11-21", metrics: { cpu: missingMachineMetric, memory: { avg: 40, peak: 55, sample_minutes: 90 } } },
    { ...first, usage_date: dates.end_date, metrics: { cpu: native(6), memory: missingMachineMetric } },
  ] };
  const interval = { ...first, days_with_facts: 3, metrics: {
    cpu: { ...native(3), valid_days: 2 }, memory: { ...native(33), valid_days: 2 },
  } };
  const fleet = { ...reportData, ...dates, uses_native_daily: true, items: [{ ...interval, status: "thin" }],
    metrics: { cpu: { avg: 3, machines: 1 }, memory: { avg: 33, machines: 1 } },
    daily_trend: details.items.map(({ usage_date, metrics }) => ({ usage_date, metrics: Object.fromEntries(
      Object.entries(metrics).map(([key, value]) => [key, { ...value, machines: Number(value.avg != null) }]),
    ) })),
  };
  let renderer;
  globalThis.fetch = async (url) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    if (pathname.endsWith("/machine-report")) return { ok: true, json: async () => fleet };
    return response(url, { ...details, ...(searchParams.has("machine_id") && { interval_summary: interval }) });
  };
  try {
    await act(async () => { renderer = mountUtilization(`/utilization?start_date=${dates.start_date}&end_date=${dates.end_date}&machine_id=${first.machine_id}`); });
    const rows = machineTable(renderer).findByType("tbody").findAllByType("tr");
    assert.deepEqual(rows[0].findAllByType("td").slice(3).map(text), ["N/A", "0.0%", "N/A", "26.0%", "N/A"]);
    assert.deepEqual(rows[1].findAllByType("td").slice(3).map(text), ["CPU: 0.0 hMemory: 1.5 h", "N/A", "N/A", "40.0%", "55.0%"]);
    const summary = text(renderer.root.findByProps({ "aria-label": "Machine interval summary" }));
    assert.match(summary, /weights each observed day equally/);
    assert.match(summary, /CPU: Mean 3\.00% · Peak N\/A · Duration: N\/A · Observed days: 2/);

    const report = renderer.root.findByProps({ "aria-label": "Machine utilization report" });
    assert.match(text(report), /interval averages weight observed days equally.*weight billed minutes/);
    assert.match(text(report), /observed machines count equally per metric\. On other dates, each metric is weighted by billed minutes/);
    const dot = report.findByProps({ className: "utilization-report__dot" });
    assert.match(dot.props["aria-label"], /Limited samples/);
    await act(async () => dot.props.onClick());
    const chart = (metric) => report.findByProps({ ariaLabel: `${first.machine_id} · ${metric} daily trend` });
    assert.deepEqual(chart("CPU").props.series.map(({ points }) => points.map(([, value]) => value)),
      [[0, null, 6], [null, null, null]]);
    const lines = chart("CPU").findAllByType("polyline");
    assert.equal(lines.length, 2, "zero is plotted, a missing date breaks the line, and no CPU peaks are invented");
    assert.ok(lines.every((line) => !line.props.strokeDasharray));
    assert.deepEqual(chart("Memory").props.series[1].points.map(([, value]) => value), [null, 55, null]);
    assert.match(chart("CPU").props.tooltipLabelFormatter(dates.start_date), /Duration: N\/A/);
    assert.match(chart("Memory").props.tooltipLabelFormatter("2026-11-21"), /Duration: 1\.5 h/);
    assert.match(text(report), /Interval mean 3\.0% · peak N\/A · Duration: N\/A · Observed days: 2/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("switching fleets clears detail scope and stale responses, and AWS renders native CPU independently of duration", async () => {
  const originalFetch = globalThis.fetch;
  const dates = { start_date: "2026-11-20", end_date: "2026-11-22" };
  const { account_id: awsId } = awsAccount;
  const { account_id: tencentId } = tencentAccount;
  const tencentItem = { ...machineData.items[0], status: "keep", metrics: {
    cpu: { avg: 61, peak: 83, sample_minutes: 75 }, memory: { avg: 33, peak: 55, sample_minutes: 75 },
  } };
  const awsItem = {
    usage_date: dates.start_date, machine_id: "i-aws", region: "us-west-2", cluster_id: "", resource_class: "ec2",
    metrics: { cpu: { avg: 0, peak: 56.7, sample_minutes: null, observed_days: 1 },
      memory: { avg: null, peak: null, sample_minutes: null } },
  };
  const awsItems = [awsItem,
    { ...awsItem, machine_id: "i-billed", metrics: { ...awsItem.metrics, cpu: { avg: 12.28, peak: 31.31, sample_minutes: 75 } } },
    { ...awsItem, machine_id: "i-short", metrics: { ...awsItem.metrics, cpu: { avg: 12.28, peak: 31.31, sample_minutes: 1 } } },
    { ...awsItem, machine_id: "i-missing", metrics: { ...awsItem.metrics, cpu: { avg: null, peak: null, sample_minutes: null } } },
  ];
  const awsStatus = {
    ...awsAccount, accounts, version: 3, available: true, configured: true,
    latest_machine_usage_date: dates.end_date,
    machine_window: readyStatus.machine_window, machine_report_window: readyStatus.machine_report_window,
  };
  const requests = [];
  let renderer;
  let resolveAwsStatus;
  let resolveAwsReport;
  let resolveTencentDrilldown;
  const json = (data) => ({ ok: true, json: async () => data });
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    const { pathname, searchParams } = parsed;
    if (searchParams.get("account_id") === awsId) {
      if (pathname.endsWith("/status")) return new Promise((resolve) => { resolveAwsStatus = resolve; });
      if (pathname.endsWith("/machine-report")) return new Promise((resolve) => { resolveAwsReport = resolve; });
      const exact = searchParams.has("machine_id");
      return json({ ...dates, available: true, items: exact ? [awsItem] : awsItems,
        ...(exact && { interval_summary: { ...awsItem, days_with_facts: 2 } }),
      });
    }
    if (pathname.endsWith("/machine-report")) return json({ ...reportData, ...dates, items: [tencentItem],
      metrics: { cpu: { avg: 61, machines: 1 }, memory: { avg: 33, machines: 1 } },
    });
    if (searchParams.get("page_size") === "31") return new Promise((resolve) => { resolveTencentDrilldown = resolve; });
    return response(url);
  };
  try {
    const content = () => JSON.stringify(renderer.toJSON());
    const location = () => text(renderer.root.findByProps({ id: "location" }));
    const change = (label, value) => act(async () => field(renderer, label).props.onChange({ target: { value } }));
    const dateQuery = `start_date=${dates.start_date}&end_date=${dates.end_date}`;
    await act(async () => { renderer = mountUtilization(`/utilization?${dateQuery}&machine_id=old-node&region=old-region&cluster_id=old-cluster&resource_class=tke_native&label_key=repo&label_value=old-repo&group_by=repo`); });
    assert.deepEqual(field(renderer, "Account").findAllByType("option").map(text), [
      `Tencent CICD · ${tencentId}`, `AWS qa-infra-dev · ${awsId}`, `Azure Dev · ${azureAccount.account_id}`,
    ]);
    await act(async () => renderer.root.findByProps({ className: "utilization-report__dot" }).props.onClick());
    assert.match(content(), /Machine daily detail · np-actual-machine/);
    const switchIndex = requests.length;
    await change("Account", awsId);
    assert.equal(location(), `/utilization?account_id=${awsId}&${dateQuery}`);
    assert.deepEqual(requests.slice(switchIndex).map((url) => url.pathname), ["/api/v1/utilization/status"]);
    assert.equal(requests.at(-1).searchParams.get("account_id"), awsId);
    assert.equal(field(renderer, "Start").props.value, dates.start_date);
    assert.equal(field(renderer, "End").props.value, dates.end_date);
    assert.match(content(), /Loading/);
    assert.doesNotMatch(content(), /61\.0%|Task backlog|Workload business labels|np-actual-machine|Utilization is not ready/);
    for (const path of ["/ci-status", "/cost"]) {
      const link = renderer.root.findAllByType("a").find((node) => node.props.href.startsWith(`${path}?`));
      assert.doesNotMatch(link.props.href, /account_id|old-region|old-node/);
    }

    await act(async () => resolveAwsStatus(json(awsStatus)));
    const awsRequests = requests.slice(switchIndex + 1);
    assert.deepEqual(awsRequests.map((url) => url.pathname).sort(), ["/api/v1/utilization/daily", "/api/v1/utilization/machine-report"]);
    for (const url of awsRequests) {
      assert.equal(url.searchParams.get("account_id"), awsId);
      for (const [key, value] of Object.entries(dates)) assert.equal(url.searchParams.get(key), value);
      for (const detail of ["machine_id", "region", "cluster_id", "resource_class", "label_key", "label_value", "group_by"]) {
        assert.ok(!url.searchParams.has(detail), detail);
      }
    }
    assert.equal(field(renderer, "Start").props.value, dates.start_date);
    assert.equal(field(renderer, "End").props.value, dates.end_date);
    assert.deepEqual(field(renderer, "Machine class").findAllByType("option").map((option) => option.props.value), ["", "ec2"]);
    assert.doesNotMatch(content(), /61\.0%|CPU × Memory|Cluster ID|Label key|Task backlog|Pod collection|one-minute|No cluster \(CVM\)/);
    assert.match(content(), /CloudWatch daily mean and maximum/);
    assert.doesNotMatch(content(), /Apply filters|EC2 start|Instance-day results/);
    const table = machineTable(renderer);
    assert.match(table.findAllByType("th").find((header) => text(header) === "Duration").props.title, /not CloudWatch measurement coverage/);
    assert.deepEqual(table.findByType("tbody").findAllByType("tr").map((row) => row.findAllByType("td").slice(3).map(text)), [
      ["N/A", "0.0%", "56.7%", "N/A", "N/A"],
      ["1.3 h", "12.3%", "31.3%", "N/A", "N/A"],
      ["1 min", "12.3%", "31.3%", "N/A", "N/A"],
      ["N/A", "N/A", "N/A", "N/A", "N/A"],
    ]);

    await act(async () => resolveAwsReport(json({ ...reportData, ...dates, items: [{ ...awsItem, status: null }],
      metrics: { cpu: { avg: 0, machines: 1 }, memory: { avg: null, machines: 0 } },
      daily_trend: [
        { usage_date: dates.start_date, metrics: { cpu: { avg: 0, machines: 1 } } },
        { usage_date: dates.end_date, metrics: { cpu: { avg: 8.08, machines: 1 } } },
      ],
    })));
    const report = renderer.root.findByProps({ "aria-label": "Machine utilization report" });
    assert.deepEqual(report.findAllByProps({ className: "stat-card__value" }).map(text), ["0.0%", "N/A"]);
    const trend = report.findByProps({ "aria-label": "Fleet daily CPU trend" });
    const awsTooltip = report.findByProps({ ariaLabel: "Fleet daily CPU trend" }).props.tooltipLabelFormatter;
    assert.equal(awsTooltip("2026-11-20"), "2026-11-20 · 1 observed machines");
    assert.equal(awsTooltip("2026-11-21"), "2026-11-21 · No observation");
    const yTicks = trend.findAllByProps({ className: "chart-axis-label" }).map(text);
    assert.deepEqual(yTicks, ["0.0%", "2.5%", "5.0%", "7.5%", "10.0%"]);
    assert.equal(trend.findAllByType("polyline").length, 2, "observed zero is plotted and the missing day breaks the line");
    assert.match(text(report), /machines observed that day, weighted equally/);
    await change("Machine class", "ec2");
    await change("Machine ID", awsItem.machine_id);
    assert.equal(requests.at(-1).searchParams.get("resource_class"), "ec2");
    assert.match(text(renderer.root.findByProps({ "aria-label": "Machine interval summary" })), /Observed CPU days: 1.*Mean 0\.00% · Peak 56\.70% · Duration: N\/A/);
    await act(async () => resolveTencentDrilldown(json({ available: true, items: [tencentItem] })));
    assert.doesNotMatch(content(), /np-actual-machine/);

    const backIndex = requests.length;
    await change("Account", tencentId);
    assert.equal(location(), `/utilization?account_id=${tencentId}&${dateQuery}`);
    assert.equal(renderer.root.findByProps({ className: "utilization-report__dot" }).props["aria-pressed"], false);
    assert.ok(requests.slice(backIndex).every((url) => url.searchParams.get("account_id") === tencentId
      && !url.searchParams.has("machine_id") && url.searchParams.get("page_size") !== "31"));
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("machine interval summary is scoped by cluster and stays separate from paged day detail", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async (url) => {
    const params = new URL(url, "http://localhost").searchParams;
    if (!params.has("machine_id")) return response(url);
    const scoped = params.get("cluster_id") === "cls-example";
    const secondPage = params.get("page") === "2";
    return response(url, {
      ...machineData, start_date: "2026-11-16", end_date: "2026-11-24",
      ...(secondPage ? { has_more: false, items: [] } : {}),
      interval_summary: scoped ? {
        account_id: "100050658403", machine_id: "np-actual-machine", region: "ap-beijing", cluster_id: "cls-example",
        days_with_facts: 2, metrics: { cpu: { avg: 31.25, peak: 81.12, sample_minutes: 29 }, memory: missingMachineMetric },
      } : { reason: "ambiguous_machine" },
    });
  };
  const overview = () => renderer.root.findAllByProps({ "aria-label": "Machine interval summary" });
  try {
    await act(async () => { renderer = mountUtilization(); });
    assert.equal(overview().length, 0);
    await act(async () => field(renderer, "Machine ID").props.onChange({ target: { value: "np-actual-machine" } }));
    assert.match(JSON.stringify(renderer.toJSON()), /More than one physical machine matches/);
    assert.equal(overview().length, 0);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Machine utilization" }).length, 1);

    await act(async () => field(renderer, "Cluster ID").props.onChange({ target: { value: "cls-example" } }));
    const summaryText = () => overview()[0].findAllByType("p").map(text).join(" | ");
    const summary = summaryText();
    assert.match(summary, /np-actual-machine.*ap-beijing.*cls-example/);
    assert.match(summary, /2026-11-16.*2026-11-24.*Days with facts: 2.*weight daily values by billed minutes or.*observed minutes/);
    assert.match(summary, /CPU: Mean 31\.25% · Peak 81\.12% · Duration: 0\.5 h/);
    assert.match(summary, /Memory: Mean N\/A · Peak N\/A · Duration: 0\.0 h/);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Machine utilization" }).length, 1);

    await act(async () => loadMore(renderer).props.onClick());
    assert.equal(summaryText(), summary);
    assert.deepEqual(machineIds(renderer), ["np-actual-machine"], "an empty last page does not clear prior rows");
    assert.equal(renderer.root.findAllByProps({ className: "donut-card__action" }).length, 0);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Workload utilization" }).length, 1);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("machine metadata opens lazily for the clicked Tencent machine-day and preserves missing values", async () => {
  const originalFetch = globalThis.fetch;
  const first = machineData.items[0];
  const second = { ...first, usage_date: "2026-11-24" };
  const details = { ...machineData, items: [first, second] };
  const queries = [];
  let renderer;
  let finishMetadata;
  let focusCalls = 0;
  let showModalCalls = 0;
  const dialog = () => renderer.root.findByType("dialog");
  const open = (index) => act(async () => machineMetadataButtons(renderer)[index].props.onClick({
    currentTarget: { focus: () => focusCalls++ },
  }));
  globalThis.fetch = async (url) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    if (pathname !== "/api/v1/utilization/machine-metadata") return response(url, details);
    queries.push(Object.fromEntries(searchParams));
    const result = (tags) => ({ ok: true, json: async () => ({ available: true, source: "tencent_billing", name: null, tags }) });
    if (searchParams.get("usage_date") === second.usage_date) return result([]);
    return new Promise((resolve) => {
      finishMetadata = () => resolve(result([{ key: "owner", values: ["CI", "QA"] }]));
    });
  };
  const expectedQuery = {
    account_id: tencentAccount.account_id, usage_date: first.usage_date, region: first.region,
    cluster_id: first.cluster_id, machine_id: first.machine_id,
  };
  try {
    await act(async () => {
      renderer = mountUtilization(undefined, { createNodeMock: ({ type }) => type === "dialog"
        ? { showModal() { this.open = true; showModalCalls++; } } : null });
    });
    assert.deepEqual(queries, []);
    assert.equal(renderer.root.findAllByType("dialog").length, 0);
    await open(0);
    assert.deepEqual(queries, [expectedQuery]);
    assert.equal(focusCalls, 1);
    assert.equal(showModalCalls, 1);
    assert.equal(dialog().props["aria-label"], "Machine metadata");
    assert.match(text(dialog()), /Loading machine metadata/);
    await act(async () => finishMetadata());
    assert.match(text(dialog()), /Account 100050658403 · 2026-11-23 Beijing · tke_native · ap-beijing · cls-example/);
    assert.match(text(dialog()), /Name: Not recorded.*Tencent billing tags.*not Kubernetes Node labels/);
    assert.equal(text(dialog().findByType("dt")), "owner");
    assert.deepEqual(dialog().findByType("dd").children.map(text), ["CI", "QA"]);
    assert.equal(dialog().findByType("form").props.method, "dialog");
    assert.equal(text(dialog().findByType("button")), "Close");
    await act(async () => dialog().props.onClose());
    assert.equal(renderer.root.findAllByType("dialog").length, 0);
    assert.equal(queries.length, 1);

    await open(1);
    assert.deepEqual(queries[1], { ...expectedQuery, usage_date: second.usage_date });
    assert.match(text(dialog()), /Name: Not recorded.*No billing tags recorded/);
    assert.equal(dialog().findAllByType("dt").length, 0);
    assert.deepEqual(machineIds(renderer), [first.machine_id, second.machine_id]);
    assert.equal(text(loadMore(renderer)), "Load more");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("AWS machine metadata omits the empty cluster and distinguishes recorded names, unavailable data and request failure", async () => {
  const originalFetch = globalThis.fetch;
  const item = { ...machineData.items[0], machine_id: "i-aws", region: "us-west-2", cluster_id: "", resource_class: "ec2" };
  const queries = [];
  let renderer;
  let metadata = {
    available: true, source: "aws_billing", name: "qa-runner", tags: [{ key: "Name", values: ["qa-runner"] }],
  };
  const dialog = () => renderer.root.findByType("dialog");
  const open = () => act(async () => machineMetadataButtons(renderer)[0].props.onClick({ currentTarget: { focus() {} } }));
  const close = () => act(async () => dialog().props.onClose());
  globalThis.fetch = async (url) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    if (pathname !== "/api/v1/utilization/machine-metadata") {
      return response(url, { ...machineData, items: [item] }, workloadData, { ...readyStatus, ...awsAccount });
    }
    queries.push(Object.fromEntries(searchParams));
    if (metadata instanceof Error) throw metadata;
    return { ok: true, json: async () => metadata };
  };
  try {
    await act(async () => { renderer = mountUtilization(`/utilization?account_id=${awsAccount.account_id}`); });
    assert.deepEqual(queries, []);
    await open();
    assert.deepEqual(queries, [{
      account_id: awsAccount.account_id, usage_date: item.usage_date, region: item.region, machine_id: item.machine_id,
    }]);
    assert.match(text(dialog()), /Name: qa-runner.*AWS billing tags/);
    assert.equal(dialog().findAllByProps({ "aria-label": "Tencent monitoring" }).length, 0);
    await close();

    metadata = { available: false, reason: "machine_not_found" };
    await open();
    assert.match(text(dialog()), /Machine metadata unavailable\. No matching machine/);
    assert.doesNotMatch(text(dialog()), /qa-runner|No billing tags recorded/);
    await close();

    metadata = new Error("Network is offline");
    await open();
    assert.match(text(dialog().findByProps({ role: "alert" })), /Could not load machine metadata: Network is offline/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const metadataState of ["loading", "unavailable", "failed"]) {
  test(`AWS monitoring uses the clicked machine-day even when metadata is ${metadataState}`, async () => {
    const originalFetch = globalThis.fetch;
    const item = {
      ...machineData.items[0], machine_id: "i-00ffd835ba318421f", region: "ap-southeast-2",
      resource_class: "ec2", cluster_id: "",
    };
    let renderer;
    globalThis.fetch = async (url) => {
      if (new URL(url, "http://localhost").pathname.endsWith("/machine-metadata")) {
        if (metadataState === "loading") return new Promise(() => {});
        if (metadataState === "failed") throw new Error("Network is offline");
        return jsonResponse({ available: false, reason: "machine_not_found" });
      }
      return response(url, { ...machineData, items: [{ ...item, usage_date: "2026-11-22" }, item] },
        workloadData, { ...readyStatus, ...awsAccount });
    };
    try {
      await act(async () => { renderer = mountUtilization(`/utilization?account_id=${awsAccount.account_id}`); });
      await act(async () => machineMetadataButtons(renderer)[1].props.onClick({ currentTarget: { focus() {} } }));
      const dialog = renderer.root.findByType("dialog");
      const section = dialog.findByProps({ "aria-label": "AWS monitoring" });
      const link = section.findByType("a");
      const url = new URL(link.props.href);
      const graph = JSON.parse(new URLSearchParams(url.hash.slice("#metricsV2:".length)).get("graph"));
      assert.equal(text(link), "View this day's monitoring");
      assert.equal(link.props.target, "_blank");
      assert.equal(link.props.rel, "noopener noreferrer");
      assert.equal(link.props.onClick, undefined, "AWS navigation does not write the clipboard");
      assert.equal(url.origin, "https://ap-southeast-2.console.aws.amazon.com");
      assert.equal(graph.metrics[0][3], item.machine_id);
      assert.equal(graph.start, "2026-11-22T16:00:00.000Z");
      assert.equal(graph.end, "2026-11-23T16:00:00.000Z");
      assert.match(text(section), /Use AWS account 946646677266/);
      assert.match(text(section), /Beijing day.*UTC/);
      assert.equal(dialog.findAllByProps({ "aria-label": "Tencent monitoring" }).length, 0);
      assert.match(text(dialog), metadataState === "loading" ? /Loading machine metadata/
        : metadataState === "failed" ? /Could not load machine metadata/ : /Machine metadata unavailable/);
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

test("CVM monitoring uses the clicked row's day and is available while metadata is loading", async () => {
  const originalFetch = globalThis.fetch;
  const item = { ...machineData.items[0], machine_id: "ins-example", resource_class: "cvm", cluster_id: "" };
  let renderer;
  globalThis.fetch = async (url) => new URL(url, "http://localhost").pathname.endsWith("/machine-metadata")
    ? new Promise(() => {}) : response(url, { ...machineData, items: [item] });
  try {
    await act(async () => { renderer = mountUtilization(); });
    await act(async () => machineMetadataButtons(renderer)[0].props.onClick({ currentTarget: { focus() {} } }));
    const dialog = renderer.root.findByType("dialog");
    assert.match(text(dialog), /Loading machine metadata/);
    const link = dialog.findByType("a");
    const url = new URL(link.props.href);
    assert.equal(text(link), "View this day's monitoring");
    assert.equal(link.props.target, "_blank");
    assert.equal(link.props.rel, "noopener noreferrer");
    assert.equal(link.props.onClick, undefined, "CVM navigation does not write the clipboard");
    assert.equal(url.searchParams.get("instanceId"), item.machine_id);
    assert.equal(url.searchParams.get("from"), `${item.usage_date}T00:00:00+08:00`);
    assert.equal(url.searchParams.get("to"), `${item.usage_date}T23:59:59+08:00`);
    assert.match(text(dialog), /Use Tencent Cloud account 100050658403/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const clipboard of ["success", "rejected", "missing", "throws"]) {
  test(`TKE monitoring copies only on click and keeps the entry link when clipboard is ${clipboard}`, async () => {
    const originalFetch = globalThis.fetch;
    const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
    const writes = [];
    let renderer;
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      clipboard: clipboard === "missing" ? undefined : { writeText(value) {
        writes.push(value);
        if (clipboard === "throws") throw new Error("Clipboard unavailable");
        return clipboard === "rejected" ? Promise.reject(new Error("Permission denied")) : Promise.resolve();
      } },
    } });
    globalThis.fetch = async (url) => new URL(url, "http://localhost").pathname.endsWith("/machine-metadata")
      ? jsonResponse({ available: false, reason: "machine_not_found" }) : response(url);
    try {
      await act(async () => { renderer = mountUtilization(); });
      await act(async () => machineMetadataButtons(renderer)[0].props.onClick({ currentTarget: { focus() {} } }));
      const dialog = renderer.root.findByType("dialog");
      const link = dialog.findByType("a");
      const href = link.props.href;
      assert.match(text(dialog), /Machine metadata unavailable/);
      assert.equal(text(link), "Copy node ID and open TKE monitoring");
      assert.equal(link.props.target, "_blank");
      assert.equal(link.props.rel, "noopener noreferrer");
      assert.deepEqual(Object.fromEntries(new URL(href).searchParams), { rid: "8", clusterId: "cls-example" });
      assert.match(text(dialog), /Paste the node ID.*2026-11-23 \(Beijing\) manually.*Nodes no longer in the list cannot be selected here/);
      assert.deepEqual(writes, [], "opening metadata does not access the clipboard");
      let prevented = false;
      await act(async () => { await link.props.onClick({ preventDefault() { prevented = true; } }); });
      assert.equal(prevented, false, "navigation does not wait for or depend on clipboard permission");
      assert.equal(dialog.findByType("a").props.href, href);
      assert.deepEqual(writes, clipboard === "missing" ? [] : [machineData.items[0].machine_id]);
      if (clipboard === "success") assert.match(dialog.findAllByProps({ role: "status" }).map(text).join(" "), /Node ID copied/);
      else assert.match(text(dialog.findByProps({ role: "alert" })), /Could not copy the node ID\. Copy np-actual-machine manually/);
      await act(async () => link.props.onAuxClick({ button: 2 }));
      assert.deepEqual(writes, clipboard === "missing" ? [] : [machineData.items[0].machine_id], "context menu alone must not copy");
      await act(async () => link.props.onAuxClick({ button: 1 }));
      assert.deepEqual(writes, clipboard === "missing" ? [] : [machineData.items[0].machine_id, machineData.items[0].machine_id], "middle-click copies too");
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
      if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
      else delete globalThis.navigator;
    }
  });
}

test("unsupported Tencent regions do not produce a misleading monitoring link", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async (url) => response(url, {
    ...machineData, items: [{ ...machineData.items[0], region: "ap-unknown" }],
  });
  try {
    await act(async () => { renderer = mountUtilization(); });
    await act(async () => machineMetadataButtons(renderer)[0].props.onClick({ currentTarget: { focus() {} } }));
    const dialog = renderer.root.findByType("dialog");
    assert.equal(dialog.findAllByType("a").length, 0);
    assert.match(text(dialog), /Monitoring link unavailable for this machine identity or region/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const account of [tencentAccount, awsAccount]) {
  test(`${account.vendor} uses its own review badge label and only marks API candidates`, async () => {
    const originalFetch = globalThis.fetch;
    let renderer;
    const isAws = account.vendor === "aws";
    const details = { ...machineData, items: [true, false].map((review_candidate, index) => ({
      ...machineData.items[0], machine_id: `test-${index}`, review_candidate,
    })) };
    globalThis.fetch = async (url) => response(url, details, workloadData, { ...readyStatus, ...account });
    try {
      await act(async () => { renderer = mountUtilization(`/utilization?account_id=${account.account_id}`); });
      const rows = machineTable(renderer).findAllByType("tr").slice(1);
      const badges = (row) => row.findAllByProps({ className: "status-pill status-pill--low-cpu" }).map(text);
      assert.deepEqual(badges(rows[0]), [isAws ? "Low CPU" : "Low CPU & Memory"]);
      assert.deepEqual(badges(rows[1]), []);
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

test("machine Load more keeps prior rows visible and appends the next API page", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  let finishPage;
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    if (parsed.searchParams.get("kind") === "machine" && parsed.searchParams.get("page") === "2") {
      return new Promise((resolve) => { finishPage = resolve; });
    }
    return response(url, { ...machineData, review_summary: {
      machines: 38, machine_days: 48, assessable_days: 5, selected_days: 30, avg_machines_per_day: 8,
      total_machines: 60, total_machine_days: 120, assessable_machine_days: 100, recorded_days: 6,
      avg_total_machines_per_day: 20,
      daily_counts: [
        { usage_date: "2026-11-18", total_machines: 10, flagged_machines: 0, assessable_machines: 0 },
        { usage_date: "2026-11-19", total_machines: 22, flagged_machines: 10, assessable_machines: 20 },
        { usage_date: "2026-11-20", total_machines: 22, flagged_machines: 10, assessable_machines: 20 },
        { usage_date: "2026-11-21", total_machines: 22, flagged_machines: 10, assessable_machines: 20 },
        { usage_date: "2026-11-22", total_machines: 22, flagged_machines: 10, assessable_machines: 20 },
        { usage_date: "2026-11-23", total_machines: 22, flagged_machines: 8, assessable_machines: 20 },
      ],
    } });
  };
  try {
    await act(async () => { renderer = mountUtilization(); });
    const reviewSummary = () => renderer.root.findByProps({ "aria-label": "Machine review summary" });
    assert.deepEqual(reviewSummary().findAllByProps({ className: "stat-card__value" }).map(text), ["38 / 60", "8 / 20"]);
    assert.match(text(reviewSummary()), /100 of 120 recorded machine-days had paired CPU and memory measurements/);
    assert.match(text(reviewSummary()), /6 of 30 selected Beijing days had stored rows/);
    assert.match(text(reviewSummary()), /same recorded dates/);
    assert.match(text(reviewSummary()), /Unrecorded dates are not zero machines/);
    const daily = reviewSummary().findByType("details");
    assert.equal(text(daily.findByType("summary")), "Daily flagged / total machines");
    assert.deepEqual(daily.findByType("tbody").findAllByType("tr").map((row) => row.findAllByType("td").map(text)), [
      ["2026-11-18", "N/A / 10"], ["2026-11-19", "10 / 22"], ["2026-11-20", "10 / 22"],
      ["2026-11-21", "10 / 22"], ["2026-11-22", "10 / 22"], ["2026-11-23", "8 / 22"],
    ]);
    assert.doesNotMatch(text(reviewSummary()), /Suggested review window|business days|formal SLA/);
    assert.equal(requests.find((url) => url.searchParams.get("kind") === "machine").searchParams.get("include_review_summary"), "true");
    assert.deepEqual(machineIds(renderer), ["np-actual-machine"]);
    assert.equal(text(loadMore(renderer)), "Load more");
    assert.deepEqual(renderer.root.findAllByProps({ className: "panel__actions" })
      .filter((node) => text(node).includes("Page")).map(text), ["PreviousPage 1Next"], "only workload keeps the pager");
    const requestCount = requests.length;
    await act(async () => loadMore(renderer).props.onClick());
    assert.equal(requests.length, requestCount + 1, "load more does not refetch the fleet or workload");
    assert.deepEqual(Object.fromEntries(requests.at(-1).searchParams), {
      kind: "machine", start_date: "2026-10-26", end_date: "2026-11-24", account_id: tencentAccount.account_id, focus_only: "false", page: "2", page_size: "50",
    });
    assert.equal(loadMore(renderer).props.disabled, true);
    assert.equal(machineTable(renderer).props["aria-busy"], true);
    assert.deepEqual(machineIds(renderer), ["np-actual-machine"]);
    await act(async () => finishPage(response("/daily?kind=machine", {
      ...machineData, has_more: false, items: [{ ...machineData.items[0], machine_id: "second-machine" }],
    })));
    assert.deepEqual(machineIds(renderer), ["np-actual-machine", "second-machine"]);
    assert.deepEqual(reviewSummary().findAllByProps({ className: "stat-card__value" }).map(text), ["38 / 60", "8 / 20"], "summary is not page-local");
    assert.equal(renderer.root.findAllByProps({ className: "donut-card__action" }).length, 0);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const account of [tencentAccount, awsAccount]) {
  test(`${account.vendor} focus filter resets accumulated pages, ignores stale responses, and preserves all-scope summaries`, async () => {
    const originalFetch = globalThis.fetch;
    const requests = [];
    const summary = {
      machines: 1, machine_days: 1, assessable_days: 2, selected_days: 30, avg_machines_per_day: 0.5,
      total_machines: 3, total_machine_days: 4, assessable_machine_days: 3, recorded_days: 2,
      avg_total_machines_per_day: 2,
      daily_counts: [
        { usage_date: "2026-11-22", total_machines: 2, flagged_machines: 0, assessable_machines: 1 },
        { usage_date: "2026-11-23", total_machines: 2, flagged_machines: 1, assessable_machines: 2 },
      ],
    };
    let renderer;
    let finishPage;
    let finishFocus;
    globalThis.fetch = async (url) => {
      const params = new URL(url, "http://localhost").searchParams;
      if (params.get("kind") !== "machine") return response(url, machineData, workloadData, { ...readyStatus, ...account });
      requests.push(params);
      const details = { ...machineData, start_date: "2026-10-26", end_date: "2026-11-24", review_summary: summary,
        interval_summary: { ...machineData.items[0], days_with_facts: 2 },
      };
      if (params.get("page") === "2") return new Promise((resolve) => { finishPage = () => resolve(response(url, {
        ...details, has_more: false, items: [{ ...machineData.items[0], machine_id: "stale-second-page" }],
      })); });
      if (params.get("focus_only") === "true" && !params.has("sort_by")) {
        return new Promise((resolve) => { finishFocus = () => resolve(response(url, { ...details, has_more: false, items: [] })); });
      }
      return response(url, details);
    };
    const toggle = () => renderer.root.findByProps({ "aria-label": "Focus only" });
    const cards = () => renderer.root.findByProps({ "aria-label": "Machine review summary" })
      .findAllByProps({ className: "stat-card__value" }).map(text);
    const interval = () => text(renderer.root.findByProps({ "aria-label": "Machine interval summary" }));
    try {
      await act(async () => { renderer = mountUtilization(`/utilization?account_id=${account.account_id}&machine_id=np-actual-machine`); });
      const originalInterval = interval();
      assert.equal(toggle().props["aria-pressed"], false);
      assert.equal(text(toggle()), "Focus only: off");
      assert.equal(requests.at(-1).get("focus_only"), "false");
      assert.deepEqual(cards(), ["1 / 3", "0.5 / 2"]);
      const focusRule = account.vendor === "aws"
        ? "Duration > 2 hours and Max CPU < 1%."
        : "Duration > 2 hours, Max CPU < 1%, and Max Memory < 10%.";
      assert.ok(renderer.root.findByType("main").findAllByType("p").map(text).includes(focusRule));
      await act(async () => loadMore(renderer).props.onClick());
      const stalePage = finishPage;
      await act(async () => toggle().props.onClick());
      assert.equal(toggle().props["aria-pressed"], true);
      assert.equal(text(toggle()), "Focus only: on");
      assert.deepEqual(["focus_only", "page", "include_review_summary"].map((key) => requests.at(-1).get(key)), ["true", "1", "true"]);
      assert.deepEqual(machineIds(renderer), [], "unfocused rows clear immediately");
      assert.deepEqual(cards(), ["1 / 3", "0.5 / 2"], "cards remain visible while focus loads");
      assert.equal(interval(), originalInterval, "interval summary stays in the original scope while focus loads");
      await act(async () => stalePage());
      assert.deepEqual(machineIds(renderer), []);
      await act(async () => finishFocus());
      assert.equal(renderer.root.findAllByProps({ "aria-label": "Machine utilization" }).length, 0);
      assert.match(text(renderer.root.findByType("main")), /No machines match the focus rule for these dates and filters\./);
      assert.doesNotMatch(text(renderer.root.findByType("main")), /No machine facts for these dates and filters/);
      assert.deepEqual(cards(), ["1 / 3", "0.5 / 2"], "an empty focused result does not shrink the denominator");
      assert.equal(interval(), originalInterval, "interval summary remains visible without focused rows");
      await act(async () => toggle().props.onClick());
      assert.equal(toggle().props["aria-pressed"], false);
      assert.equal(text(toggle()), "Focus only: off");
      assert.deepEqual(machineIds(renderer), ["np-actual-machine"]);
      await act(async () => loadMore(renderer).props.onClick());
      await act(async () => finishPage());
      assert.deepEqual(machineIds(renderer), ["np-actual-machine", "stale-second-page"]);
      await act(async () => toggle().props.onClick());
      assert.equal(requests.at(-1).get("page"), "1");
      const staleFocus = finishFocus;
      await act(async () => toggle().props.onClick());
      await act(async () => staleFocus());
      assert.deepEqual(machineIds(renderer), ["np-actual-machine"], "a late focused response cannot replace the unfiltered rows");
      await act(async () => machineTable(renderer).findByProps({ "aria-label": "Sort Max CPU descending" }).props.onClick());
      await act(async () => toggle().props.onClick());
      assert.deepEqual(["focus_only", "page", "sort_by"].map((key) => requests.at(-1).get(key)), ["true", "1", "cpu_peak"]);
      await act(async () => loadMore(renderer).props.onClick());
      assert.deepEqual(["focus_only", "page", "sort_by"].map((key) => requests.at(-1).get(key)), ["true", "2", "cpu_peak"]);
      const staleFocusedPage = finishPage;
      await act(async () => field(renderer, "Start").props.onChange({ target: { value: "2026-11-20" } }));
      assert.equal(requests.at(-1).get("page"), "1");
      await act(async () => staleFocusedPage());
      assert.deepEqual(machineIds(renderer), ["np-actual-machine"], "date scope cannot append the prior focused page");
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

for (const recorded of [true, false]) {
  test(`missing required measurements keeps total counts visible (${recorded ? "recorded" : "empty"} scope)`, async () => {
    const originalFetch = globalThis.fetch;
    let renderer;
    const summary = {
      machines: 0, machine_days: 0, assessable_days: 0, selected_days: 30,
      avg_machines_per_day: recorded ? 0 : null, total_machines: recorded ? 2 : 0,
      total_machine_days: recorded ? 2 : 0, assessable_machine_days: 0, recorded_days: recorded ? 1 : 0,
      avg_total_machines_per_day: recorded ? 2 : null,
      daily_counts: recorded ? [{ usage_date: "2026-11-23", total_machines: 2, flagged_machines: 0, assessable_machines: 0 }] : [],
    };
    globalThis.fetch = async (url) => response(url, { ...machineData, items: [], review_summary: summary });
    try {
      await act(async () => { renderer = mountUtilization(); });
      const section = renderer.root.findByProps({ "aria-label": "Machine review summary" });
      assert.deepEqual(section.findAllByProps({ className: "stat-card__value" }).map(text), recorded ? ["N/A / 2", "N/A / 2"] : ["N/A / 0", "N/A / N/A"]);
      assert.match(text(section), /No observations with all required metrics/);
      assert.deepEqual(section.findByType("tbody").findAllByType("tr").map((row) => row.findAllByType("td").map(text)), recorded ? [["2026-11-23", "N/A / 2"]] : []);
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

test("machine CPU sort and filter scopes restart at page one and ignore late pages", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  let finishPage;
  let finishSortedPage;
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    const params = parsed.searchParams;
    requests.push(parsed);
    const isAws = params.get("account_id") === awsAccount.account_id;
    if (params.get("kind") !== "machine") {
      return response(url, machineData, workloadData, isAws ? { ...readyStatus, ...awsAccount } : readyStatus);
    }
    const machineId = isAws ? "aws-machine"
      : params.has("region") ? params.get("start_date") : "tencent-machine";
    const second = params.get("page") === "2";
    const result = response(url, { ...machineData, items: [{ ...machineData.items[0],
      machine_id: second ? `${machineId}-page-2` : machineId,
    }] });
    if (second) return new Promise((resolve) => { finishPage = () => resolve(result); });
    if (params.get("sort_by") === "cpu_avg" && params.get("sort_direction") === "desc") {
      return new Promise((resolve) => { finishSortedPage = () => resolve(result); });
    }
    return result;
  };
  const selectSort = (label) => act(async () => machineTable(renderer).findByProps({ "aria-label": label }).props.onClick());
  const load = () => act(async () => loadMore(renderer).props.onClick());
  const machineParams = () => requests.findLast((url) => url.searchParams.get("kind") === "machine").searchParams;
  const change = (label, value) => act(async () => field(renderer, label).props.onChange({ target: { value } }));
  try {
    await act(async () => { renderer = mountUtilization("/utilization?start_date=2026-11-20&end_date=2026-11-22"); });
    assert.ok(!machineParams().has("sort_by") && !machineParams().has("sort_direction"));
    assert.equal(machineTable(renderer).findAllByType("th").filter((th) => th.props["aria-sort"]).length, 0);
    await load();
    const staleUnsortedPage = finishPage;
    const beforeSort = requests.length;
    await selectSort("Sort Average CPU descending");
    assert.equal(requests.length, beforeSort + 1, "sorting does not refetch the fleet or workload");
    assert.deepEqual(["page", "sort_by", "sort_direction"].map((key) => machineParams().get(key)), ["1", "cpu_avg", "desc"]);
    const averageHeader = machineTable(renderer).findByProps({ "aria-sort": "descending" });
    assert.equal(averageHeader.props.title, "Daily CPU mean (source-provided or calculated over observed minutes)");
    assert.equal(text(averageHeader.findByProps({ "aria-hidden": "true" })), "↓");
    assert.deepEqual(machineIds(renderer), [], "old rows clear while the sorted page loads");
    await act(async () => staleUnsortedPage());
    assert.deepEqual(machineIds(renderer), []);
    await act(async () => finishSortedPage());
    assert.deepEqual(machineIds(renderer), ["tencent-machine"]);

    await selectSort("Sort Average CPU ascending");
    assert.equal(machineParams().get("sort_direction"), "asc");
    assert.equal(text(machineTable(renderer).findByProps({ "aria-sort": "ascending" }).findByProps({ "aria-hidden": "true" })), "↑");
    await selectSort("Sort Max CPU descending");
    assert.deepEqual(["page", "sort_by", "sort_direction"].map((key) => machineParams().get(key)), ["1", "cpu_peak", "desc"]);
    assert.equal(machineTable(renderer).findByProps({ "aria-sort": "descending" }).props.title, "Recorded daily CPU peak");
    assert.equal(machineTable(renderer).findAllByProps({ "aria-sort": "ascending" }).length, 0);
    await load();
    assert.deepEqual(["page", "sort_by", "sort_direction"].map((key) => machineParams().get(key)), ["2", "cpu_peak", "desc"]);
    await act(async () => finishPage());
    assert.deepEqual(machineIds(renderer), ["tencent-machine", "tencent-machine-page-2"]);

    await change("Region", "ap-hongkong");
    assert.deepEqual(["page", "region", "sort_by"].map((key) => machineParams().get(key)), ["1", "ap-hongkong", "cpu_peak"]);
    assert.deepEqual(machineIds(renderer), ["2026-11-20"]);
    await load();
    const staleDatePage = finishPage;
    await change("Start", "2026-11-21");
    assert.deepEqual(["page", "start_date", "sort_by"].map((key) => machineParams().get(key)), ["1", "2026-11-21", "cpu_peak"]);
    await act(async () => staleDatePage());
    assert.deepEqual(machineIds(renderer), ["2026-11-21"]);

    await load();
    const staleAccountPage = finishPage;
    await change("Account", awsAccount.account_id);
    assert.deepEqual(["page", "account_id"].map((key) => machineParams().get(key)), ["1", awsAccount.account_id]);
    await act(async () => staleAccountPage());
    assert.deepEqual(machineIds(renderer), ["aws-machine"]);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("failed machine request leaves workloads visible, and changed filters hide stale machine rows", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  let resolveMachine;
  globalThis.fetch = async (url) => {
    if (String(url).includes("kind=machine")) return new Promise((resolve) => { resolveMachine = resolve; });
    return response(url);
  };
  try {
    await act(async () => { renderer = mountUtilization(); });
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Workload utilization" }).length, 1);
    await act(async () => resolveMachine(response("/daily?kind=machine")));
    assert.match(JSON.stringify(renderer.toJSON()), /np-actual-machine/);
    await act(async () => field(renderer, "Machine class").props.onChange({ target: { value: "cvm" } }));
    assert.doesNotMatch(JSON.stringify(renderer.toJSON()), /np-actual-machine/);
    await act(async () => resolveMachine({ ok: false, status: 503, statusText: "Unavailable" }));
    assert.match(JSON.stringify(renderer.toJSON()), /503 Unavailable/);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Workload utilization" }).length, 1);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

for (const state of ["never enabled", "stopped", "draining", "retained history"]) {
  test(`Pod collection off: ${state}`, async () => {
    const originalFetch = globalThis.fetch;
    const requests = [];
    let renderer;
    const { active_contexts, workload_window, label_keys, ...machineStatus } = readyStatus;
    const history = state === "retained history";
    const draining = state === "draining";
    const stopped = state !== "never enabled";
    const status = {
      ...machineStatus, latest_machine_usage_date: null, pod_collection_enabled: false,
      pod_collection_stopped: stopped, workload_draining: draining, workload_history_available: history,
      ...(history || draining ? { workload_window, label_keys } : {}),
    };
    const workload = draining ? { ...workloadData, partial: true, items: [] } : {
      ...workloadData,
      items: [{ group_value: null, metrics: { cpu: { avg: 0, coverage: 1 }, memory: { avg: null, coverage: null } } }],
    };
    globalThis.fetch = async (url) => {
      requests.push(String(url));
      const group_by = new URL(url, "http://localhost").searchParams.get("group_by");
      return response(url, { ...machineData, items: [] }, { ...workload, group_by }, status);
    };
    try {
      await act(async () => { renderer = mountUtilization(); });
      const content = JSON.stringify(renderer.toJSON());
      assert.match(content, /Latest saved machine observation \(Beijing date\): .*None saved/);
      assert.match(content, stopped ? /Pod collection: .*stopped/ : /Pod collection: .*not enabled/);
      assert.match(content, draining ? /Task backlog: .*machines and Pods/ : /Task backlog: .*machines only/);
      assert.match(content, /No machine facts for these dates and filters/);
      assert.doesNotMatch(content, /Active Pod contexts/);
      assert.ok(requests.some((url) => url.includes("kind=machine")));
      const workloadRequest = requests.find((url) => url.includes("kind=workload"));
      assert.equal(Boolean(workloadRequest), history || draining);
      if (workloadRequest) assert.match(workloadRequest, /start_date=2026-11-16/);
      if (draining) {
        assert.match(content, /Still settling confirmed workload windows/);
        assert.match(content, /Partial data:.*Coverage shown is for settled windows only/);
        assert.match(content, /No retained workload statistics for these dates and labels/);
        assert.doesNotMatch(content, /Workload results are retained history|Mean 0\.0%/);
      } else if (history) {
        assert.match(content, /Workload results are retained history/);
        assert.match(content, /Workload dates within retention: .*2026-11-16/);
        await act(async () => field(renderer, "Group by label").props.onChange({ target: { value: "service" } }));
        const cells = renderer.root.findByProps({ "aria-label": "Workload utilization" }).findAllByType("td");
        assert.match(text(cells[0]), /service: \(unlabelled\)/);
        assert.equal(text(cells[1]), "Mean 0.0% · Coverage 100.0%");
        assert.equal(text(cells[2]), "Mean N/A · Coverage N/A");
      } else {
        assert.doesNotMatch(content, /Workload business labels|Group by label|Mean 0\.0%/);
      }
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}

for (const [reason, message] of Object.entries({
  query_too_large: /10,000 workload label-set rows/,
  missing_schema: /V3 utilization tables are not installed/,
  invalid_data: /Stored measurements are invalid/,
  pod_collection_disabled: /Pod collection is not enabled and no retained workload statistics are available/,
})) {
  test(`${reason} workload response is informative, not a partial or zero summary`, async () => {
    const originalFetch = globalThis.fetch;
    let renderer;
    const status = reason === "pod_collection_disabled"
      ? { ...readyStatus, pod_collection_enabled: false, workload_history_available: true } : readyStatus;
    globalThis.fetch = async (url) => response(url, machineData, { available: false, reason, items: [] }, status);
    try {
      await act(async () => { renderer = mountUtilization(); });
      assert.equal(renderer.root.findAllByProps({ "aria-label": "Workload utilization" }).length, 0);
      assert.equal(renderer.root.findAllByProps({ "aria-label": "Machine utilization" }).length, 1);
      const content = JSON.stringify(renderer.toJSON());
      assert.match(content, message);
      assert.doesNotMatch(content, /Partial data:/);
    } finally {
      await act(async () => renderer?.unmount());
      globalThis.fetch = originalFetch;
    }
  });
}
