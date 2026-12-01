import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import React from "react";
import TestRenderer, { act } from "react-test-renderer";
import { createServer } from "vite";

const dates = { start_date: "2026-11-02", end_date: "2026-11-06" };

function machine(machine_id, cpu, memory, status) {
  return { machine_id, region: "ap-beijing", cluster_id: "cls-test", resource_class: "tke_native", status,
    metrics: { cpu: { avg: cpu }, memory: { avg: memory } } };
}

const fleet = {
  ...dates, available: true, metrics: {}, daily_trend: [],
  items: [machine("at80", 1, 80, "spike"), machine("at60", 60, 4, "keep"), machine("flagged40", 40, 39.9, "load"),
    machine("at20", 2, 20, "low"), machine("zero", 0, 0, "thin"), machine("below20", 19.9, 10, "thin"),
    machine("limited40", 40, 39.9, "thin"), machine("missing", 30, null, "thin")],
};

function text(node) {
  return typeof node === "string" ? node : node.children.map(text).join("");
}

test("scatter colors paired averages by default and switches to screening without losing selection", async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), "ci-machine-report-vite-"));
  const originalFetch = globalThis.fetch;
  const requests = [];
  let server;
  let renderer;
  try {
    server = await createServer({
      appType: "custom", logLevel: "silent", server: { middlewareMode: true }, configLoader: "runner", cacheDir,
    });
    const { default: MachineUtilizationReport } = await server.ssrLoadModule("/src/components/MachineUtilizationReport.jsx");
    globalThis.fetch = async (url) => {
      const request = new URL(url, "http://localhost");
      requests.push(request);
      return { ok: true, json: async () => request.pathname.endsWith("/machine-report") ? fleet : { available: false } };
    };
    await act(async () => {
      renderer = TestRenderer.create(React.createElement(MachineUtilizationReport, {
        dates, accountId: "100050658403", isAws: false, reasons: {},
      }));
    });

    const dots = () => renderer.root.findAll((node) => node.type === "circle" && node.props.role === "button");
    const dotName = (dot) => dot.props["aria-label"].split(" · ")[0];
    const dotByName = (name) => dots().find((dot) => dotName(dot) === name);
    const button = (label) => renderer.root.findAllByType("button").find((node) => text(node) === label);
    const averageLegend = () => renderer.root.findByProps({ "aria-label": "Higher CPU or Memory interval average (%)" });

    assert.equal(button("Average bands").props["aria-pressed"], true);
    assert.deepEqual(dots().map(dotName), ["zero", "below20", "at20", "flagged40", "limited40", "at60", "at80"]);
    assert.match(text(dotByName("zero")), /CPU 0\.0% · Memory 0\.0% · Average band: <20% · Screening: Limited samples/);
    const bands = ["<20%", "20–<40%", "40–<60%", "60–<80%", "≥80%"];
    const legendItems = averageLegend().findAllByProps({ className: "chart-legend__item" });
    assert.deepEqual(legendItems.map(text), bands);
    const colors = ["zero", "at20", "limited40", "at60", "at80"].map((name, i) => {
      const dot = dotByName(name);
      const hollow = i < 2;
      const swatch = legendItems[i].findByProps({ className: "chart-legend__swatch" });
      assert.ok(text(dot).includes(`Average band: ${bands[i]}`));
      assert.equal(dot.props.strokeWidth, hollow ? 1 : 0);
      assert.equal(dot.props.fill, hollow ? "transparent" : dot.props.stroke);
      assert.equal(swatch.props.style.backgroundColor, dot.props.fill);
      return dot.props.stroke;
    });
    assert.equal(new Set(colors).size, 5);
    assert.equal(dotByName("below20").props.fill, "transparent");
    assert.equal(dotByName("below20").props.stroke, colors[0]);

    await act(async () => dotByName("zero").props.onClick());
    assert.equal(dots().at(-1).props["aria-pressed"], true);
    assert.equal(requests.at(-1).searchParams.get("machine_id"), "zero");
    const requestCount = requests.length;
    await act(async () => button("Screening signals").props.onClick());
    assert.equal(button("Screening signals").props["aria-pressed"], true);
    assert.equal(dotName(dots().at(-1)), "zero");
    assert.equal(dots().at(-1).props["aria-pressed"], true);
    assert.ok(dots().indexOf(dotByName("limited40")) < dots().indexOf(dotByName("flagged40")),
      "a flagged point paints on top of an overlapping limited-samples point");
    assert.equal(dotByName("limited40").props.fill, "white");
    assert.equal(dotByName("limited40").props.strokeWidth, 2);
    assert.doesNotMatch(text(dotByName("limited40")), /Average band/);
    assert.match(text(renderer.root.findByProps({ "aria-label": "Screening signals" })), /Limited samples/);
    assert.equal(requests.length, requestCount);

    await act(async () => dotByName("zero").props.onClick());
    assert.ok(dots().every((dot) => !dot.props["aria-pressed"]));
  } finally {
    await act(async () => renderer?.unmount());
    globalThis.fetch = originalFetch;
    await server?.close();
    await rm(cacheDir, { recursive: true, force: true });
  }
});
