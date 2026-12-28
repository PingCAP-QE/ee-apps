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
let DataSyncPage;
let helpers;
before(async () => {
  cacheDir = await mkdtemp("/tmp/ci-data-sync-vite-");
  server = await createServer({ root: process.cwd(), appType: "custom", logLevel: "silent", server: { middlewareMode: true }, cacheDir });
  ({ default: App } = await server.ssrLoadModule("/src/App.jsx"));
  ({ default: DataSyncPage } = await server.ssrLoadModule("/src/pages/DataSyncPage.jsx"));
  helpers = await server.ssrLoadModule("/src/lib/dataSync.js");
});
after(async () => { await server?.close(); if (cacheDir) await rm(cacheDir, { recursive: true, force: true }); });

const accessUrl = "/api/v1/utilization/access";
const syncUrl = "/api/v1/admin/data-sync";
const observedAt = "2026-12-28T08:00:00Z";
const json = (data) => ({ ok: true, json: async () => data });
const envelope = (section, rows, extra = {}) => ({ section, rows, observedAt, stale: false, partial: false, ...extra });
const run = (name, source = "scheduled", status = "success", extra = {}) => ({ name, source, status,
  startedAt: "2026-12-28T01:00:00Z", finishedAt: "2026-12-28T01:00:30Z", scheduledAt: source === "scheduled" ? "2026-12-28T01:00:00Z" : null,
  reason: null, ...extra });
const step = (name, label, runs = [], extra = {}) => ({ name, label, runs, status: "success", cron: "0 1 * * *", zone: "Etc/UTC", paused: false,
  active: false, nextAt: "2026-12-29T01:00:00Z", ...extra });
const catalog = [
  { key: "cost/tencent/100050658403", module: "Cloud Cost", name: "Tencent CICD", purpose: "Continuous integration", vendor: "Tencent", accountId: "100050658403" },
  { key: "utilization/aws/946646677266", module: "Cloud Utilization", name: "qa-infra-dev", purpose: "QA resources", vendor: "AWS", accountId: "946646677266" },
  { key: "ci/builds", module: "CI", name: "CI builds", purpose: "", vendor: "", accountId: "" },
  { key: "roster", module: "Roster", name: "Teams and employees", purpose: "", vendor: "", accountId: "" },
  { key: "cost/azure/prod-id", module: "Cloud Cost", name: "Azure Prod", purpose: "Production", vendor: "Azure", accountId: "prod-id" },
];
const execution = [
  { key: catalog[0].key, status: "failed", steps: [step("cost-insight-tencent-daily", "Sync and attribute costs", [run("manual-new", "manual"), run("scheduled-failed", "scheduled", "failed", { reason: "DeadlineExceeded" })], { status: "failed", active: true })] },
  { key: catalog[1].key, status: "paused", steps: [step("cost-insight-aws-ec2-daily-plan", "Plan collection", [], { paused: true, status: "paused", nextAt: null }), step("cost-insight-aws-ec2-daily-work", "Collect metrics", [], { paused: true, status: "paused", nextAt: null })] },
  { key: catalog[2].key, status: "success", steps: [step("ci-dashboard-sync-builds", "Sync builds", [run("build-success")]), step("ci-dashboard-refresh-build-derived", "Refresh derived build data", [run("derived-running", "unknown", "running", { finishedAt: null })], { status: "unknown", active: true })] },
  { key: catalog[3].key, status: "success", steps: [step("roster-sync", "Sync teams and employees", [run("roster-success")])] },
  { key: catalog[4].key, status: "excluded", steps: [] },
];
const progress = [
  { key: catalog[0].key, updatedThrough: "2026-12-24", summaryDate: "2026-12-25", attributionDate: "2026-12-24", publicationDate: null },
  { key: catalog[3].key, updatedThrough: "2026-12-27T19:00:00Z", employeesLastSeenAt: "2026-12-27T19:00:00Z", groupsLastSeenAt: "2026-12-27T20:00:00Z" },
];
const payload = { catalog, progress, execution };
function text(node) { return typeof node === "string" || typeof node === "number" ? String(node) : (node?.children || []).map(text).join(""); }
function LocationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return React.createElement("output", { id: "location", navigate }, `${location.pathname}${location.search}`);
}
function mountApp(entry = "/admin/data-sync") {
  return TestRenderer.create(React.createElement(MemoryRouter, { initialEntries: [entry] }, React.createElement(App), React.createElement(LocationProbe)));
}
const tableRows = (renderer) => renderer.root.findByProps({ "aria-label": "Data sync targets" }).findByType("tbody").findAllByType("tr").filter((row) => row.findAllByType("td").length);
const objectRow = (renderer, name) => tableRows(renderer).find((row) => text(row.findAllByType("td")[0]).includes(name));
const button = (renderer, label) => (renderer.root || renderer).findAllByType("button").find((node) => text(node) === label);
function mockFetch(requests, override) {
  return async (url, options) => {
    const parsed = new URL(url, "http://localhost");
    requests.push({ url: parsed, signal: options?.signal });
    if (override) { const response = override(parsed, options); if (response !== undefined) return response; }
    if (parsed.pathname === accessUrl) return json({ allowed: true });
    assert.equal(parsed.pathname, syncUrl, `unrelated request: ${url}`);
    const section = parsed.searchParams.get("section");
    return json(envelope(section, payload[section]));
  };
}

for (const [label, response] of [["denied", json({ allowed: false })], ["malformed", json({ allowed: "true" })], ["unavailable", { ok: false, status: 503, statusText: "Unavailable" }]]) {
  test(`${label}: direct route and both protected navigation entries stay closed`, async () => {
    const original = globalThis.fetch;
    const requests = [];
    let renderer;
    globalThis.fetch = async (url) => { requests.push(url); return response; };
    try {
      await act(async () => { renderer = mountApp("/admin/data-sync/?start_date=2026-01-01"); });
      assert.deepEqual(requests, [accessUrl]);
      const links = renderer.root.findAllByType("a").map(text);
      assert.ok(!links.includes("Resource Utilization") && !links.includes("Data Sync"));
      assert.match(text(renderer.root.findByType("main")), /This page requires Resource Utilization access\./);
      assert.equal(text(renderer.root.findByProps({ id: "location" })), "/admin/data-sync");
      assert.equal(renderer.root.findAllByType("select").length, 0);
    } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
  });
}

test("three sections load concurrently behind existing access, join only by key, and avoid unrelated APIs/date URLs", async () => {
  const original = globalThis.fetch;
  const requests = [];
  const pending = {};
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => {
    if (url.pathname === syncUrl) return new Promise((resolve) => { pending[url.searchParams.get("section")] = resolve; });
  });
  try {
    await act(async () => { renderer = mountApp("/admin/data-sync?repo=tidb&start_date=2026-01-01"); });
    assert.equal(requests.length, 4);
    assert.deepEqual(requests.slice(1).map(({ url }) => url.searchParams.get("section")).sort(), ["catalog", "execution", "progress"]);
    assert.equal(text(renderer.root.findByProps({ id: "location" })), "/admin/data-sync");
    assert.match(text(renderer.root.findByType("main")), /Loading sync targets/);
    await act(async () => pending.catalog(json(envelope("catalog", catalog))));
    assert.equal(tableRows(renderer).length, 5);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /Unknown status/);
    await act(async () => pending.execution(json(envelope("execution", [...execution].reverse()))));
    assert.match(text(objectRow(renderer, "Tencent CICD")), /Scheduled run failed.*Another run is active/);
    assert.match(text(objectRow(renderer, "Azure Prod")), /Excluded/);
    assert.match(text(objectRow(renderer, "qa-infra-dev")), /Paused/);
    assert.match(text(objectRow(renderer, "CI builds")), /Latest scheduled run of each step succeeded/);
    await act(async () => pending.progress(json(envelope("progress", [...progress].reverse()))));
    const cost = text(objectRow(renderer, "Tencent CICD"));
    assert.match(cost, /Tencent CICDContinuous integration100050658403.*Tencent/);
    assert.equal(text(objectRow(renderer, "Tencent CICD").findAllByType("td")[2]), "2026-12-24");
    assert.doesNotMatch(cost, /Attributed through|Purpose unspecified|Window|Latest observation/);
    assert.doesNotMatch(cost, /2026-12-25|cost-insight|0 1 \* \* \*|manual-new/);
    const roster = objectRow(renderer, "Teams and employees").findAllByType("td");
    assert.equal(text(roster[2]), "2026-12-28", "timestamp changes to Shanghai date, no time or explanatory copy in progress cell");
    assert.equal(text(objectRow(renderer, "CI builds").findAllByType("td")[2]), "—");
    assert.match(text(renderer.root.findByProps({ "aria-label": "Primary" })), /Resource Utilization.*Data Sync/);
    assert.match(text(renderer.root.findByType("main")), /Freshness not assessed.*Data lag —/);
    const before = requests.length;
    const disabled = renderer.root.findAllByType("button").filter((node) => node.props.disabled);
    assert.equal(disabled.length, 5);
    assert.ok(disabled.every((node) => node.props.onClick === undefined));
    assert.equal(requests.length, before, "disabled sync has no event or request");
    assert.ok(requests.every(({ url }) => url.pathname === syncUrl || url.pathname === accessUrl));
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("latest scheduled results stay separate from manual and historical failures", async () => {
  const original = globalThis.fetch;
  let renderer;
  const steps = ["Sync builds", "Refresh derived build data"].map((label, index) => step(`step-${index}`, label, [
    run(`manual-latest-${index}`, "manual", "failed", { startedAt: "2026-12-28T03:00:00Z", finishedAt: "2026-12-28T03:00:30Z" }),
    run(`scheduled-current-${index}`),
    run(`scheduled-previous-${index}`, "scheduled", "failed", { scheduledAt: "2026-12-27T01:00:00Z", startedAt: "2026-12-27T01:00:00Z", finishedAt: "2026-12-27T01:00:30Z" }),
  ]));
  globalThis.fetch = mockFetch([], (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, [catalog[2]]));
    if (section === "execution") return json(envelope(section, [{ key: catalog[2].key, status: "success", steps }]));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    const row = objectRow(renderer, "CI builds");
    assert.deepEqual([
      text(row.findAllByProps({ className: "ds-badge ds-success" })[0]),
      text(renderer.root.findByProps({ className: "ds-health-summary " }).findByType("h2")),
    ], ["✓Latest scheduled run of each step succeeded", "No failures in the latest scheduled results"]);
    const histories = row.findAllByProps({ className: "ds-history-track" });
    assert.equal(histories.length, 2);
    for (const history of histories) {
      const bars = history.findAllByType("button");
      assert.deepEqual(bars.map((bar) => [bar.props["data-source"], bar.props.className]), [
        ["scheduled", "ds-run ds-failed"], ["scheduled", "ds-run ds-success"], ["manual", "ds-run ds-failed"],
      ]);
      assert.match(bars[0].props["aria-label"], /Failed · Scheduled.*2026-12-27/);
      assert.match(bars[1].props["aria-label"], /Succeeded · Scheduled.*2026-12-28/);
      assert.match(bars[2].props["aria-label"], /Failed · Manual/);
      await act(async () => bars[0].props.onFocus());
      assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Failed · Scheduled.*2026-12-27/);
      await act(async () => bars[0].props.onBlur());
      await act(async () => bars[2].props.onFocus());
      assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Failed · Manual/);
      await act(async () => bars[2].props.onBlur());
    }
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("filters preserve global counts, groups collapse, and run evidence supports focus/click without requests", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests);
  try {
    await act(async () => { renderer = mountApp(); });
    const before = requests.length;
    const cost = objectRow(renderer, "Tencent CICD");
    const bars = cost.findAll((node) => node.type === "button" && node.props["data-source"]);
    assert.deepEqual(bars.map((bar) => bar.props["data-source"]), ["scheduled", "manual"], "oldest to newest");
    assert.deepEqual(bars.map(text), ["", "M"], "M is manual only");
    await act(async () => bars[0].props.onFocus());
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Failed · Scheduled.*Run timed out/);
    assert.ok(bars[0].props["aria-describedby"]);
    await act(async () => bars[0].props.onBlur());
    assert.equal(renderer.root.findAllByProps({ role: "tooltip" }).length, 0);
    await act(async () => bars[1].props.onClick());
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Succeeded · Manual/);
    await act(async () => bars[1].props.onKeyDown({ key: "Escape", stopPropagation() {} }));
    assert.equal(renderer.root.findAllByProps({ role: "tooltip" }).length, 0);
    const running = renderer.root.findAll((node) => node.type === "button" && node.props["data-source"] === "unknown");
    assert.equal(text(running[0]), "?");
    assert.match(running[0].props.className, /ds-running/);
    const cloudCostGroup = renderer.root.findAllByType("button").find((node) => node.props["aria-expanded"] === true && text(node).includes("Cloud Cost"));
    await act(async () => cloudCostGroup.props.onClick());
    assert.equal(tableRows(renderer).length, 3);
    assert.equal(cloudCostGroup.props["aria-expanded"], false);
    await act(async () => cloudCostGroup.props.onClick());
    const search = renderer.root.findByProps({ type: "search" });
    await act(async () => search.props.onChange({ target: { value: "100050658403" } }));
    assert.equal(tableRows(renderer).length, 1);
    assert.match(text(renderer.root.findByProps({ "aria-label": "Execution status counts for all targets" })), /Sync targets5/);
    assert.match(text(renderer.root.findByType("main")), /Showing 1 of 5 targets/);
    await act(async () => search.props.onChange({ target: { value: "not-found" } }));
    assert.match(text(renderer.root.findByType("main")), /No matching sync targets/);
    await act(async () => button(renderer, "Clear filters").props.onClick());
    const tab = renderer.root.findByProps({ "aria-label": "Filter by module" }).findAllByType("button").find((node) => text(node).startsWith("Resource Utilization"));
    await act(async () => tab.props.onClick());
    assert.equal(tableRows(renderer).length, 1);
    assert.equal(text(tableRows(renderer)[0].findAllByType("td")[2]), "—");
    assert.equal(requests.length, before);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("account rows omit missing purpose and keep abnormal objects first inside their module", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  const account = { ...catalog[0], key: "cost/aws/123", name: "First discovered healthy account", purpose: "", accountId: "123", vendor: "AWS" };
  globalThis.fetch = mockFetch(requests, (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, [account, ...catalog]));
    if (section === "execution") return json(envelope(section, [{ key: account.key, status: "success", steps: [] }, ...execution]));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    assert.deepEqual(tableRows(renderer).slice(0, 3).map((row) => text(row.findAllByType("td")[0].findByProps({ className: "ds-object-name" }))),
      ["Tencent CICD", "First discovered healthy account", "Azure Prod"]);
    const noPurpose = objectRow(renderer, account.name);
    assert.equal(noPurpose.findAllByProps({ className: "ds-purpose" }).length, 0);
    assert.doesNotMatch(text(noPurpose), /Purpose unspecified|Attributed through|Window|Latest observation/);
    assert.equal(text(noPurpose.findAllByType("td")[2]), "—");
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("detail reuses loaded sections, preserves phase dates and Roster observations, and folds technical names", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests);
  try {
    await act(async () => { renderer = mountApp(); });
    const before = requests.length;
    await act(async () => button(objectRow(renderer, "Tencent CICD"), "Details ↗").props.onClick());
    const dialog = renderer.root.findByType("dialog");
    assert.match(text(dialog), /Summarized through2026-12-25Attributed through2026-12-24Published through—/);
    assert.match(text(dialog.findByType("details")), /cost-insight-tencent-daily.*manual-new/);
    assert.equal(dialog.findByType("details").props.open, undefined);
    assert.match(text(dialog), /30-day success rate—.*Full schedule/);
    await act(async () => dialog.props.onClose());
    await act(async () => button(objectRow(renderer, "Teams and employees"), "Details ↗").props.onClick());
    assert.match(text(renderer.root.findByType("dialog")), /Employees last seen2026-12-28 03:00:00Groups last seen2026-12-28 04:00:00/);
    assert.equal(requests.length, before);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("partial, stale and unavailable sections are distinct; stale execution never becomes healthy", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, catalog, { partial: true }));
    if (section === "progress") return { ok: false, status: 503, statusText: "secret backend template" };
    if (section === "execution") return json(envelope(section, execution, { stale: true }));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    const content = text(renderer.root.findByType("main"));
    assert.match(content, /Catalog: Partial data/);
    assert.match(content, /Execution: Stale data; not counted as healthy/);
    assert.match(content, /Data progress: Unavailable/);
    assert.match(content, /Sync targetsAt least 5/);
    assert.match(content, /Scheduled run succeeded—/);
    assert.doesNotMatch(content, /secret backend template/);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /Unknown status/);
    assert.equal(text(objectRow(renderer, "Tencent CICD").findAllByType("td")[2]), "—");
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("unavailable catalog never fabricates rows from other sections, and empty catalog never claims health", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  let empty = false;
  globalThis.fetch = mockFetch(requests, (url) => url.searchParams.get("section") === "catalog"
    ? empty ? json(envelope("catalog", [])) : { ok: false, status: 503, statusText: "Unavailable" } : undefined);
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(renderer.root.findByType("main")), /Catalog unavailable/);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "Data sync targets" }).length, 0);
    assert.match(text(renderer.root.findByType("main")), /Execution: Loaded/);
    empty = true;
    await act(async () => button(renderer, "⟳ Refresh").props.onClick());
    assert.equal(tableRows(renderer).length, 0);
    assert.match(text(renderer.root.findByType("main")), /No sync targets; health is unknown/);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("missing execution key remains unknown and server step status overrides a retained older success", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => url.searchParams.get("section") === "execution" ? json(envelope("execution", [
    { ...execution[0], status: "unknown", steps: [step("one", "Sync and attribute costs", [run("old-success")], { status: "unknown" })] },
  ])) : undefined);
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(objectRow(renderer, "Tencent CICD")), /Scheduled status unknown/);
    assert.match(text(objectRow(renderer, "Azure Prod")), /Unknown status/);
    assert.match(text(objectRow(renderer, "CI builds")), /Unknown status/);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("refresh cancels old generations and refuses an older replica observation", async () => {
  const original = globalThis.fetch;
  const requests = [];
  const pending = [];
  let renderer;
  let manual = false;
  globalThis.fetch = mockFetch(requests, (url, options) => {
    if (manual && url.pathname === syncUrl) return new Promise((resolve) => pending.push({ section: url.searchParams.get("section"), resolve, signal: options.signal }));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    manual = true;
    await act(async () => button(renderer, "⟳ Refresh").props.onClick());
    assert.ok(requests.slice(-3).every(({ url }) => url.searchParams.get("refresh") === "true"));
    await act(async () => button(renderer, "⟳ Refresh").props.onClick());
    assert.ok(pending.slice(0, 3).every(({ signal }) => signal.aborted));
    await act(async () => {
      pending.slice(3).forEach(({ section, resolve }) => resolve(json(envelope(section, section === "catalog" ? [{ ...catalog[0], name: "Newer observation" }] : [], { observedAt: "2026-12-28T09:00:00Z" }))));
    });
    await act(async () => pending.slice(0, 3).forEach(({ section, resolve }) => resolve(json(envelope(section, [], { observedAt: "2026-12-28T10:00:00Z" })))));
    assert.ok(objectRow(renderer, "Newer observation"));
    const start = pending.length;
    await act(async () => button(renderer, "⟳ Refresh").props.onClick());
    await act(async () => pending.slice(start).forEach(({ section, resolve }) => resolve(json(envelope(section, [], { observedAt: "2026-12-28T08:30:00Z" })))));
    assert.ok(objectRow(renderer, "Newer observation"));
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("older stale replica preserves newer rows/timestamp but marks them expired and retries in two seconds", async () => {
  const original = { fetch: globalThis.fetch, setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  const requests = [];
  const timers = new Map();
  let timerId = 0;
  let renderer;
  let staleReplica = false;
  globalThis.fetch = mockFetch(requests, (url) => {
    if (url.searchParams.get("section") !== "execution") return undefined;
    return json(envelope("execution", [{ key: catalog[0].key, status: staleReplica ? "failed" : "success",
      steps: [step(staleReplica ? "old-step" : "new-step", "Sync and attribute costs", [run(staleReplica ? "older-failure" : "newer-success")])] }],
    { observedAt: staleReplica ? "2026-12-28T08:00:00Z" : "2026-12-28T09:00:00Z", stale: staleReplica }));
  });
  globalThis.setTimeout = (fn, delay) => { const id = ++timerId; timers.set(id, { fn, delay }); return id; };
  globalThis.clearTimeout = (id) => timers.delete(id);
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(renderer.root.findByProps({ "aria-label": "Execution status counts for all targets" })), /Scheduled run succeeded1/);
    staleReplica = true;
    await act(async () => button(renderer, "⟳ Refresh").props.onClick());
    assert.match(text(renderer.root.findByProps({ className: "ds-section-notices" })), /Execution: Stale data; not counted as healthy/);
    assert.match(text(renderer.root.findByProps({ "aria-label": "Execution status counts for all targets" })), /Scheduled run succeeded—/);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /Unknown status/);
    assert.deepEqual([...timers.values()].map(({ delay }) => delay).sort((a, b) => a - b), [2000, 300000, 600000]);
    await act(async () => button(objectRow(renderer, "Tencent CICD"), "Details ↗").props.onClick());
    const technical = text(renderer.root.findByType("dialog").findByType("details"));
    assert.match(technical, /new-step.*newer-success/);
    assert.match(technical, /Execution observed2026-12-28 17:00:00 · Stale/);
    assert.doesNotMatch(technical, /old-step|older-failure|Execution observed2026-12-28 16:00:00/);
    const [id, retry] = [...timers.entries()].find(([, value]) => value.delay === 2000);
    timers.delete(id);
    const before = requests.length;
    await act(async () => retry.fn());
    assert.equal(requests.length, before + 1);
    assert.equal(requests.at(-1).url.searchParams.get("section"), "execution");
  } finally { await act(async () => renderer?.unmount()); Object.assign(globalThis, original); }
});

for (const status of [401, 403]) {
  test(`${status} during refresh revokes access, clears loaded content and cancels outstanding sections`, async () => {
    const original = globalThis.fetch;
    const requests = [];
    let renderer;
    let denied = false;
    globalThis.fetch = mockFetch(requests, (url) => {
      if (!denied || url.pathname !== syncUrl) return undefined;
      if (url.searchParams.get("section") === "execution") return { ok: false, status, statusText: "Forbidden" };
      return new Promise(() => {});
    });
    try {
      await act(async () => { renderer = mountApp(); });
      denied = true;
      await act(async () => button(renderer, "⟳ Refresh").props.onClick());
      assert.match(text(renderer.root.findByType("main")), /This page requires Resource Utilization access\./);
      assert.doesNotMatch(text(renderer.root.findByType("main")), /Tencent CICD|100050658403/);
      const nav = text(renderer.root.findByProps({ "aria-label": "Primary" }));
      assert.doesNotMatch(nav, /Resource Utilization|Data Sync/);
      assert.ok(requests.slice(-3).every(({ signal }) => signal.aborted));
    } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
  });
}

for (const hasActivity of [true, false]) {
test(`polling ${hasActivity ? "active" : "idle"} sections stops while hidden/unmounted`, async () => {
  const original = { fetch: globalThis.fetch, document: globalThis.document, setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  const requests = [];
  const events = new Map();
  const timers = new Map();
  let timerId = 0;
  let visibilityState = "visible";
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => !hasActivity && url.searchParams.get("section") === "execution"
    ? json(envelope("execution", execution.map((row) => ({ ...row, steps: row.steps.map((entry) => ({ ...entry, active: false })) })))) : undefined);
  globalThis.document = { get visibilityState() { return visibilityState; }, addEventListener: (name, fn) => events.set(name, fn), removeEventListener: (name) => events.delete(name) };
  globalThis.setTimeout = (fn, delay) => { const id = ++timerId; timers.set(id, { fn, delay }); return id; };
  globalThis.clearTimeout = (id) => timers.delete(id);
  try {
    await act(async () => { renderer = TestRenderer.create(React.createElement(DataSyncPage)); });
    const interval = hasActivity ? 15000 : 60000;
    assert.deepEqual([...timers.values()].map(({ delay }) => delay).sort((a, b) => a - b), [interval, 300000, 600000]);
    assert.match(text(renderer.root), new RegExp(`Execution status refreshes every ${hasActivity ? 15 : 60} seconds`));
    const [id, timer] = [...timers.entries()].find(([, value]) => value.delay === interval);
    timers.delete(id);
    await act(async () => timer.fn());
    assert.equal(requests.length, 4);
    assert.equal(requests.at(-1).url.searchParams.get("section"), "execution");
    await act(async () => { visibilityState = "hidden"; events.get("visibilitychange")(); });
    assert.equal(timers.size, 0);
    const before = requests.length;
    await act(async () => { visibilityState = "visible"; events.get("visibilitychange")(); });
    assert.equal(requests.length, before + 3);
    await act(async () => renderer.unmount());
    assert.equal(timers.size, 0);
    assert.equal(events.size, 0);
  } finally {
    await act(async () => renderer?.unmount());
    Object.assign(globalThis, original);
  }
});

}

test("pending access uses English without loading protected data", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = async (url) => { requests.push(url); return new Promise(() => {}); };
  try {
    await act(async () => { renderer = mountApp(); });
    assert.equal(text(renderer.root.findByType("main")), "Checking access…");
    assert.deepEqual(requests, [accessUrl]);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("copy messages are English and the full account ID is preserved", async () => {
  const originalFetch = globalThis.fetch;
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const copied = [];
  let unavailable = false;
  let renderer;
  globalThis.fetch = mockFetch([]);
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async (value) => {
    if (unavailable) throw new Error("Clipboard denied");
    copied.push(value);
  } } } });
  try {
    await act(async () => { renderer = mountApp(); });
    const copy = renderer.root.findByProps({ "aria-label": "Copy 100050658403" });
    await act(async () => copy.props.onClick());
    assert.deepEqual(copied, ["100050658403"]);
    assert.equal(text(renderer.root.findByProps({ className: "ds-copy-notice" })), "Full ID copied");
    unavailable = true;
    await act(async () => copy.props.onClick());
    assert.equal(text(renderer.root.findByProps({ className: "ds-copy-notice" })), "Clipboard unavailable. Select and copy the full ID from details.");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
    else delete globalThis.navigator;
  }
});

for (const count of [1, 2]) {
  for (const status of ["failed", "unknown"]) {
    test(`English counts: ${count} ${status} target(s) and recent run(s)`, async () => {
      const original = globalThis.fetch;
      const objects = [catalog[0], catalog[4]].slice(0, count);
      let renderer;
      globalThis.fetch = mockFetch([], (url) => {
        const section = url.searchParams.get("section");
        if (section === "catalog") return json(envelope(section, objects));
        if (section === "execution") return json(envelope(section, objects.map((row) => ({ key: row.key, status,
          steps: [step("one", "Sync costs", Array.from({ length: count }, (_, index) => run(`run-${index}`)), { status })],
        }))));
      });
      try {
        await act(async () => { renderer = mountApp(); });
        const content = text(renderer.root.findByType("main"));
        const noun = count === 1 ? "target" : "targets";
        assert.match(content, new RegExp(`${count} ${noun} ${count === 1 ? "has" : "have"} ${status === "failed" ? "failed scheduled runs or steps" : "unknown execution status"}`));
        assert.match(content, new RegExp(`Freshness not assessed: ${count} ${noun} ·`));
        assert.match(content, new RegExp(`Showing ${count} of ${count} ${noun}`));
        const group = renderer.root.findAllByType("button").find((node) => node.props["aria-expanded"] === true);
        assert.match(text(group), new RegExp(`${count} ${noun}`));
        assert.equal(text(renderer.root.findAllByProps({ className: "ds-subline ds-history-note" })[0]), `${count} recent ${count === 1 ? "run" : "runs"} · Limited history`);
      } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
    });
  }
}

test("raw business data and unknown reason codes are preserved", async () => {
  const original = globalThis.fetch;
  const name = "研发账号";
  let renderer;
  globalThis.fetch = mockFetch([], (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, [{ ...catalog[0], name, purpose: "研发" }]));
    if (section === "execution") return json(envelope(section, [{ ...execution[0], status: "success", steps: [step("raw-step", "Provided step", [run("raw-run", "scheduled", "success", { reason: "UnrecognizedReason" })], { zone: null })] }]));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(objectRow(renderer, name)), /研发账号研发100050658403/);
    const bar = objectRow(renderer, name).findAll((node) => node.type === "button" && node.props["data-source"])[0];
    await act(async () => bar.props.onFocus());
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Succeeded · Scheduled.*Reason unverified/);
    assert.doesNotMatch(text(renderer.root.findByProps({ role: "tooltip" })), /failed/i);
    await act(async () => bar.props.onBlur());
    await act(async () => button(objectRow(renderer, name), "Details ↗").props.onClick());
    const dialog = renderer.root.findByType("dialog");
    assert.match(text(dialog), /Unknown; no local time zone assumed/);
    assert.match(text(dialog), /Reason unverified \(UnrecognizedReason\)/);
    assert.match(text(dialog), /研发账号/);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("English copy covers the page, tabs, run tooltip, details and accessibility labels", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, catalog.map((row, index) => ({ ...row, name: `Target ${index + 1}`, purpose: "QA" }))));
    if (section === "execution") return json(envelope(section, execution.map((row) => ({ ...row, steps: row.steps.map((entry) => ({ ...entry, label: "" })) }))));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    assert.equal(renderer.root.findByProps({ className: "data-sync-page" }).props.lang, "en");
    assert.equal(text(renderer.root.findByType("main").findByType("h1")), "Data Sync");
    const content = text(renderer.root.findByType("main"));
    assert.match(content, /Track scheduled runs and see how current your data is\./);
    assert.match(content, /Manual success does not override a failed scheduled run\./);
    assert.match(content, /Recent runsOldest → Newest · Up to 14 per step/);
    assert.match(content, /No run history available/);
    assert.match(content, /No successful runs in recent history/);
    assert.doesNotMatch(content, /\b(?:objects?|evidence|visible)\b|No assumptions|review first/i);
    const nav = renderer.root.findByProps({ "aria-label": "Primary" }).findAllByType("a").find((node) => text(node) === "Data Sync");
    assert.equal(nav.props.title, "Read-only execution status and data progress");
    assert.doesNotMatch(JSON.stringify(renderer.toJSON()), /\p{Script=Han}/u);
    const bar = renderer.root.findAll((node) => node.type === "button" && node.props["data-source"])[0];
    assert.match(bar.props["aria-label"], /Sync step 1.*Scheduled.*Started.*Finished.*Duration/);
    await act(async () => bar.props.onFocus());
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /Failed · Scheduled.*Run timed out/);
    await act(async () => bar.props.onBlur());
    for (const name of ["Target 1", "Target 2", "Target 3", "Target 4", "Target 5"]) {
      await act(async () => button(objectRow(renderer, name), "Details ↗").props.onClick());
      assert.doesNotMatch(JSON.stringify(renderer.toJSON()), /\p{Script=Han}/u);
      assert.equal(renderer.root.findByProps({ "aria-label": "Close details" }).type, "button");
      const detail = text(renderer.root.findByType("dialog"));
      assert.match(detail, /Successful run duration \(P50\)/);
      assert.doesNotMatch(detail, /\b(?:objects?|evidence|visible)\b/i);
      if (name === "Target 2") assert.match(detail, /last 30 calendar days \(Beijing time\)/);
      if (name === "Target 3") assert.match(detail, /not combined across steps/);
      await act(async () => renderer.root.findByType("dialog").props.onClose());
    }
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("date/duration helpers preserve business dates, require timezone evidence and never infer negative duration", () => {
  assert.equal(helpers.syncDate("2026-12-24"), "2026-12-24");
  assert.equal(helpers.syncDate("2026-12-27T19:00:00Z"), "2026-12-28");
  assert.equal(helpers.syncDate(null), "—");
  assert.equal(helpers.syncTime("2026-12-28T03:00:00"), "—");
  assert.equal(helpers.syncDuration(run("valid")), "30s");
  for (const [seconds, expected] of [[0, "0s"], [1, "1s"], [59, "59s"], [60, "1m 0s"], [61, "1m 1s"], [3599, "59m 59s"], [3600, "1h 0m"], [3660, "1h 1m"]]) {
    assert.equal(helpers.syncDuration(run("duration", "scheduled", "success", { finishedAt: new Date(Date.parse("2026-12-28T01:00:00Z") + seconds * 1000).toISOString() })), expected);
  }
  assert.equal(helpers.syncDuration(run("running", "scheduled", "running")), "—");
  assert.equal(helpers.syncDuration(run("negative", "scheduled", "success", { finishedAt: "2026-12-27T01:00:00Z" })), "—");
  assert.equal(helpers.syncDuration({}), "—");
});
