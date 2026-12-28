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
  { key: "cost/tencent/100050658403", module: "Cloud Cost", name: "Tencent CICD", purpose: "持续集成", vendor: "Tencent", accountId: "100050658403" },
  { key: "utilization/aws/946646677266", module: "Cloud Utilization", name: "qa-infra-dev", purpose: "测试资源", vendor: "AWS", accountId: "946646677266" },
  { key: "ci/builds", module: "CI", name: "构建数据", purpose: "", vendor: "", accountId: "" },
  { key: "roster", module: "Roster", name: "组织名册", purpose: "", vendor: "", accountId: "" },
  { key: "cost/azure/prod-id", module: "Cloud Cost", name: "Azure Prod", purpose: "生产", vendor: "Azure", accountId: "prod-id" },
];
const execution = [
  { key: catalog[0].key, status: "failed", steps: [step("cost-insight-tencent-daily", "费用同步", [run("manual-new", "manual"), run("scheduled-failed", "scheduled", "failed", { reason: "DeadlineExceeded" })], { status: "failed", active: true })] },
  { key: catalog[1].key, status: "paused", steps: [step("cost-insight-aws-ec2-daily-plan", "计划步骤", [], { paused: true, status: "paused", nextAt: null }), step("cost-insight-aws-ec2-daily-work", "执行步骤", [], { paused: true, status: "paused", nextAt: null })] },
  { key: catalog[2].key, status: "success", steps: [step("ci-dashboard-sync-builds", "构建同步", [run("build-success")]), step("ci-dashboard-refresh-build-derived", "派生数据更新", [run("derived-running", "unknown", "running", { finishedAt: null })], { status: "unknown", active: true })] },
  { key: catalog[3].key, status: "success", steps: [step("roster-sync", "组织信息同步", [run("roster-success")])] },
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
const tableRows = (renderer) => renderer.root.findByProps({ "aria-label": "数据同步对象" }).findByType("tbody").findAllByType("tr").filter((row) => row.findAllByType("td").length);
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
      assert.ok(!links.includes("Resource Utilization") && !links.includes("数据同步管理"));
      assert.match(text(renderer.root.findByType("main")), /仅对有资源利用率查看权限/);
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
    assert.match(text(renderer.root.findByType("main")), /正在读取业务对象/);
    await act(async () => pending.catalog(json(envelope("catalog", catalog))));
    assert.equal(tableRows(renderer).length, 5);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /执行未知/);
    await act(async () => pending.execution(json(envelope("execution", [...execution].reverse()))));
    assert.match(text(objectRow(renderer, "Tencent CICD")), /定时失败.*另有执行中/);
    assert.match(text(objectRow(renderer, "Azure Prod")), /不参与/);
    assert.match(text(objectRow(renderer, "qa-infra-dev")), /已暂停/);
    assert.match(text(objectRow(renderer, "构建数据")), /各步骤最近成功/);
    await act(async () => pending.progress(json(envelope("progress", [...progress].reverse()))));
    const cost = text(objectRow(renderer, "Tencent CICD"));
    assert.match(cost, /Tencent CICD持续集成100050658403.*Tencent/);
    assert.equal(text(objectRow(renderer, "Tencent CICD").findAllByType("td")[2]), "2026-12-24");
    assert.doesNotMatch(cost, /已归因至|用途未注明|窗口|最近观测/);
    assert.doesNotMatch(cost, /2026-12-25|cost-insight|0 1 \* \* \*|manual-new/);
    const roster = objectRow(renderer, "组织名册").findAllByType("td");
    assert.equal(text(roster[2]), "2026-12-28", "timestamp changes to Shanghai date, no time or explanatory copy in progress cell");
    assert.equal(text(objectRow(renderer, "构建数据").findAllByType("td")[2]), "—");
    assert.match(text(renderer.root.findByProps({ "aria-label": "Primary" })), /Resource Utilization.*数据同步管理/);
    assert.match(text(renderer.root.findByType("main")), /新鲜度未评估.*数据延迟 —/);
    const before = requests.length;
    const disabled = renderer.root.findAllByType("button").filter((node) => node.props.disabled);
    assert.equal(disabled.length, 5);
    assert.ok(disabled.every((node) => node.props.onClick === undefined));
    assert.equal(requests.length, before, "disabled sync has no event or request");
    assert.ok(requests.every(({ url }) => url.pathname === syncUrl || url.pathname === accessUrl));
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
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /失败 · 定时.*执行超时/);
    assert.ok(bars[0].props["aria-describedby"]);
    await act(async () => bars[0].props.onBlur());
    assert.equal(renderer.root.findAllByProps({ role: "tooltip" }).length, 0);
    await act(async () => bars[1].props.onClick());
    assert.match(text(renderer.root.findByProps({ role: "tooltip" })), /成功 · 手动/);
    await act(async () => bars[1].props.onKeyDown({ key: "Escape", stopPropagation() {} }));
    assert.equal(renderer.root.findAllByProps({ role: "tooltip" }).length, 0);
    const running = renderer.root.findAll((node) => node.type === "button" && node.props["data-source"] === "unknown");
    assert.equal(text(running[0]), "?");
    assert.match(running[0].props.className, /ds-running/);
    const cloudCostGroup = renderer.root.findAllByType("button").find((node) => node.props["aria-expanded"] === true && text(node).includes("云成本"));
    await act(async () => cloudCostGroup.props.onClick());
    assert.equal(tableRows(renderer).length, 3);
    assert.equal(cloudCostGroup.props["aria-expanded"], false);
    await act(async () => cloudCostGroup.props.onClick());
    const search = renderer.root.findByProps({ type: "search" });
    await act(async () => search.props.onChange({ target: { value: "100050658403" } }));
    assert.equal(tableRows(renderer).length, 1);
    assert.match(text(renderer.root.findByProps({ "aria-label": "全量执行状态计数" })), /业务对象5/);
    assert.match(text(renderer.root.findByType("main")), /显示 1 \/ 5 项/);
    await act(async () => search.props.onChange({ target: { value: "not-found" } }));
    assert.match(text(renderer.root.findByType("main")), /没有匹配的同步对象/);
    await act(async () => button(renderer, "清除筛选").props.onClick());
    const tab = renderer.root.findByProps({ "aria-label": "按模块筛选" }).findAllByType("button").find((node) => text(node).startsWith("资源利用率"));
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
  const account = { ...catalog[0], key: "cost/aws/123", name: "先发现的正常账号", purpose: "", accountId: "123", vendor: "AWS" };
  globalThis.fetch = mockFetch(requests, (url) => {
    const section = url.searchParams.get("section");
    if (section === "catalog") return json(envelope(section, [account, ...catalog]));
    if (section === "execution") return json(envelope(section, [{ key: account.key, status: "success", steps: [] }, ...execution]));
  });
  try {
    await act(async () => { renderer = mountApp(); });
    assert.deepEqual(tableRows(renderer).slice(0, 3).map((row) => text(row.findAllByType("td")[0].findByProps({ className: "ds-object-name" }))),
      ["Tencent CICD", "先发现的正常账号", "Azure Prod"]);
    const noPurpose = objectRow(renderer, account.name);
    assert.equal(noPurpose.findAllByProps({ className: "ds-purpose" }).length, 0);
    assert.doesNotMatch(text(noPurpose), /用途未注明|已归因至|窗口|最近观测/);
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
    await act(async () => button(objectRow(renderer, "Tencent CICD"), "查看详情 ↗").props.onClick());
    const dialog = renderer.root.findByType("dialog");
    assert.match(text(dialog), /已汇总至2026-12-25已归因至2026-12-24当前发布至—/);
    assert.match(text(dialog.findByType("details")), /cost-insight-tencent-daily.*manual-new/);
    assert.equal(dialog.findByType("details").props.open, undefined);
    assert.match(text(dialog), /30 天成功率—.*缺少完整计划/);
    await act(async () => dialog.props.onClose());
    await act(async () => button(objectRow(renderer, "组织名册"), "查看详情 ↗").props.onClick());
    assert.match(text(renderer.root.findByType("dialog")), /员工最近观测2026-12-28 03:00:00组织最近观测2026-12-28 04:00:00/);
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
    assert.match(content, /业务清单：部分数据缺失/);
    assert.match(content, /执行状态：观测已过期，不计为健康/);
    assert.match(content, /数据进度：暂不可用/);
    assert.match(content, /业务对象至少 5/);
    assert.match(content, /最近定时成功—/);
    assert.doesNotMatch(content, /secret backend template/);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /执行未知/);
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
    assert.match(text(renderer.root.findByType("main")), /业务清单暂不可用/);
    assert.equal(renderer.root.findAllByProps({ "aria-label": "数据同步对象" }).length, 0);
    assert.match(text(renderer.root.findByType("main")), /执行状态：已读取/);
    empty = true;
    await act(async () => button(renderer, "⟳ 刷新").props.onClick());
    assert.equal(tableRows(renderer).length, 0);
    assert.match(text(renderer.root.findByType("main")), /暂无业务对象，不能据此判断健康/);
  } finally { await act(async () => renderer?.unmount()); globalThis.fetch = original; }
});

test("missing execution key remains unknown and server step status overrides a retained older success", async () => {
  const original = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = mockFetch(requests, (url) => url.searchParams.get("section") === "execution" ? json(envelope("execution", [
    { ...execution[0], status: "unknown", steps: [step("one", "费用同步", [run("old-success")], { status: "unknown" })] },
  ])) : undefined);
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(objectRow(renderer, "Tencent CICD")), /定时结果未知/);
    assert.match(text(objectRow(renderer, "Azure Prod")), /执行未知/);
    assert.match(text(objectRow(renderer, "构建数据")), /执行未知/);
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
    await act(async () => button(renderer, "⟳ 刷新").props.onClick());
    assert.ok(requests.slice(-3).every(({ url }) => url.searchParams.get("refresh") === "true"));
    await act(async () => button(renderer, "⟳ 刷新").props.onClick());
    assert.ok(pending.slice(0, 3).every(({ signal }) => signal.aborted));
    await act(async () => {
      pending.slice(3).forEach(({ section, resolve }) => resolve(json(envelope(section, section === "catalog" ? [{ ...catalog[0], name: "较新观测" }] : [], { observedAt: "2026-12-28T09:00:00Z" }))));
    });
    await act(async () => pending.slice(0, 3).forEach(({ section, resolve }) => resolve(json(envelope(section, [], { observedAt: "2026-12-28T10:00:00Z" })))));
    assert.ok(objectRow(renderer, "较新观测"));
    const start = pending.length;
    await act(async () => button(renderer, "⟳ 刷新").props.onClick());
    await act(async () => pending.slice(start).forEach(({ section, resolve }) => resolve(json(envelope(section, [], { observedAt: "2026-12-28T08:30:00Z" })))));
    assert.ok(objectRow(renderer, "较新观测"));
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
      steps: [step(staleReplica ? "old-step" : "new-step", "费用同步", [run(staleReplica ? "older-failure" : "newer-success")])] }],
    { observedAt: staleReplica ? "2026-12-28T08:00:00Z" : "2026-12-28T09:00:00Z", stale: staleReplica }));
  });
  globalThis.setTimeout = (fn, delay) => { const id = ++timerId; timers.set(id, { fn, delay }); return id; };
  globalThis.clearTimeout = (id) => timers.delete(id);
  try {
    await act(async () => { renderer = mountApp(); });
    assert.match(text(renderer.root.findByProps({ "aria-label": "全量执行状态计数" })), /最近定时成功1/);
    staleReplica = true;
    await act(async () => button(renderer, "⟳ 刷新").props.onClick());
    assert.match(text(renderer.root.findByProps({ className: "ds-section-notices" })), /执行状态：观测已过期，不计为健康/);
    assert.match(text(renderer.root.findByProps({ "aria-label": "全量执行状态计数" })), /最近定时成功—/);
    assert.match(text(objectRow(renderer, "Tencent CICD")), /执行未知/);
    assert.deepEqual([...timers.values()].map(({ delay }) => delay).sort((a, b) => a - b), [2000, 300000, 600000]);
    await act(async () => button(objectRow(renderer, "Tencent CICD"), "查看详情 ↗").props.onClick());
    const technical = text(renderer.root.findByType("dialog").findByType("details"));
    assert.match(technical, /new-step.*newer-success/);
    assert.match(technical, /执行状态观测2026-12-28 17:00:00 · 已过期/);
    assert.doesNotMatch(technical, /old-step|older-failure|执行状态观测2026-12-28 16:00:00/);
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
      await act(async () => button(renderer, "⟳ 刷新").props.onClick());
      assert.match(text(renderer.root.findByType("main")), /仅对有资源利用率查看权限/);
      assert.doesNotMatch(text(renderer.root.findByType("main")), /Tencent CICD|100050658403/);
      const nav = text(renderer.root.findByProps({ "aria-label": "Primary" }));
      assert.doesNotMatch(nav, /Resource Utilization|数据同步管理/);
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

test("date/duration helpers preserve business dates, require timezone evidence and never infer negative duration", () => {
  assert.equal(helpers.syncDate("2026-12-24"), "2026-12-24");
  assert.equal(helpers.syncDate("2026-12-27T19:00:00Z"), "2026-12-28");
  assert.equal(helpers.syncDate(null), "—");
  assert.equal(helpers.syncTime("2026-12-28T03:00:00"), "—");
  assert.equal(helpers.syncDuration(run("valid")), "30 秒");
  assert.equal(helpers.syncDuration(run("running", "scheduled", "running")), "—");
  assert.equal(helpers.syncDuration(run("negative", "scheduled", "success", { finishedAt: "2026-12-27T01:00:00Z" })), "—");
  assert.equal(helpers.syncDuration({}), "—");
});
