import assert from "node:assert/strict";
import { after, before, test } from "node:test";

import React, { useMemo, useState } from "react";
import TestRenderer, { act } from "react-test-renderer";
import { createPath, MemoryRouter, parsePath, Router } from "react-router-dom";
import { createServer } from "vite";

const utilizationAccessUrl = "/api/v1/utilization/access";
const utilizationDenied = { ok: true, json: async () => ({ allowed: false }) };

const cachedCostUrl = "/cost?start_date=2026-07-27&end_date=2026-08-31&cost_source=gcp%3Apingcap-testing-account&granularity=week";
const ciStatusUrl = "/ci-status?start_date=2026-08-10&end_date=2026-08-10&granularity=week";
const incomingCostUrl = "/cost?start_date=2026-08-10&end_date=2026-08-10&cost_source=gcp%3Apingcap-testing-account&granularity=week";

let App;
let CostPage;
let FlakyPage;
let RuntimeInsightsPage;
let CostFilterControls;
let getDashboardVersion;
let DashboardLayout;
let LabeledDonutShareChart;
let IssueWeeklyRateTable;
let TopFlakyCasesTable;
let WeeklyCostPage;
let server;

before(async () => {
  server = await createServer({
    root: process.cwd(),
    appType: "custom",
    logLevel: "silent",
    server: { middlewareMode: true },
  });
  ({ default: App } = await server.ssrLoadModule("/src/App.jsx"));
  ({ default: CostPage } = await server.ssrLoadModule("/src/pages/CostPage.jsx"));
  ({ default: FlakyPage } = await server.ssrLoadModule("/src/pages/FlakyPage.jsx"));
  ({ default: RuntimeInsightsPage } = await server.ssrLoadModule("/src/pages/RuntimeInsightsPage.jsx"));
  ({ default: CostFilterControls } = await server.ssrLoadModule("/src/components/CostFilterControls.jsx"));
  ({ getDashboardVersion, DashboardLayout } = await server.ssrLoadModule("/src/components/layout.jsx"));
  ({ LabeledDonutShareChart, IssueWeeklyRateTable, TopFlakyCasesTable } = await server.ssrLoadModule("/src/components/charts.jsx"));
  ({ default: WeeklyCostPage } = await server.ssrLoadModule("/src/pages/WeeklyCostPage.jsx"));
});

after(async () => {
  await server?.close();
});

function weeklyCostReport({ items = [], listCostHistory, budgetPace, teamShare, budgetPeriodCost } = {}) {
  return {
    meta: {
      calendar_timezone: "UTC",
      cost_metric: "list_cost",
      purpose_schema_available: true,
    },
    last_week: { start_date: "2026-07-12", end_date: "2026-07-18" },
    previous_week: { start_date: "2026-07-05", end_date: "2026-07-11" },
    previous_month: { start_date: "2026-06-01", end_date: "2026-06-30" },
    current_month: { start_date: "2026-07-01", end_date: "2026-07-21" },
    summary: {
      last_week_cost: 0,
      previous_week_cost: 0,
      week_wow_pct: null,
      previous_month_cost: 0,
      current_month_cost: 0,
    },
    items,
    ...(listCostHistory ? { list_cost_history: listCostHistory } : {}),
    ...(budgetPace ? { budget_pace: budgetPace } : {}),
    ...(teamShare ? { team_share: teamShare } : {}),
    ...(budgetPeriodCost ? { budget_period_cost: budgetPeriodCost } : {}),
  };
}

function weeklyCostHistory(series = []) {
  return {
    metric: "list_cost",
    start_date: "2026-05-24",
    end_date: "2026-07-18",
    weeks: [
      { start_date: "2026-05-24", end_date: "2026-05-30" },
      { start_date: "2026-05-31", end_date: "2026-06-06" },
      { start_date: "2026-06-07", end_date: "2026-06-13" },
      { start_date: "2026-06-14", end_date: "2026-06-20" },
      { start_date: "2026-06-21", end_date: "2026-06-27" },
      { start_date: "2026-06-28", end_date: "2026-07-04" },
      { start_date: "2026-07-05", end_date: "2026-07-11" },
      { start_date: "2026-07-12", end_date: "2026-07-18" },
    ],
    series,
  };
}

test("CI filters use the historical date window and ignore clearing either date", async () => {
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const requests = [];
  let renderer;
  globalThis.window = { scrollY: 0, addEventListener() {}, removeEventListener() {} };
  globalThis.fetch = async (url) => {
    requests.push(new URL(url, "https://example.test"));
    return url === utilizationAccessUrl ? utilizationDenied : { ok: true, json: async () => ({ items: [] }) };
  };
  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(
        MemoryRouter,
        { initialEntries: ["/ci-status?repo=pingcap%2Ftidb&start_date=2024-02-01&end_date=2024-02-29"] },
        React.createElement(App),
      ));
    });
    const branchRequests = requests.filter((url) => url.pathname === "/api/v1/filters/branches");
    assert.ok(branchRequests.length > 0);
    assert.ok(branchRequests.every((url) =>
      url.searchParams.get("start_date") === "2024-02-01"
      && url.searchParams.get("end_date") === "2024-02-29"
      && url.searchParams.get("repo") === "pingcap/tidb"));
    const requestCount = requests.length;
    for (const index of [0, 1]) {
      await act(async () => {
        renderer.root.findAllByProps({ type: "date" })[index].props.onChange({ target: { value: "" } });
      });
      assert.deepEqual(
        renderer.root.findAllByProps({ type: "date" }).map((input) => input.props.value),
        ["2024-02-01", "2024-02-29"],
      );
    }
    assert.equal(requests.length, requestCount);
    assert.match(JSON.stringify(renderer.toJSON()), /CI queries require both dates and at most 12 calendar months/);
    const repoSelect = renderer.root.findAllByType("select").find((select) =>
      select.findAllByType("option").some((option) => option.props.value === "pingcap/ticse"));
    assert.ok(repoSelect);
    assert.ok(repoSelect.findAllByType("option").every((option) =>
      option.props.value !== "tidbcloud/cloud-storage-engine"));
    await act(async () => repoSelect.props.onChange({ target: { value: "pingcap/ticse" } }));
    assert.equal(requests.findLast((url) => url.pathname === "/api/v1/filters/branches")
      .searchParams.get("repo"), "pingcap/ticse");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
  }
});

test("Flaky All issues stays selected and does not send a closed-only API filter", async () => {
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  const requests = [];
  let renderer;
  globalThis.window = { scrollY: 0, addEventListener() {}, removeEventListener() {} };
  globalThis.fetch = async (url) => {
    requests.push(new URL(url, "https://example.test"));
    return url === utilizationAccessUrl ? utilizationDenied : { ok: true, json: async () => ({ items: [] }) };
  };
  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(
        MemoryRouter, { initialEntries: ["/flaky?issue_status=closed"] }, React.createElement(App),
      ));
    });
    const statusSelect = () => renderer.root.findAllByType("select").find((select) =>
      select.findAllByType("option").some((option) => option.children.join("") === "All issues"));
    for (const value of ["", "open", "closed"]) {
      await act(async () => statusSelect().props.onChange({ target: { value } }));
      assert.equal(statusSelect().props.value, value);
      const request = requests.findLast((url) => url.pathname === "/api/v1/pages/flaky/issue_case_rates");
      assert.equal(request.searchParams.get("issue_status"), value || null);
      const link = renderer.root.findAllByType("a").find((node) => node.props.href.startsWith("/flaky?"));
      assert.equal(new URL(link.props.href, "http://localhost").searchParams.get("issue_status"), value);
    }
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
  }
});

test("dashboard version uses the runtime meta value and falls back locally", () => {
  const originalDocument = globalThis.document;
  try {
    globalThis.document = {
      querySelector: () => ({ getAttribute: () => "1.8.2" }),
    };
    assert.equal(getDashboardVersion(), "1.8.2");

    globalThis.document = {
      querySelector: () => ({ getAttribute: () => "__CI_DASHBOARD_VERSION__" }),
    };
    assert.equal(getDashboardVersion(), "local");
  } finally {
    globalThis.document = originalDocument;
  }
});

test("runtime catalog explains limited coverage and normal cancellation exclusion", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(RuntimeInsightsPage, { filters: {} }));
      await Promise.resolve();
    });
    const content = JSON.stringify(renderer.toJSON());
    assert.match(content, /scoped to builds with logs or labels/);
    assert.match(content, /normal superseded cancellations are excluded/);
  } finally {
    renderer?.unmount();
    globalThis.fetch = originalFetch;
  }
});

test("compact primary navigation keeps all tabs and puts descriptions in hover titles", async () => {
  let renderer;
  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(
        MemoryRouter,
        { initialEntries: ["/cost"] },
        React.createElement(DashboardLayout, { showFilters: false, canViewUtilization: true }, "Preview"),
      ));
    });
    const links = renderer.root.findByProps({ "aria-label": "Primary" }).findAllByType("a");
    assert.deepEqual(links.map((link) => link.findByType("span").children.join("")), [
      "Weekly Summary", "CI Status", "Flaky", "Tencent Migration",
      "QA Cost Weekly", "CI Cost Weekly", "Resource Utilization", "Cost", "CI details insight", "Data Sync",
    ]);
    assert.ok(links.every((link) => link.props.title));
    assert.equal(links.find((link) => link.props.href === "/cost").props["aria-current"], "page");
    assert.equal(renderer.root.findAllByProps({ className: "sidebar-link__caption" }).length, 0);
  } finally {
    await act(async () => renderer?.unmount());
  }
});

test("labeled donut chart expands for crowded account/project labels", () => {
  const items = Array.from({ length: 16 }, (_item, index) => ({
    name: `AWS / 123456789012 / Crowded project ${index + 1}`,
    value: 1,
    share_pct: 6.25,
  }));
  const renderer = TestRenderer.create(
    React.createElement(LabeledDonutShareChart, {
      title: "Crowded allocations",
      items,
      totalValue: 16,
    }),
  );

  const chart = renderer.root.findByProps({ role: "img", "aria-label": "Crowded allocations share chart" });
  assert.ok(Number(chart.props.viewBox.split(" ").at(-1)) > 390);
  renderer.unmount();
});

test("top flaky cases show counts, multiple issue states and unmatched cases", () => {
  const renderer = TestRenderer.create(React.createElement(TopFlakyCasesTable, { rows: [
    { repo: "pingcap/tidb", case_name: "TestHot", affected_build_count: 82, issues: [
      { issue_number: 11, issue_url: "https://github.com/pingcap/tidb/issues/11", issue_status: "open", issue_title: "Flaky TestHot" },
      { issue_number: 12, issue_url: "https://github.com/pingcap/tidb/issues/12", issue_status: "closed", issue_title: "Old TestHot" },
    ] },
    { repo: "tikv/pd", case_name: "TestNoIssue", affected_build_count: 34, issues: [] },
  ] }));
  try {
    const rows = renderer.root.findByType("tbody").findAllByType("tr")
      .filter((row) => String(row.props.className).startsWith("top-cases__row"));
    assert.equal(rows.length, 2);
    assert.match(rows[0].props.className, /top-cases__row/);
    assert.match(rows[1].props.className, /top-cases__row--striped/);
    assert.equal(rows[0].findByType("strong").children.join(""), "82");
    assert.equal(rows[1].findByType("strong").children.join(""), "34");
    assert.deepEqual(renderer.root.findAllByType("a").map((a) => a.props.href), [
      "https://github.com/pingcap/tidb/issues/11", "https://github.com/pingcap/tidb/issues/12",
    ]);
    assert.equal(renderer.root.findAllByProps({ className: "status-pill status-pill--open" }).length, 1);
    assert.equal(renderer.root.findAllByProps({ className: "status-pill status-pill--closed" }).length, 1);
    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /No linked issue/);
    assert.match(rendered, /Detected in Builds \/ Runs/);
    assert.doesNotMatch(rendered, /Affected builds|newest first/);
    assert.doesNotMatch(rendered, /82%/);
  } finally {
    renderer.unmount();
  }
});

test("top flaky cases have an explicit empty state", () => {
  const renderer = TestRenderer.create(React.createElement(TopFlakyCasesTable));
  try {
    assert.match(JSON.stringify(renderer.toJSON()), /No reported flaky cases matched/);
  } finally {
    renderer.unmount();
  }
});

test("top flaky cases expand a row to list the reported build links", async () => {
  const renderer = TestRenderer.create(React.createElement(TopFlakyCasesTable, { rows: [{
    repo: "pingcap/tidb", case_name: "TestHot", affected_build_count: 60, issues: [],
    builds: [
      { build_url: "https://do.pingcap.net/jenkins/job/unit/1031/", cloud_phase: "TENCENT", last_report_time: "2026-11-10 22:36:36" },
      { build_url: "https://prow.pingcap.net/jenkins/job/unit/1028/", cloud_phase: "GCP", last_report_time: "2026-11-09 10:04:38" },
      { build_url: "https://prow.pingcap.net/view/gs/logs/unit/1027/", cloud_phase: "GCP", last_report_time: "2026-11-08 10:04:38" },
    ],
  }] }));
  try {
    const buildLinks = () => renderer.root.findAllByType("a")
      .filter((a) => String(a.props.href).includes("/jenkins/job/unit/") || String(a.props.href).includes("/view/gs/"))
      .map((a) => [a.children.join(""), a.props.href, a.props.target]);
    const detailRow = () => renderer.root.findByType("tbody").findAllByType("tr")[1];
    assert.equal(detailRow().props.hidden, true);
    const toggle = () => renderer.root.findByProps({ className: "top-cases__toggle" });
    assert.equal(toggle().props["aria-expanded"], false);

    await act(async () => toggle().props.onClick());
    assert.equal(toggle().props["aria-expanded"], true);
    assert.equal(detailRow().props.hidden, false);
    assert.deepEqual(buildLinks(), [
      ["https://do.pingcap.net/jenkins/job/unit/1031/", "https://do.pingcap.net/jenkins/job/unit/1031/", "_blank"],
      ["https://prow.pingcap.net/jenkins/job/unit/1028/", "https://prow.pingcap.net/jenkins/job/unit/1028/", "_blank"],
      ["https://prow.pingcap.net/view/gs/logs/unit/1027/", "https://prow.pingcap.net/view/gs/logs/unit/1027/", "_blank"],
    ]);
    const detailParagraphs = renderer.root.findAllByType("p")
      .map((p) => (Array.isArray(p.children) ? p.children.join("") : String(p.children)))
      .join(" | ");
    assert.match(detailParagraphs, /Latest 3 of 60 builds/);
    const meta = renderer.root.findAllByProps({ className: "top-cases__build-meta" })
      .map((span) => (Array.isArray(span.children) ? span.children.join("") : String(span.children)));
    assert.deepEqual(meta, ["2026-11-10 22:36:36", "2026-11-09 10:04:38", "2026-11-08 10:04:38"]);

    await act(async () => toggle().props.onClick());
    assert.equal(toggle().props["aria-expanded"], false);
    assert.equal(detailRow().props.hidden, true);
  } finally {
    renderer.unmount();
  }
});

test("top cases row click toggles detail but link clicks do not", async () => {
  const renderer = TestRenderer.create(React.createElement(TopFlakyCasesTable, { rows: [{
    repo: "pingcap/tidb", case_name: "TestHot", affected_build_count: 1, issues: [
      { issue_number: 11, issue_url: "https://github.com/pingcap/tidb/issues/11", issue_status: "open", issue_title: "Flaky" },
    ],
    builds: [{ build_url: "https://do.pingcap.net/jenkins/job/unit/1/", cloud_phase: "TENCENT", last_report_time: "2026-11-10 22:36:36" }],
  }] }));
  const dataRow = () => renderer.root.findByType("tbody").findAllByType("tr")[0];
  const detailRow = () => renderer.root.findByType("tbody").findAllByType("tr")[1];
  try {
    assert.equal(detailRow().props.hidden, true);
    assert.equal(dataRow().findByType("button").props["aria-controls"], detailRow().props.id);

    await act(async () => dataRow().props.onClick({ target: { closest: () => null } }));
    assert.equal(detailRow().props.hidden, false);

    await act(async () => dataRow().props.onClick({ target: { closest: (selector) => (selector === "a, button" ? {} : null) } }));
    assert.equal(detailRow().props.hidden, false);

    await act(async () => dataRow().props.onClick({ target: { closest: () => null } }));
    assert.equal(detailRow().props.hidden, true);
  } finally {
    renderer.unmount();
  }
});

test("top flaky cases always label the detail as latest builds", async () => {
  const renderer = TestRenderer.create(React.createElement(TopFlakyCasesTable, { rows: [{
    repo: "pingcap/tidb", case_name: "TestExactlyTen", affected_build_count: 10, issues: [],
    builds: Array.from({ length: 10 }, (_, index) => ({
      build_url: `https://prow.tidb.net/jenkins/job/unit/${index}/`,
      cloud_phase: "GCP",
      last_report_time: `2026-11-0${(index % 9) + 1} 10:00:00`,
    })),
  }, {
    repo: "pingcap/tidb", case_name: "TestSingle", affected_build_count: 1, issues: [],
    builds: [{ build_url: "https://prow.tidb.net/jenkins/job/unit/99/", cloud_phase: "GCP", last_report_time: "2026-11-10 10:00:00" }],
  }] }));
  const heads = () => renderer.root.findAllByType("p")
    .filter((p) => Array.isArray(p.children) && typeof p.children[0] === "string")
    .map((p) => p.children[0]);
  try {
    await act(async () => renderer.root.findAllByProps({ className: "top-cases__toggle" })[0].props.onClick());
    await act(async () => renderer.root.findAllByProps({ className: "top-cases__toggle" })[1].props.onClick());
    assert.deepEqual(heads(), ["Latest 10 builds", "Latest 1 build"]);
  } finally {
    renderer.unmount();
  }
});

test("top cases load independently, follow global filters and sit below Scope switch", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let renderer;
  globalThis.fetch = async (url) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    if (parsed.pathname.startsWith("/api/v1/pages/flaky/")) {
      return { ok: false, status: 503, statusText: "Unavailable" };
    }
    return { ok: true, json: async () => ({ rows: [{
      repo: "pingcap/tidb",
      case_name: parsed.searchParams.get("branch") === "release-8.5" ? "ReleaseCase" : "MasterCase",
      affected_build_count: 82, issues: [],
    }] }) };
  };
  const filters = {
    repo: "pingcap/tidb", branch: "release-8.5", start_date: "2026-10-29",
    end_date: "2026-11-11", issue_status: "closed", job_name: "unit", cloud_phase: "GCP",
  };
  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters }));
      await Promise.resolve();
    });
    const request = requests.find((r) => r.pathname === "/api/v1/flaky/top-cases");
    for (const key of ["repo", "branch", "start_date", "end_date", "job_name", "cloud_phase"]) {
      assert.equal(request.searchParams.get(key), filters[key]);
    }
    assert.equal(request.searchParams.get("issue_status"), null);
    let rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /Section unavailable \(HTTP 503\)/);
    assert.match(rendered, /ReleaseCase/);
    assert.match(rendered, /all repos\/branches when unset/);
    assert.ok(rendered.indexOf("Scope switch") < rendered.indexOf("Top flaky cases"));
    assert.ok(rendered.indexOf("Top flaky cases") < rendered.indexOf("Flaky rate trend"));
    await act(async () => {
      renderer.update(React.createElement(FlakyPage, { filters: { ...filters, branch: "master" } }));
      await Promise.resolve();
    });
    rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /MasterCase/);
    assert.doesNotMatch(rendered, /ReleaseCase/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("filtered issue weekly table aggregates selected weeks and sorts each column", async () => {
  const weeks = ["2026-06-01", "2026-06-08"];
  const rows = [
    {
      case_name: "Alpha",
      display_name: "Alpha",
      issue_number: 1,
      issue_url: "https://github.com/pingcap/tidb/issues/1",
      issue_status: "open",
      metrics: [
        { week_start: weeks[0], flaky_runs: 1, total_runs_est: 10, flaky_rate_pct: 10, cell: "10.00% (1/10)" },
        { week_start: weeks[1], flaky_runs: 0, total_runs_est: 10, flaky_rate_pct: 0, cell: "0.00% (0/10)" },
      ],
    },
    {
      case_name: "Beta",
      display_name: "Beta",
      issue_number: 2,
      issue_url: "https://github.com/pingcap/tidb/issues/2",
      issue_status: "closed",
      metrics: [
        { week_start: weeks[0], flaky_runs: 1, total_runs_est: 20, flaky_rate_pct: 5, cell: "5.00% (1/20)" },
        { week_start: weeks[1], flaky_runs: 10, total_runs_est: 10, flaky_rate_pct: 100, cell: "100.00% (10/10)" },
      ],
    },
  ];
  const renderer = TestRenderer.create(
    React.createElement(IssueWeeklyRateTable, { weeks, rows }),
  );
  const caseNames = () => renderer.root
    .findByType("tbody")
    .findAllByType("tr")
    .map((row) => row.findByType("a").children.join("").replace(/^\[#\d+\] /, ""));
  const sortButtons = () => renderer.root
    .findAllByType("button")
    .filter((button) => String(button.props["aria-label"] || "").startsWith("Sort "));

  try {
    assert.equal(sortButtons().length, 4);
    assert.equal(renderer.root.findAllByType("a")[0].children.join(""), "[#1] Alpha");
    assert.match(JSON.stringify(renderer.toJSON()), /5\.00% \(1\/20\)/);
    assert.match(JSON.stringify(renderer.toJSON()), /36\.67% \(11\/30\)/);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Total descending" }).props.onClick();
    });
    assert.deepEqual(caseNames(), ["Beta", "Alpha"]);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Total ascending" }).props.onClick();
    });
    assert.deepEqual(caseNames(), ["Alpha", "Beta"]);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort 2026-06-01 descending" }).props.onClick();
    });
    assert.deepEqual(caseNames(), ["Alpha", "Beta"]);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort 2026-06-08 descending" }).props.onClick();
    });
    assert.deepEqual(caseNames(), ["Beta", "Alpha"]);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Case name descending" }).props.onClick();
    });
    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Case name ascending" }).props.onClick();
    });
    assert.deepEqual(caseNames(), ["Alpha", "Beta"]);
  } finally {
    renderer.unmount();
  }
});

test("flaky case rates keep unknown weeks and totals neutral without hiding observed zero rates", async () => {
  const originalFetch = globalThis.fetch;
  const weeks = ["2026-06-01", "2026-06-08"];
  const unknown = weeks.map((week_start) => ({
    week_start, flaky_runs: 0, total_runs_est: 0, flaky_rate_pct: null, cell: "N/A (0/0)",
  }));
  const observedZero = weeks.map((week_start) => ({
    week_start, flaky_runs: 0, total_runs_est: 10, flaky_rate_pct: 0, cell: "0.00% (0/10)",
  }));
  let renderer;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({
      issue_case_weekly_rates: {
        weeks,
        rows: [
          { case_name: "Unknown", issue_number: 1, metrics: unknown, cells: unknown.map((metric) => metric.cell) },
          { case_name: "Observed zero", issue_number: 2, metrics: observedZero },
          { case_name: "Mixed", issue_number: 3, metrics: [unknown[0], observedZero[1]] },
        ],
      },
      issue_filtered_weekly_trend: {
        series: [{ key: "issue_filtered_flaky_rate_pct", type: "line", points: [[weeks[0], null], [weeks[1], 0]] }],
      },
    }),
  });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters: {} }));
      await Promise.resolve();
    });
    const table = renderer.root.findByProps({ className: "data-table data-table--issue-weekly" });
    const cells = table.findByType("tbody").findAllByType("tr").map((row) => row.findAllByType("td"));
    assert.deepEqual(cells[0].map((cell) => cell.children.join("")), ["N/A (0/0)", "N/A (0/0)", "N/A (0/0)"]);
    assert.ok(cells[0].every((cell) => !/metric-cell--(?:hot|cool)/.test(cell.props.className || "")));
    assert.deepEqual(cells[1].map((cell) => cell.children.join("")), ["0.00% (0/20)", "0.00% (0/10)", "0.00% (0/10)"]);
    assert.ok(cells[1].slice(1).every((cell) => cell.props.className === "metric-cell metric-cell--cool"));
    assert.equal(cells[2][0].children.join(""), "0.00% (0/10)");
    assert.equal(renderer.root.findAllByType("circle").length, 1);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("flaky case rate sorting puts unknown rates last in either direction", async () => {
  const week = "2026-06-08";
  const renderer = TestRenderer.create(React.createElement(IssueWeeklyRateTable, {
    weeks: [week],
    rows: [
      { case_name: "A unknown", issue_number: 1, metrics: [{ week_start: week, flaky_runs: 0, total_runs_est: 0, flaky_rate_pct: null, cell: "N/A (0/0)" }] },
      { case_name: "B zero", issue_number: 2, metrics: [{ week_start: week, flaky_runs: 0, total_runs_est: 10, flaky_rate_pct: 0, cell: "0.00% (0/10)" }] },
      { case_name: "C flaky", issue_number: 3, metrics: [{ week_start: week, flaky_runs: 1, total_runs_est: 10, flaky_rate_pct: 10, cell: "10.00% (1/10)" }] },
    ],
  }));
  const caseNames = () => renderer.root.findByType("tbody").findAllByType("tr")
    .map((row) => row.findByType("a").children.join("").replace(/^\[#\d+\] /, ""));

  try {
    for (const column of ["Total", week]) {
      await act(async () => renderer.root.findByProps({ "aria-label": `Sort ${column} descending` }).props.onClick());
      assert.deepEqual(caseNames(), ["C flaky", "B zero", "A unknown"]);
      await act(async () => renderer.root.findByProps({ "aria-label": `Sort ${column} ascending` }).props.onClick());
      assert.deepEqual(caseNames(), ["B zero", "C flaky", "A unknown"]);
    }
  } finally {
    renderer.unmount();
  }
});

test("flaky case panels distinguish tested code from triggering builds", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });
  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters: {} }));
      await Promise.resolve();
    });
    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /by tested repository and branch/);
    assert.match(rendered, /including cross-repository CI/);
    assert.match(rendered, /not proof that the testcase did not run/);
    assert.match(rendered, /follow the build-side repo, branch, job, cloud, and time filters/);
    assert.doesNotMatch(rendered, /aligned by CI build branch/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("the flaky-free badge requires known zero evidence in both latest weeks", async () => {
  const originalFetch = globalThis.fetch;
  const weeks = ["2026-06-01", "2026-06-08", "2026-06-15"];
  const zeroMetrics = weeks.map((week_start) => ({
    week_start, flaky_runs: 0, total_runs_est: 10, flaky_rate_pct: 0, cell: "0.00% (0/10)",
  }));
  const unknownMetrics = weeks.map((week_start) => ({
    week_start, flaky_runs: 0, total_runs_est: 0, flaky_rate_pct: null, cell: "N/A (0/0)",
  }));
  let report = {
    issue_case_weekly_rates: {
      weeks,
      rows: [
        { case_name: "Observed zero", issue_number: 1, metrics: zeroMetrics },
        { case_name: "Unknown", issue_number: 2, metrics: unknownMetrics },
        { case_name: "Mixed", issue_number: 3, metrics: [unknownMetrics[1], zeroMetrics[2]] },
        { case_name: "Only one week", issue_number: 4, metrics: zeroMetrics.slice(-1) },
        { case_name: "Missing latest week", issue_number: 5, metrics: zeroMetrics.slice(0, 2) },
        { case_name: "Unknown rate", issue_number: 6, metrics: zeroMetrics.map((metric) => ({ ...metric, flaky_rate_pct: null })) },
        { case_name: "Rounded positive", issue_number: 7, metrics: zeroMetrics.map((metric) => ({ ...metric, flaky_runs: 1, total_runs_est: 1000000, cell: "0.00% (1/1000000)" })) },
      ],
    },
  };
  let renderer;
  globalThis.fetch = async () => ({ ok: true, json: async () => report });
  const badgeCount = () => renderer.root.findAllByProps({ className: "panel-badge" })
    .find((badge) => badge.findAllByType("span").some((label) => label.children.join("") === "cases no flaky in past 2 weeks"))
    .findByType("strong").children.join("");

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters: {} }));
      await Promise.resolve();
    });
    assert.equal(badgeCount(), "1");

    await act(async () => renderer.unmount());
    report = { issue_case_weekly_rates: { weeks: weeks.slice(-1), rows: [{ case_name: "One selected week", issue_number: 1, metrics: zeroMetrics.slice(-1) }] } };
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters: {} }));
      await Promise.resolve();
    });
    assert.equal(badgeCount(), "0");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("flaky issue progress displays the current open-issue backlog", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({
      issue_fix_progress: {
        meta: { as_of_date: "2026-06-30", comparison_as_of_date: "2026-06-23" },
        filed_issue_count: 9,
        filed_issue_delta: 2,
        open_issue_count: 7,
        fixed_issue_count: 2,
        fixed_issue_delta: 1,
      },
    }),
  });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(FlakyPage, { filters: {} }));
      await Promise.resolve();
    });

    const issueProgress = renderer.root.findByProps({ className: "progress-card progress-card--rose" });
    const progressRows = issueProgress.findAllByProps({ className: "progress-card__row" });
    assert.deepEqual(
      progressRows.map((row) => row.findByProps({ className: "progress-card__metric-label" }).children.join("")),
      ["Filed", "Fixed"],
    );
    assert.deepEqual(
      progressRows.map((row) => row.findByProps({ className: "progress-card__metric-value" }).children.join("")),
      ["9", "2"],
    );
    const openMetric = issueProgress.findByProps({ className: "progress-card__secondary-metric" });
    assert.equal(openMetric.findByType("span").children.join(""), "Open");
    assert.equal(openMetric.findByType("strong").children.join(""), "7");
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("Cost controls are production-wired for categorized accounts and include/exclude filters", async () => {
  const changes = [];
  const originalDocument = globalThis.document;
  let pointerDownListener;
  let renderer;
  const filters = {
    start_date: "2026-08-01",
    end_date: "2026-08-31",
    cost_source: "all",
    owner_include: "",
    owner_exclude: "",
    team_include: "",
    team_exclude: "",
    project_include: "",
    project_exclude: "",
    granularity: "week",
  };

  try {
    globalThis.document = {
      addEventListener: (type, listener) => {
        if (type === "pointerdown") pointerDownListener = listener;
      },
      removeEventListener: (type, listener) => {
        if (type === "pointerdown" && pointerDownListener === listener) pointerDownListener = undefined;
      },
    };
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(CostFilterControls, {
        filters,
        onFilterChange: (...args) => changes.push(args),
        costSources: [
          { value: "aws:qa", label: "aws / qa", category: "QA" },
          { value: "gcp:ci", label: "gcp / ci", category: "CI" },
          { value: "gcp:platform", label: "gcp / platform", category: "Platform" },
        ],
        filterValues: {
          owner: [{ value: "alice", label: "alice" }],
          team: [{ value: "TiDB", label: "TiDB" }],
          project: [{ value: "alpha", label: "alpha" }],
        },
        costBreakdownGroupBy: "account",
      }), {
        createNodeMock: () => ({ contains: () => false }),
      });
    });

    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /Start/);
    assert.match(rendered, /End/);
    assert.match(rendered, /Bucket/);
    assert.match(rendered, /Group by/);
    assert.match(rendered, /Account/);
    assert.match(rendered, /Owner/);
    assert.match(rendered, /Team/);
    assert.match(rendered, /Project/);
    assert.doesNotMatch(rendered, /Exec ID|prototype|sample|visual/i);

    await act(async () => {
      renderer.root.findAllByProps({ "aria-expanded": false }).find((button) => (
        button.children[0]?.children?.join("") === "All accounts"
      )).props.onClick();
    });
    assert.match(JSON.stringify(renderer.toJSON()), /QA accounts/);
    assert.match(JSON.stringify(renderer.toJSON()), /CI accounts/);
    assert.match(JSON.stringify(renderer.toJSON()), /Platform accounts/);
    await act(async () => {
      renderer.root.findAllByType("input").find((input) => input.props.type === "checkbox").props.onChange();
    });
    assert.equal(changes.length, 0);
    assert.equal(renderer.root.findAll((node) => (
      node.props.className?.includes("cost-filter-controls__picker-trigger--filtered")
    )).length, 0);
    await act(async () => {
      renderer.root.findAllByType("button").find((button) => button.children.join("") === "Apply").props.onClick();
    });
    assert.deepEqual(changes.at(-1), ["cost_source", "gcp:ci"]);

    await act(async () => {
      renderer.root.findAllByProps({ "aria-expanded": false }).find((button) => (
        button.children[0]?.children?.join("") === "All owners"
      )).props.onClick();
    });
    await act(async () => {
      renderer.root.findAllByType("button").find((button) => button.children.join("") === "Excludes").props.onClick();
      renderer.root.findAllByType("input").find((input) => input.props.type === "checkbox").props.onChange();
    });
    assert.equal(changes.length, 1);
    assert.equal(typeof pointerDownListener, "function");
    await act(async () => pointerDownListener({ target: {} }));
    assert.equal(changes.length, 1);
    assert.ok(renderer.root.findAllByProps({ "aria-expanded": false }).some((button) => (
      button.children[0]?.children?.join("") === "All owners"
    )));

    await act(async () => {
      renderer.root.findAllByProps({ "aria-expanded": false }).find((button) => (
        button.children[0]?.children?.join("") === "All owners"
      )).props.onClick();
    });
    assert.match(
      renderer.root.findAllByType("button").find((button) => button.children.join("") === "Includes").props.className,
      /--active/,
    );
    await act(async () => {
      renderer.root.findAllByType("button").find((button) => button.children.join("") === "Excludes").props.onClick();
      renderer.root.findAllByType("input").find((input) => input.props.type === "checkbox").props.onChange();
    });
    await act(async () => {
      renderer.root.findAllByType("button").find((button) => button.children.join("") === "Apply").props.onClick();
    });
    assert.deepEqual(changes.at(-1), [{ owner_include: "", owner_exclude: "alice" }]);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.document = originalDocument;
  }
});

test("Cost controls highlight committed non-default filters", () => {
  const renderer = TestRenderer.create(React.createElement(CostFilterControls, {
    filters: {
      start_date: "2026-08-01",
      end_date: "2026-08-31",
      cost_source: "aws:qa",
      owner_include: "alice",
      owner_exclude: "",
      team_include: "",
      team_exclude: "",
      project_include: "",
      project_exclude: "",
      granularity: "week",
    },
    onFilterChange: () => {},
    costSources: [{ value: "aws:qa", label: "aws / qa", category: "QA" }],
  }));

  const filteredTriggers = renderer.root.findAllByProps({ "aria-expanded": false }).filter((button) => (
    button.props.className.includes("cost-filter-controls__picker-trigger--filtered")
  ));
  assert.deepEqual(
    filteredTriggers.map((button) => button.children[0].children.join("")),
    ["aws / qa", "Include alice"],
  );
  renderer.unmount();
});

test("QA Cost Weekly direct route uses its fixed API URL and explains an old source schema", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  let renderer;

  globalThis.fetch = async (url) => {
    requests.push(String(url));
    if (url === utilizationAccessUrl) return utilizationDenied;
    return {
      ok: true,
      json: async () => ({
        meta: {
          calendar_timezone: "UTC",
          cost_metric: "list_cost",
          purpose_schema_available: false,
        },
        last_week: { start_date: "2026-07-12", end_date: "2026-07-18" },
        previous_week: { start_date: "2026-07-05", end_date: "2026-07-11" },
        previous_month: { start_date: "2026-06-01", end_date: "2026-06-30" },
        summary: {
          last_week_cost: 0,
          previous_week_cost: 0,
          week_wow_pct: null,
          previous_month_cost: 0,
        },
        items: [],
      }),
    };
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(
        React.createElement(
          MemoryRouter,
          { initialEntries: ["/qa-cost-weekly?start_date=2020-01-01&repo=pingcap%2Ftidb"] },
          React.createElement(App),
        ),
      );
      await Promise.resolve();
    });

    assert.deepEqual(requests, ["/api/v1/pages/weekly-cost?include_trend=false", utilizationAccessUrl]);
    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /QA Cost Weekly/);
    assert.match(rendered, /Sunday–Saturday UTC week \(inclusive dates\)/);
    assert.match(rendered, /Billing typically arrives T\+3 or later, so completed weeks and Month to date may still be incomplete/);
    assert.doesNotMatch(rendered, /Monday–Sunday/);
    assert.match(rendered, /QA source metadata is not deployed yet/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("CI Cost Weekly stacks GCP list and Tencent net costs against a weekly budget line", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  let renderer;

  globalThis.window = {
    setTimeout(callback) {
      callback();
      return 1;
    },
    clearTimeout() {},
  };

  globalThis.fetch = async (url) => {
    requests.push(String(url));
    if (url === utilizationAccessUrl) return utilizationDenied;
    return {
      ok: true,
      json: async () => ({
        meta: {
          calendar_timezone: "UTC",
          cost_metric: "budget_basis_spend",
        },
        last_complete_week: { start_date: "2026-09-13", end_date: "2026-09-19" },
        previous_complete_week: { start_date: "2026-09-06", end_date: "2026-09-12" },
        last_complete_month: { start_date: "2026-08-01", end_date: "2026-08-31" },
        accounts: [
          {
            cost_source: "gcp:pingcap-testing-account",
            vendor: "gcp",
            account_id: "pingcap-testing-account",
            cost_basis: "list_cost",
            week_wow_pct: -1.1,
            last_complete_week: { actual_cost: 100, period_budget: 700, utilization_pct: 14.29 },
            last_complete_month: { actual_cost: 310, period_budget: 3100, utilization_pct: 10 },
          },
          {
            cost_source: "tencent:100050658403",
            vendor: "tencent",
            account_id: "100050658403",
            cost_basis: "net_cost",
            week_wow_pct: 1.1,
            last_complete_week: { actual_cost: 200, period_budget: 1400, utilization_pct: 14.29 },
            last_complete_month: { actual_cost: 0, period_budget: null, utilization_pct: null },
          },
        ],
        last_week_cost_share: {
          metric: "list_cost",
          total_list_cost: 300,
          teams: {
            items: [{ key: "team:tidb", name: "TiDB", value: 200, share_pct: 66.67 }],
          },
          repos: {
            items: [{ key: "repo:tidb", name: "pingcap/tidb", value: 300, share_pct: 100 }],
          },
        },
        weekly_cost_history: {
          budget_points: [
            { week_start: "2026-08-30", period_budget: 650 },
            { week_start: "2026-09-06", period_budget: 300 },
          ],
          series: [
            {
              cost_source: "gcp:pingcap-testing-account",
              cost_metric: "list_cost",
              points: [
                { week_start: "2026-08-30", cost: 100 },
                { week_start: "2026-09-06", cost: 150 },
              ],
            },
            {
              cost_source: "tencent:100050658403",
              cost_metric: "list_cost",
              points: [
                { week_start: "2026-08-30", cost: 200 },
                { week_start: "2026-09-06", cost: 300 },
              ],
            },
            {
              cost_source: "gcp:pingcap-testing-account",
              cost_metric: "net_cost",
              points: [
                { week_start: "2026-08-30", cost: 80 },
                { week_start: "2026-09-06", cost: 120 },
              ],
            },
            {
              cost_source: "tencent:100050658403",
              cost_metric: "net_cost",
              points: [
                { week_start: "2026-08-30", cost: 500 },
                { week_start: "2026-09-06", cost: 250 },
              ],
            },
          ],
        },
        budget_period_cost: {
          metric: "budget_basis_spend",
          accounts: [
            {
              cost_source: "gcp:pingcap-testing-account",
              cost_basis: "list_cost",
              period: { start_date: "2026-09-01", end_date: "2026-09-23" },
              total_budget: 21200,
              points: [{
                week_start: "2026-08-30",
                budget_basis_cost: 100,
                cumulative_budget_basis_cost: 100,
              }],
            },
            {
              cost_source: "tencent:100050658403",
              cost_basis: "net_cost",
              period: { start_date: "2026-09-01", end_date: "2026-09-23" },
              total_budget: 84000,
              points: [{
                week_start: "2026-08-30",
                budget_basis_cost: 200,
                cumulative_budget_basis_cost: 200,
              }],
            },
          ],
        },
      }),
    };
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(
        React.createElement(
          MemoryRouter,
          { initialEntries: ["/ci-cost-weekly?start_date=2020-01-01&repo=pingcap%2Ftidb"] },
          React.createElement(App),
        ),
      );
      await Promise.resolve();
    });

    assert.deepEqual(requests, [
      "/api/v1/pages/ci-weekly-cost?section=overview",
      utilizationAccessUrl,
      "/api/v1/pages/ci-weekly-cost?section=share",
      "/api/v1/pages/ci-weekly-cost?section=categories",
    ]);
    assert.equal(renderer.root.findAllByProps({ role: "progressbar" }).length, 4);
    const historyChart = renderer.root.findByProps({
      "aria-label": "Last 8 complete weeks stacked CI cost chart",
    });
    const historyBars = historyChart.findAllByType("rect").filter((bar) => bar.props.rx === 2);
    assert.equal(historyBars.length, 4);
    assert.equal(new Set(historyBars.map((bar) => bar.props.x)).size, 2);
    assert.deepEqual(historyBars.map((bar) => bar.props.fill), [
      "#1f4e79",
      "#1f4e79",
      "#93d6d1",
      "#93d6d1",
    ]);
    for (let weekIndex = 0; weekIndex < 2; weekIndex += 1) {
      const gcpBar = historyBars[weekIndex].props;
      const tencentBar = historyBars[weekIndex + 2].props;
      assert.equal(gcpBar.x, tencentBar.x);
      assert.ok(Math.abs(tencentBar.y + tencentBar.height - gcpBar.y) < 1e-8);
    }
    assert.ok(Math.abs(historyBars[2].props.height / historyBars[0].props.height - 5) < 1e-8);
    assert.ok(Math.abs(historyBars[3].props.height / historyBars[1].props.height - 250 / 150) < 1e-8);
    assert.deepEqual(
      historyChart.findAllByProps({ className: "chart-axis-label chart-axis-label--bottom" })
        .map((label) => label.children.join("")),
      ["08-30", "09-06"],
    );
    const budgetLine = historyChart.findByType("polyline");
    assert.equal(budgetLine.props.stroke, "#d1495b");
    assert.equal(budgetLine.props.strokeDasharray, "7 6");
    const budgetLinePoints = budgetLine.props.points.split(" ").map((point) => point.split(",").map(Number));
    assert.equal(budgetLinePoints.length, 2);
    assert.ok(budgetLinePoints[0][1] < historyBars[2].props.y);
    assert.ok(budgetLinePoints[1][1] > historyBars[3].props.y);
    const historyLegend = renderer.root.findAllByProps({ "aria-pressed": false });
    assert.deepEqual(
      historyLegend.map((button) => button.findAllByType("span")[1].children.join("")),
      ["GCP list cost", "Tencent net cost"],
    );
    const firstHitArea = historyChart.findAllByProps({ className: "chart-hit-area" })[0];
    await act(async () => firstHitArea.props.onMouseEnter());
    assert.deepEqual(
      historyChart.findAllByProps({ className: "chart-tooltip__text" }).map((row) => row.children.join("")),
      ["GCP list cost: $100.00", "Tencent net cost: $500.00", "GCP + Tencent weekly budget: $650.00"],
    );
    assert.equal(
      historyChart.findByProps({ className: "chart-tooltip__text chart-tooltip__text--strong" }).children.join(""),
      "Sum: $600.00",
    );
    await act(async () => firstHitArea.props.onMouseLeave());
    await act(async () => historyLegend[0].props.onClick());
    const focusedHistoryChart = renderer.root.findByProps({
      "aria-label": "Last 8 complete weeks stacked CI cost chart",
    });
    assert.equal(
      focusedHistoryChart.findAllByType("rect").filter((bar) => bar.props.rx === 2).length,
      2,
    );
    assert.equal(focusedHistoryChart.findByType("polyline").props.stroke, "#d1495b");
    await act(async () => historyLegend[0].props.onClick());
    assert.equal(
      historyChart.findAllByType("rect").filter((bar) => bar.props.rx === 2).length,
      4,
    );
    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /CI Cost Weekly/);
    assert.doesNotMatch(rendered, /CI budget pace, ready for the weekly review/);
    assert.doesNotMatch(rendered, /Fixed to the GCP and Tencent CI billing accounts/);
    assert.match(rendered, /Overall/);
    assert.match(rendered, /GCP list cost/);
    assert.match(rendered, /Tencent net cost/);
    const cumulativeTitles = renderer.root
      .findAllByProps({ className: "weekly-cost__cumulative-cost-title" })
      .map((title) => title.findByType("strong").children.join(""));
    assert.deepEqual(cumulativeTitles, [
      "Cumulative spend by account",
      "Cumulative spend by account",
    ]);
    assert.deepEqual(
      renderer.root.findAllByProps({ role: "img", "aria-label": "Budget period cumulative cost chart" })
        .map((chart) => chart.findAllByProps({ className: "chart-axis-label chart-axis-label--bottom" })
          .map((label) => label.children.join(""))),
      [["Aug 30"], ["Aug 30"]],
    );
    assert.match(rendered, /Cost trend/);
    assert.match(rendered, /Last week's budget utilization · GCP list \+ Tencent net/);
    assert.match(rendered, /GCP \+ Tencent weekly budget/);
    assert.doesNotMatch(rendered, /Each week has list-cost and net-cost bars; each is stacked by GCP and Tencent/);
    assert.match(rendered, /2026-09-13 – 2026-09-19/);
    assert.match(rendered, /Reporting weeks run Sunday–Saturday UTC \(inclusive dates\)/);
    assert.match(rendered, /Billing typically arrives T\+3 or later, so completed weeks may still be incomplete/);
    assert.match(rendered, /Last eight complete Sunday–Saturday UTC weeks/);
    assert.match(rendered, /Previous reporting week/);
    assert.match(rendered, /Previous calendar month/);
    assert.match(rendered, /Previous month's budget utilization/);
    assert.match(rendered, /Last week's list-cost share/);
    assert.doesNotMatch(rendered, /Last natural|Last week budget utilization|Budget Cumulative Spend/);
    assert.match(rendered, /Team share/);
    assert.match(rendered, /Repository share/);
    assert.match(rendered, /pingcap\/tidb/);
    assert.match(rendered, /WoW -1\.1%/);
    assert.match(rendered, /\$0\.00/);
    assert.doesNotMatch(rendered, /GCP · pingcap-testing-account|TENCENT · tencent-organization-billing/);
    assert.doesNotMatch(rendered, /Last complete week —/);
    assert.match(rendered, /\$100\.00/);
    assert.match(rendered, /Not configured/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
  }
});

test("CI Cost Weekly distinguishes a zero weekly budget from an unavailable budget", async () => {
  const originalFetch = globalThis.fetch;
  let periodBudget = 0;
  let renderer;
  globalThis.fetch = async (url) => url === utilizationAccessUrl ? utilizationDenied : ({
    ok: true,
    json: async () => ({
      weekly_cost_history: {
        series: [{
          cost_source: "gcp:pingcap-testing-account",
          cost_metric: "list_cost",
          points: [{ week_start: "2026-09-06", cost: 100 }],
        }],
        budget_points: [{ week_start: "2026-09-06", period_budget: periodBudget }],
      },
    }),
  });
  async function renderReport() {
    await act(async () => {
      renderer = TestRenderer.create(
        React.createElement(MemoryRouter, { initialEntries: ["/ci-cost-weekly"] }, React.createElement(App)),
      );
      await Promise.resolve();
    });
  }
  try {
    await renderReport();
    assert.match(JSON.stringify(renderer.toJSON()), /GCP \+ Tencent weekly budget/);
    assert.equal(renderer.root.findAllByType("polyline").length, 1);
    await act(async () => renderer.unmount());
    periodBudget = null;
    await renderReport();
    assert.doesNotMatch(JSON.stringify(renderer.toJSON()), /GCP \+ Tencent weekly budget/);
    assert.equal(renderer.root.findAllByType("polyline").length, 0);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost displays month-to-date QA list cost, inclusive UTC dates and fixed vendor totals", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  const report = weeklyCostReport({
    items: [
      { cost_source: "aws:first", vendor: "aws", account_id: "first", purpose: "QA", current_month_cost: 30.5 },
      { cost_source: "aws:second", vendor: "aws", account_id: "second", purpose: "QA", current_month_cost: 19.5 },
      { cost_source: "gcp:third", vendor: "gcp", account_id: "third", purpose: "QA", current_month_cost: 100 },
    ],
  });
  report.summary.current_month_cost = 150;
  globalThis.fetch = async () => ({ ok: true, json: async () => report });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });
    const cards = renderer.root.findByProps({ className: "stats-grid weekly-cost__summary" })
      .findAllByType("article");
    assert.equal(cards.length, 4);
    const card = cards[3];
    assert.deepEqual(card.findByProps({ className: "weekly-cost__period-label" }).children
      .map((part) => part.children.join("")), ["Month to date", "2026-07-01 – 2026-07-21"]);
    assert.equal(card.findByProps({ className: "stat-card__value" }).children.join(""), "$150.00");
    assert.match(JSON.stringify(renderer.toJSON()), /Month to date.*UTC.*inclusive/);
    assert.match(card.findByProps({ className: "stat-card__meta" }).findByType("span").children.join(""), /incomplete.*billing delay/i);

    const header = renderer.root.findByProps({ "aria-label": "Sort Month to date descending" });
    assert.match(header.parent.props.className, /weekly-cost__number/);
    assert.deepEqual(header.findByProps({ className: "weekly-cost__period-label" }).children
      .map((part) => part.children.join("")), ["Month to date", "2026-07-01 – 2026-07-21"]);
    const rows = renderer.root.findByType("tbody").findAllByType("tr");
    assert.deepEqual(rows.map((row) => row.findByType("strong").children.join("")), [
      "AWS total", "GCP total", "AZURE total", "AWS · first", "AWS · second", "GCP · third",
    ]);
    assert.deepEqual(rows.map((row) => row.findAllByType("td").at(-1).children.join("")), [
      "$50.00", "$100.00", "$0.00", "$30.50", "$19.50", "$100.00",
    ]);
    assert.ok(rows.every((row) => row.findAllByType("td").at(-1).props.className === "weekly-cost__number"));
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost distinguishes no QA sources from configured zero-cost sources", async () => {
  const originalFetch = globalThis.fetch;
  let report = weeklyCostReport();
  let renderer;

  globalThis.fetch = async () => ({ ok: true, json: async () => report });

  async function renderReport() {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });
    return JSON.stringify(renderer.toJSON());
  }

  try {
    assert.match(await renderReport(), /No QA cost sources with a configured purpose/);
    await act(async () => renderer.unmount());

    report = weeklyCostReport({
      items: [
        {
          cost_source: "gcp:configured-zero-cost",
          vendor: "gcp",
          account_id: "configured-zero-cost",
          display_name: "configured-zero-cost",
          purpose: "Configured QA environment",
          last_week_cost: 0,
          previous_week_cost: 0,
          week_wow_pct: null,
          last_week_share_pct: null,
          previous_month_cost: 0,
        },
      ],
    });
    const rendered = await renderReport();
    const periodLabels = renderer.root
      .findAllByProps({ className: "weekly-cost__period-label" })
      .map((label) => label.children.map((part) => part.children.join("")));
    assert.match(rendered, /Configured QA environment/);
    assert.deepEqual(periodLabels, [
      ["Previous reporting week", "2026-07-12 – 2026-07-18"],
      ["Previous calendar month", "2026-06-01 – 2026-06-30"],
      ["Month to date", "2026-07-01 – 2026-07-21"],
      ["Previous reporting week", "2026-07-12 – 2026-07-18"],
      ["Previous calendar month", "2026-06-01 – 2026-06-30"],
      ["Month to date", "2026-07-01 – 2026-07-21"],
    ]);
    assert.match(rendered, /Week before last/);
    assert.doesNotMatch(rendered, /Previous week cost|Last natural/);
    assert.doesNotMatch(rendered, /No QA cost sources with a configured purpose/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost renders only matched budget scenarios plus team shares", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  let renderer;
  const report = weeklyCostReport({
    budgetPace: {
      metric: "list_cost",
      period: { start_date: "2026-07-12", end_date: "2026-07-18" },
      overall: { actual_list_cost: 220, period_budget: 1050, utilization_pct: 20.95 },
      projects: [
        {
          key: "project:alpha",
          name: "Alpha",
          actual_list_cost: 150,
          period_budget: 149.59,
          utilization_pct: 100.27,
          project_account_usage: [
            {
              key: "project-account:Alpha:aws:qa-aws",
              project: "Alpha",
              vendor: "aws",
              account_id: "qa-aws",
              actual_list_cost: 120,
              utilization_pct: 80.22,
              daily_list_cost: [
                { date: "2026-07-13", list_cost: 120, cumulative_list_cost: 120 },
              ],
            },
            {
              key: "project-account:Beta:aws:qa-aws",
              project: "Beta",
              vendor: "aws",
              account_id: "qa-aws",
              actual_list_cost: 30,
              utilization_pct: 20.05,
              daily_list_cost: [
                { date: "2026-07-13", list_cost: 30, cumulative_list_cost: 30 },
              ],
            },
          ],
        },
        { key: "project:beta", name: "Beta", actual_list_cost: 50, period_budget: null, utilization_pct: null },
        { key: "project:zero", name: "Zero", actual_list_cost: 0, period_budget: 0, utilization_pct: null },
        {
          key: "project:gamma",
          name: "Gamma",
          actual_list_cost: 90,
          period_budget: 100,
          utilization_pct: 90,
          project_account_usage: [
            {
              key: "project-account:Gamma:gcp:qa-gcp",
              project: "Gamma",
              vendor: "gcp",
              account_id: "qa-gcp",
              actual_list_cost: 90,
              utilization_pct: 90,
              daily_list_cost: [
                { date: "2026-07-13", list_cost: 90, cumulative_list_cost: 90 },
              ],
            },
          ],
        }
      ],
      team_cost: {
        metric: "list_cost",
        total_list_cost: 220,
        items: [
          { key: "team:database", name: "Database", actual_list_cost: 150, share_pct: 68.18, interactive: false },
        ],
      },
    },
    budgetPeriodCost: {
      metric: "list_cost",
      period: { start_date: "2026-01-01", end_date: "2026-07-20" },
      total_budget: 1000,
      points: [
        { week_start: "2026-01-04", list_cost: 100, cumulative_list_cost: 100 },
        { week_start: "2026-01-11", list_cost: 100, cumulative_list_cost: 200 },
      ],
    },
    teamShare: {
      metric: "list_cost",
      total_list_cost: 220,
      root_group_available: true,
      level1: { items: [{ key: "team:database", name: "Database", value: 150, share_pct: 68.18, interactive: false }] },
      level2: { items: [{ key: "team:tidb", name: "Database / TiDB", value: 150, share_pct: 68.18, interactive: false }] },
      projects: { items: [{ key: "project:alpha", name: "Alpha", value: 150, share_pct: 68.18, interactive: false }] },
      owners: { items: [{ key: "owner:alice", name: "alice", value: 150, share_pct: 68.18, interactive: false }] },
    },
  });
  globalThis.fetch = async (url) => {
    requests.push(String(url));
    return { ok: true, json: async () => report };
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });

    const rendered = JSON.stringify(renderer.toJSON());
    assert.equal(requests.length, 3);
    assert.match(rendered, /Budget utilization/);
    assert.match(rendered, /Last week's budget utilization/);
    assert.match(rendered, /Current month's budget utilization/);
    assert.match(rendered, /Budget utilization by scenario/);
    assert.match(rendered, /Cross-account cost allocation/);
    const dailyCostTitle = renderer.root.findByProps({
      className: "weekly-cost__budget-scenario-trend",
    }).findByType("strong").children.join("");
    assert.equal(dailyCostTitle, "Daily cumulative cost for the previous week");
    assert.doesNotMatch(rendered, /Last natural|Cross-accounts|Budget Scenario|Daily cumulative cost in last week/);
    assert.doesNotMatch(rendered, /Zero/);
    assert.doesNotMatch(rendered, /Not configured/);
    assert.doesNotMatch(rendered, /Last week team share/);
    assert.match(rendered, /Team share/);
    assert.equal(renderer.root.findAllByType("details").length, 0);
    assert.ok(renderer.root.findByProps({ "aria-label": "Selected budget scenario: Alpha" }));
    const alphaScenarioLabel = "Select Alpha budget scenario: $150.00 of $149.59, 100.3% utilization";
    const gammaScenarioLabel = "Select Gamma budget scenario: $90.00 of $100.00, 90.0% utilization";
    assert.equal(renderer.root.findByProps({ "aria-label": alphaScenarioLabel }).props["aria-pressed"], true);
    assert.equal(renderer.root.findByProps({ "aria-label": gammaScenarioLabel }).props["aria-pressed"], false);
    assert.equal(
      renderer.root.findAllByProps({ "aria-label": "Budget utilization and team share period" }).length,
      1,
    );
    assert.ok(
      renderer.root.findByProps({ role: "img", "aria-label": "Spend breakdown share chart" }),
    );
    assert.ok(
      renderer.root.findByProps({ role: "img", "aria-label": "Budget scenario daily cumulative cost chart" }),
    );
    assert.match(rendered, /Budget-period cumulative cost/);
    assert.match(rendered, /Budget scenario: Alpha/);
    assert.ok(
      renderer.root.findByProps({ role: "img", "aria-label": "Budget period cumulative cost chart" }),
    );
    await act(async () => {
      renderer.root.findByProps({ "aria-label": gammaScenarioLabel }).props.onClick();
    });
    assert.ok(renderer.root.findByProps({ "aria-label": "Selected budget scenario: Gamma" }));
    assert.equal(renderer.root.findByProps({ "aria-label": alphaScenarioLabel }).props["aria-pressed"], false);
    assert.equal(renderer.root.findByProps({ "aria-label": gammaScenarioLabel }).props["aria-pressed"], true);
    const selectedScenario = renderer.root.findByProps({ "aria-label": "Selected budget scenario: Gamma" });
    const centerValues = selectedScenario.findAllByProps({ className: "donut-chart__center-value" });
    assert.equal(centerValues.length, 1);
    assert.equal(centerValues[0].children.join(""), "90.0%");
    assert.equal(
      selectedScenario.findByProps({ className: "donut-chart__center-label" }).children.join(""),
      "budget utilization",
    );
    assert.equal(selectedScenario.findAllByProps({ className: "donut-legend" }).length, 0);
    const fullRing = selectedScenario
      .findAllByType("path")
      .find((path) => path.props["aria-label"] === "GCP / qa-gcp / Gamma: 90 allocated spend, 100.0%");
    assert.ok(fullRing);
    assert.match(fullRing.props.d, /A 106 106 0 1 1/);
    assert.match(fullRing.props.d, /A 64 64 0 1 0/);
    const dailyBars = selectedScenario
      .findAllByType("rect")
      .filter((rect) => Number(rect.props.opacity) === 0.78);
    assert.equal(dailyBars.length, 1);
    assert.equal(dailyBars[0].props.fill, fullRing.props.fill);
    const metricLabels = selectedScenario.findAllByProps({ className: "labeled-donut-chart__label-metric" });
    assert.equal(metricLabels.length, 1);
    assert.equal(metricLabels[0].children.join(""), "$90.00 · 100.0%");
    assert.ok(renderer.root.findByProps({ role: "img", "aria-label": "Level 1 groups share chart" }));
    assert.ok(renderer.root.findByProps({ role: "img", "aria-label": "Level 2 teams share chart" }));
    assert.equal(renderer.root.findAllByProps({ role: "img", "aria-label": "Project allocation share chart" }).length, 0);
    assert.ok(renderer.root.findByProps({ role: "img", "aria-label": "Owner share share chart" }));
    const overallGauge = renderer.root.findByProps({
      "aria-label": "Last week's budget utilization gauge",
    });
    assert.equal(overallGauge.props["aria-valuenow"], 21);
    assert.match(
      overallGauge
        .findAllByType("path")
        .find((path) => path.props.className.includes("budget-gauge-fill")).props.className,
      /weekly-cost__budget-gauge-fill--healthy/,
    );
    assert.match(
      renderer.root
        .findByProps({ "aria-label": alphaScenarioLabel })
        .findAllByType("span")
        .find((span) => span.props.className?.includes("weekly-cost__budget-fill")).props.className,
      /weekly-cost__budget-fill--danger/,
    );
    assert.match(
      renderer.root
        .findByProps({ "aria-label": gammaScenarioLabel })
        .findAllByType("span")
        .find((span) => span.props.className?.includes("weekly-cost__budget-fill")).props.className,
      /weekly-cost__budget-fill--warning/,
    );
    const cumulativeSummary = renderer.root.findByProps({
      className: "weekly-cost__cumulative-cost-summary",
    });
    assert.equal(cumulativeSummary.findByType("strong").children.join(""), "Cumulative spend $200.00");
    assert.equal(cumulativeSummary.findByType("span").children.join(""), "$1,000 budget · 20.0%");
    assert.deepEqual(
      renderer.root.findByProps({ role: "img", "aria-label": "Budget period cumulative cost chart" })
        .findAllByProps({ className: "chart-axis-label chart-axis-label--bottom" })
        .map((label) => label.children.join("")),
      ["Jan 4", "Jan 11"],
    );
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost identifies a configured scenario without allocated costs", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  const report = weeklyCostReport({
    budgetPace: {
      overall: { actual_list_cost: 0, period_budget: 100, utilization_pct: 0 },
      projects: [{
        key: "budget-plan:empty",
        name: "Configured empty scenario",
        actual_list_cost: 0,
        period_budget: 100,
        utilization_pct: 0,
        project_account_usage: [],
      }],
    },
  });
  globalThis.fetch = async () => ({ ok: true, json: async () => report });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });
    const rendered = JSON.stringify(renderer.toJSON());
    assert.match(rendered, /Configured empty scenario/);
    assert.match(rendered, /No allocated list cost for this scenario and period/);
    assert.doesNotMatch(rendered, /No budget scenario is available|No budget scenarios have a positive budget/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost keeps budget titles, chart titles and empty states aligned when switching week and month", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  let renderer;
  const weekBudgetPace = {
    metric: "list_cost",
    period: { start_date: "2026-07-12", end_date: "2026-07-18" },
    overall: { actual_list_cost: 100, period_budget: 200, utilization_pct: 50 },
    projects: [],
    team_cost: { metric: "list_cost", total_list_cost: 100, items: [] },
  };
  const monthBudgetPace = {
    metric: "list_cost",
    period: { start_date: "2026-06-01", end_date: "2026-06-30" },
    overall: {
      actual_list_cost: 300,
      period_budget: 500,
      utilization_pct: 60,
      daily_list_cost: [
        { date: "2026-06-01", list_cost: 100, cumulative_list_cost: 100 },
        { date: "2026-06-02", list_cost: 125, cumulative_list_cost: 225 },
        { date: "2026-06-03", list_cost: 75, cumulative_list_cost: 300 },
      ],
    },
    projects: [
      {
        key: "budget-plan:monthly-matched",
        name: "Monthly matched scenario",
        actual_list_cost: 300,
        period_budget: 500,
        utilization_pct: 60,
        project_account_usage: [{
          key: "project-account:monthly:aws:qa-aws",
          project: "Monthly",
          vendor: "aws",
          account_id: "qa-aws",
          actual_list_cost: 300,
          daily_list_cost: [{ date: "2026-06-03", list_cost: 300, cumulative_list_cost: 300 }],
        }],
      },
      {
        key: "project:monthly-unmatched",
        name: "Monthly unmatched project",
        actual_list_cost: 50,
        period_budget: null,
        utilization_pct: null,
      },
    ],
    team_cost: { metric: "list_cost", total_list_cost: 300, items: [] },
  };
  const teamShare = {
    metric: "list_cost",
    total_list_cost: 100,
    root_group_available: false,
    level1: { items: [] },
    level2: { items: [] },
    projects: { items: [] },
    owners: { items: [] },
  };
  const report = weeklyCostReport({
    budgetPace: weekBudgetPace,
    teamShare,
    items: [{ cost_source: "aws:qa", vendor: "aws", account_id: "qa", purpose: "QA", current_month_cost: 150 }],
  });
  report.summary.current_month_cost = 150;
  const monthlyAllocation = {
    period: { start_date: "2026-06-01", end_date: "2026-06-30" },
    meta: { purpose_schema_available: true },
    budget_pace: monthBudgetPace,
    team_share: { ...teamShare, total_list_cost: 300 },
  };
  const currentMonthAllocation = {
    period: { start_date: "2026-07-01", end_date: "2026-07-31" },
    meta: { purpose_schema_available: true },
    budget_pace: {
      ...weekBudgetPace,
      overall: { actual_list_cost: 25, period_budget: 500, utilization_pct: 5 },
    },
    team_share: teamShare,
  };
  let resolveMonthlyResponse;
  globalThis.fetch = (url) => {
    requests.push(String(url));
    if (String(url).includes("current_month")) {
      return Promise.resolve({ ok: true, json: async () => currentMonthAllocation });
    }
    if (String(url).includes("/allocation")) {
      return new Promise((resolve) => {
        resolveMonthlyResponse = () => resolve({ ok: true, json: async () => monthlyAllocation });
      });
    }
    return Promise.resolve({ ok: true, json: async () => report });
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });
    assert.deepEqual(requests, [
      "/api/v1/pages/weekly-cost?include_trend=false",
      "/api/v1/pages/weekly-cost/trend",
      "/api/v1/pages/weekly-cost/allocation?period=current_month",
    ]);
    const fixedSummaryAndAccounts = () => ({
      summary: renderer.root.findByProps({ className: "stats-grid weekly-cost__summary" })
        .findAllByProps({ className: "stat-card__value" }).map((value) => value.children.join("")),
      ranges: renderer.root.findAllByProps({ className: "weekly-cost__period-range" })
        .map((range) => range.children.join("")),
      accountCosts: renderer.root.findByType("tbody").findAllByType("td")
        .map((cell) => cell.children.join("")),
    });
    const initialFixedReport = fixedSummaryAndAccounts();
    assert.equal(initialFixedReport.summary.at(-1), "$150.00");
    assert.ok(initialFixedReport.ranges.includes("2026-07-01 – 2026-07-21"));

    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.children.join("") === "Previous calendar month")
        .props.onClick();
      await Promise.resolve();
    });

    assert.deepEqual(requests, [
      "/api/v1/pages/weekly-cost?include_trend=false",
      "/api/v1/pages/weekly-cost/trend",
      "/api/v1/pages/weekly-cost/allocation?period=current_month",
      "/api/v1/pages/weekly-cost/allocation?period=month",
    ]);
    assert.match(JSON.stringify(renderer.toJSON()), /Previous calendar month: Jun 1 - Jun 30, 2026/);

    await act(async () => {
      resolveMonthlyResponse();
      await Promise.resolve();
    });

    const rendered = JSON.stringify(renderer.toJSON());
    assert.deepEqual(fixedSummaryAndAccounts(), initialFixedReport);
    assert.match(rendered, /2026-06-01 – 2026-06-30/);
    assert.match(rendered, /2026-07-12 – 2026-07-18/);
    assert.match(rendered, /Jul 5 - Jul 11, 2026/);
    assert.match(rendered, /Monthly matched scenario/);
    assert.doesNotMatch(rendered, /Monthly unmatched project/);
    assert.deepEqual(
      renderer.root.findByProps({ className: "weekly-cost__budget-amount" }).children,
      ["$300.00", " actual", " / $500.00 budget"],
    );
    assert.ok(
      renderer.root.findByProps({
        role: "img",
        "aria-label": "Previous month's budget utilization cumulative cost chart",
      }),
    );
    assert.equal(
      renderer.root.findAllByProps({ "aria-label": "Last week's budget utilization gauge" }).length,
      0,
    );
    assert.ok(
      renderer.root
        .findAllByProps({ className: "chart-axis-label chart-axis-label--annotation" })
        .some((label) =>
          label.findAllByType("tspan").some((line) => line.children.join("") === "60.0%"),
        ),
    );
    const dailyCostTitle = () => renderer.root.findByProps({
      className: "weekly-cost__budget-scenario-trend",
    }).findByType("strong").children.join("");
    assert.equal(dailyCostTitle(), "Daily cumulative cost for the previous month");
    assert.match(rendered, /No Level 1 group cost allocation for the selected period/);
    assert.match(rendered, /No Level 2 team cost allocation for the selected period/);
    assert.match(rendered, /No owner cost allocation for the selected period/);
    assert.doesNotMatch(rendered, /Last week's budget utilization|Current month's budget utilization|for this week/);

    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.children.join("") === "Previous reporting week")
        .props.onClick();
      await Promise.resolve();
    });
    const weekRendered = JSON.stringify(renderer.toJSON());
    assert.deepEqual(fixedSummaryAndAccounts(), initialFixedReport);
    assert.equal(dailyCostTitle(), "Daily cumulative cost for the previous week");
    assert.match(weekRendered, /Last week's budget utilization/);
    assert.match(weekRendered, /Current month's budget utilization/);
    assert.match(weekRendered, /No budget scenarios have a positive budget for this period/);
    assert.match(weekRendered, /No budget scenario is available for this period/);
    assert.doesNotMatch(weekRendered, /Previous month's budget utilization|Select a budget scenario/);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost sorts account breakdown numeric columns on demand", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () =>
      weeklyCostReport({
        items: [
          {
            cost_source: "gcp:low",
            vendor: "gcp",
            account_id: "low",
            display_name: "low",
            purpose: "QA",
            last_week_cost: 100,
            previous_week_cost: 200,
            week_wow_pct: -50,
            last_week_share_pct: 25,
            previous_month_cost: 300,
            current_month_cost: 450,
          },
          {
            cost_source: "aws:high",
            vendor: "aws",
            account_id: "high",
            display_name: "high",
            purpose: "QA",
            last_week_cost: 300,
            previous_week_cost: 100,
            week_wow_pct: 200,
            last_week_share_pct: 75,
            previous_month_cost: 200,
            current_month_cost: 75,
          },
        ],
      }),
  });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });

    const rowsByClassName = (className) =>
      renderer.root
        .findByType("tbody")
        .findAllByType("tr")
        .filter((row) => row.props.className === className);
    const accountNames = () =>
      rowsByClassName("weekly-cost__account-row").map((row) => row.findByType("strong").children.join(""));
    assert.deepEqual(
      rowsByClassName("weekly-cost__vendor-total").map((row) => row.findByType("strong").children.join("")),
      ["AWS total", "GCP total", "AZURE total"],
    );
    assert.deepEqual(accountNames(), ["GCP · low", "AWS · high"]);

    await act(async () => {
      renderer.root
        .findByProps({ "aria-label": "Sort Previous reporting week descending" })
        .props.onClick();
    });
    assert.deepEqual(accountNames(), ["AWS · high", "GCP · low"]);

    await act(async () => {
      renderer.root
        .findByProps({ "aria-label": "Sort Previous reporting week ascending" })
        .props.onClick();
    });
    assert.deepEqual(accountNames(), ["GCP · low", "AWS · high"]);

    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Month to date descending" }).props.onClick();
    });
    assert.deepEqual(accountNames(), ["GCP · low", "AWS · high"]);
    await act(async () => {
      renderer.root.findByProps({ "aria-label": "Sort Month to date ascending" }).props.onClick();
    });
    assert.deepEqual(accountNames(), ["AWS · high", "GCP · low"]);
    assert.deepEqual(
      rowsByClassName("weekly-cost__vendor-total").map((row) => [
        row.findByType("strong").children.join(""), row.findAllByType("td").at(-1).children.join(""),
      ]),
      [["AWS total", "$75.00"], ["GCP total", "$450.00"], ["AZURE total", "$0.00"]],
    );
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost flags only row WoW values above 30%", async () => {
  const originalFetch = globalThis.fetch;
  let renderer;
  globalThis.fetch = async () => ({
    ok: true,
    json: async () =>
      weeklyCostReport({
        items: [
          {
            cost_source: "gcp:at-threshold",
            vendor: "gcp",
            account_id: "at-threshold",
            display_name: "at-threshold",
            purpose: "QA",
            last_week_cost: 130,
            previous_week_cost: 100,
            week_wow_pct: 30,
            last_week_share_pct: 33.33,
            previous_month_cost: 100,
          },
          {
            cost_source: "gcp:above-threshold",
            vendor: "gcp",
            account_id: "above-threshold",
            display_name: "above-threshold",
            purpose: "QA",
            last_week_cost: 130.01,
            previous_week_cost: 100,
            week_wow_pct: 30.01,
            last_week_share_pct: 33.33,
            previous_month_cost: 100,
          },
          {
            cost_source: "gcp:no-comparison",
            vendor: "gcp",
            account_id: "no-comparison",
            display_name: "no-comparison",
            purpose: "QA",
            last_week_cost: 0,
            previous_week_cost: 0,
            week_wow_pct: null,
            last_week_share_pct: 33.34,
            previous_month_cost: 0,
          },
        ],
      }),
  });

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });

    const wowCells = renderer.root
      .findByType("tbody")
      .findAllByType("tr")
      .filter((row) => row.props.className === "weekly-cost__account-row")
      .map((row) => row.findAllByType("td")[2]);

    assert.ok(renderer.root.findByProps({ "aria-label": "Sort Week-over-week change descending" }));
    assert.ok(renderer.root.findByProps({ "aria-label": "Sort QA share of list cost descending" }));
    assert.deepEqual(
      wowCells.map((cell) => cell.children.join("")),
      ["30.0%", "30.0%", "—"],
    );
    assert.deepEqual(
      wowCells.map((cell) => cell.props.className),
      [
        "weekly-cost__number weekly-cost__wow",
        "weekly-cost__number weekly-cost__wow weekly-cost__wow--alert",
        "weekly-cost__number weekly-cost__wow",
      ],
    );
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});

test("weekly cost renders and focuses list-cost history without refetching", async () => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  let renderer;
  const points = (first, second) => [
    ["2026-05-24", first],
    ["2026-05-31", 0],
    ["2026-06-07", 0],
    ["2026-06-14", 0],
    ["2026-06-21", 0],
    ["2026-06-28", 0],
    ["2026-07-05", 0],
    ["2026-07-12", second],
  ].map(([week_start, list_cost]) => ({ week_start, list_cost }));
  const report = weeklyCostReport({
    items: [
      {
        cost_source: "gcp:alpha",
        vendor: "gcp",
        account_id: "alpha",
        display_name: "alpha",
        purpose: "A long configured QA purpose",
        last_week_cost: 10,
        previous_week_cost: 0,
        week_wow_pct: null,
        last_week_share_pct: 100,
        previous_month_cost: 10,
      },
    ],
    listCostHistory: weeklyCostHistory([
      {
        cost_source: "gcp:alpha",
        vendor: "gcp",
        account_id: "alpha",
        display_name: "alpha",
        purpose: "A long configured QA purpose",
        total_list_cost: 30,
        points: points(10, 20),
      },
      {
        cost_source: "aws:beta",
        vendor: "aws",
        account_id: "beta",
        display_name: "beta",
        purpose: "Another QA purpose",
        total_list_cost: 15,
        points: points(5, 10),
      },
      ...Array.from({ length: 10 }, (_value, index) => ({
        cost_source: `gcp:filler-${index}`,
        vendor: "gcp",
        account_id: `filler-${index}`,
        display_name: `filler-${index}`,
        purpose: "Additional QA purpose",
        total_list_cost: 2,
        points: points(1, 1),
      })),
      {
        cost_source: "gcp:overflow",
        vendor: "gcp",
        account_id: "overflow",
        display_name: "overflow",
        purpose: "Additional QA purpose",
        total_list_cost: 2,
        points: points(1, 1),
      },
    ]),
  });

  globalThis.fetch = async (url) => {
    requests.push(String(url));
    return { ok: true, json: async () => report };
  };
  globalThis.window = {
    setTimeout(callback) {
      callback();
      return 1;
    },
    clearTimeout() {},
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(WeeklyCostPage));
      await Promise.resolve();
    });

    assert.equal(requests.length, 3);
    assert.match(JSON.stringify(renderer.toJSON()), /last eight complete Sunday–Saturday UTC weeks/);
    assert.ok(renderer.root.findByProps({ role: "img", "aria-label": "Trend chart" }));
    assert.ok(
      renderer.root.findAllByType("h3").some((heading) => heading.children.join("") === "Cost trend"),
    );
    const costTrendLabels = renderer.root
      .findAll((node) => node.props.className === "chart-axis-label chart-axis-label--bottom");
    assert.deepEqual(
      costTrendLabels.map((label) => label.children.join("")),
      [
        "2026-05-24",
        "2026-05-31",
        "2026-06-07",
        "2026-06-14",
        "2026-06-21",
        "2026-06-28",
        "2026-07-05",
        "2026-07-12",
      ],
    );
    assert.ok(
      costTrendLabels.every(
        (label) =>
          label.props.style.fontSize === "9px" &&
          label.props.textAnchor === "end" &&
          label.props.transform === `rotate(45 ${label.props.x} ${label.props.y})`,
      ),
    );
    const overflowColor = "hsl(280 68% 38%)";
    assert.equal(renderer.root.findAllByProps({ className: "chart-legend" }).length, 0);
    assert.deepEqual(accountSelectorLabels(renderer).slice(0, 3), ["All", "GCP · alpha", "AWS · beta"]);
    assert.equal(accountSelectorLabels(renderer).at(-1), "GCP · overflow");
    assert.deepEqual(accountSelectorColors(renderer).slice(0, 2), ["#0072b2", "#d55e00"]);
    assert.equal(accountSelectorColors(renderer).at(-1), overflowColor);
    assert.ok(chartBarColors(renderer).includes(overflowColor));

    const lastHitArea = renderer.root.findAllByProps({ className: "chart-hit-area" }).at(-1);
    await act(async () => {
      lastHitArea.props.onMouseEnter();
    });
    assert.equal(
      renderer.root.findByProps({ className: "chart-tooltip__title" }).children.join(""),
      "2026-07-12 – 2026-07-18",
    );
    await act(async () => {
      lastHitArea.props.onMouseLeave();
    });

    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.props["aria-label"] === "Show GCP · overflow")
        .props.onClick();
    });
    assert.equal(requests.length, 3);
    assert.ok(
      renderer.root
        .findAllByType("button")
        .find((button) => button.props["aria-label"] === "Show GCP · overflow")
        .props["aria-pressed"],
    );
    assert.ok(chartBarColors(renderer).every((color) => color === overflowColor));
    assert.equal(accountSelectorColors(renderer).at(-1), overflowColor);

    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.props["aria-label"] === "Show all accounts")
        .props.onClick();
    });
    assert.equal(requests.length, 3);
    assert.ok(
      renderer.root
        .findAllByType("button")
        .find((button) => button.props["aria-label"] === "Show all accounts")
        .props["aria-pressed"],
    );
    assert.ok(chartBarColors(renderer).includes("#0072b2"));
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
  }
});

function accountSelectorLabels(renderer) {
  return renderer.root
    .findByProps({ className: "dimension-selector weekly-cost__account-selector" })
    .findAllByType("button")
    .map((button) => button.findAllByType("span").at(-1).children.join(""));
}

function accountSelectorColors(renderer) {
  return renderer.root
    .findAllByProps({ className: "weekly-cost__account-selector-dot" })
    .map((dot) => dot.props.style.backgroundColor);
}

function chartBarColors(renderer) {
  return renderer.root
    .findAllByType("rect")
    .filter((rect) => rect.props.opacity === "0.78")
    .map((rect) => rect.props.fill);
}

test("incoming route filters win over cached filters without URL or request oscillation", async () => {
  const requests = [];
  const replacements = [];
  const originalFetch = globalThis.fetch;
  const originalWindow = globalThis.window;
  let currentLocation;
  let navigate;
  let renderer;
  let locationKey = 0;

  globalThis.fetch = async (url) => {
    requests.push(String(url));
    return url === utilizationAccessUrl ? utilizationDenied : { ok: true, json: async () => ({}) };
  };
  globalThis.window = {
    scrollY: 0,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    setTimeout,
    clearTimeout,
  };

  function TestRouter() {
    const [location, setLocation] = useState(() => toLocation(cachedCostUrl));
    const navigator = useMemo(() => {
      function updateLocation(to, state, replace) {
        const nextLocation = toLocation(to, state);
        if (replace) {
          replacements.push(createPath(nextLocation));
          if (replacements.length > 5) {
            // Keep an oscillation regression from hanging the test runner.
            return;
          }
        }
        setLocation(nextLocation);
      }

      return {
        createHref: (to) => createPath(to),
        encodeLocation: (to) => to,
        go: () => {},
        push: (to, state) => updateLocation(to, state, false),
        replace: (to, state) => updateLocation(to, state, true),
      };
    }, []);

    currentLocation = location;
    navigate = navigator.push;
    return React.createElement(
      Router,
      { location, navigator },
      React.createElement(App),
    );
  }

  try {
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(TestRouter));
    });
    await act(async () => navigate(ciStatusUrl));

    requests.length = 0;
    replacements.length = 0;
    await act(async () => navigate(incomingCostUrl));

    const costTrendRequests = requests.filter((url) =>
      url.startsWith("/api/v1/pages/cost-trend?"),
    );
    assert.equal(createPath(currentLocation), incomingCostUrl);
    assert.equal(replacements.length, 0);
    assert.equal(costTrendRequests.length, 1);
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    globalThis.window = originalWindow;
  }

  function toLocation(to, state = null) {
    const parsed = typeof to === "string" ? parsePath(to) : to;
    return {
      pathname: parsed.pathname || "/",
      search: parsed.search || "",
      hash: parsed.hash || "",
      state,
      key: String(locationKey += 1),
    };
  }
});

test("resource breakdown renders identifiers and loads the next page", async () => {
  const originalFetch = globalThis.fetch;
  const requests = [];
  let returnPending = false;
  let renderer;

  globalThis.fetch = async (url) => {
    const request = String(url);
    requests.push(request);
    if (request.startsWith("/api/v1/pages/cost-share")) {
      return {
        ok: true,
        json: async () => ({
          items: [{ name: "alice", value: 5, share_pct: 100 }],
          meta: { total_list_cost: 5 },
        }),
      };
    }
    if (request.startsWith("/api/v1/pages/cost-unmatched-resources")) {
      const secondPage = request.includes("cursor=next-page");
      return {
        ok: true,
        json: async () => ({
          items: returnPending ? [] : [
            secondPage
              ? {
                  resource_key: "bucket",
                  resource_id: null,
                  resource_name: "billing-bucket",
                  service_name: "AmazonS3",
                  labels: "Name=billing-bucket",
                  list_cost: 2,
                  usage_seconds: null,
                }
              : {
                  resource_key: "instance",
                  resource_id: "i-0123456789abcdef0",
                  resource_name: "i-0123456789abcdef0",
                  service_name: "AmazonEC2",
                  labels: "Name=runner",
                  list_cost: 3,
                  usage_seconds: 3600,
                },
          ],
          meta: {
            services: [],
            pending_dates: returnPending ? ["2026-08-10"] : [],
            next_cursor: returnPending || secondPage ? null : "next-page",
          },
        }),
      };
    }
    return {
      ok: true,
      json: async () => ({ items: [], meta: { summary: {} }, summary: {} }),
    };
  };

  try {
    await act(async () => {
      renderer = TestRenderer.create(
        React.createElement(CostPage, {
          filters: {
            start_date: "2026-08-10",
            end_date: "2026-08-10",
            granularity: "week",
            cost_source: "gcp:pingcap-testing-account",
          },
        }),
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    assert.ok(!requests.some((request) => request.startsWith("/api/v1/pages/cost-budget-pace?")));
    assert.ok(!requests.some((request) => request.startsWith("/api/v1/pages/cost-weekly-overview")));
    assert.ok(!requests.some((request) => request.startsWith("/api/v1/pages/cost-unattached-block-volumes")));
    assert.doesNotMatch(
      JSON.stringify(renderer.toJSON()),
      /Fiscal budget|Budget pace|Weekly overview|Unattached Block Volumes/,
    );

    const ownerLabel = renderer.root
      .findAllByProps({ className: "donut-legend__name" })
      .find((node) => node.children.join("") === "alice");
    await act(async () => {
      ownerLabel.parent.props.onClick();
      await Promise.resolve();
      await Promise.resolve();
    });

    const headers = renderer.root
      .findByType("thead")
      .findAllByType("th")
      .map((header) => header.children.join(""));
    assert.deepEqual(headers, ["Resource ID", "Name", "Service", "List cost", "Duration", "Labels"]);
    assert.match(JSON.stringify(renderer.toJSON()), /i-0123456789abcdef0/);

    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.children.join("") === "Load more")
        .props.onClick();
      await Promise.resolve();
      await Promise.resolve();
    });

    assert.match(JSON.stringify(renderer.toJSON()), /billing-bucket/);
    assert.ok(requests.some((request) => request.includes("cursor=next-page")));

    returnPending = true;
    await act(async () => {
      renderer.root
        .findAllByType("button")
        .find((button) => button.children.join("") === "Duration")
        .props.onClick();
      await Promise.resolve();
      await Promise.resolve();
    });
    assert.ok(
      renderer.root
        .findAllByProps({ className: "empty-state" })
        .some((node) => node.children.some(
          (child) => typeof child === "string" && child.includes("Resource data is unavailable for"),
        )),
    );
    assert.equal(
      renderer.root.findByType("a").children.join(""),
      "Refresh the resource-serving projection",
    );
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
  }
});
