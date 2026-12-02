import assert from "node:assert/strict";
import { test } from "node:test";

import { tencentMonitoringLink } from "./tencentMonitoring.js";

const cvm = { resource_class: "cvm", machine_id: "ins-example", region: "ap-beijing", usage_date: "2026-11-18", cluster_id: "" };
const native = { ...cvm, resource_class: "tke_native", machine_id: "np-example-node", cluster_id: "cls-example" };

for (const [region, id] of [["ap-beijing", "8"], ["ap-hongkong", "5"]]) {
  test(`CVM ${region} opens the instance's Beijing calendar day`, () => {
    const link = tencentMonitoringLink({ ...cvm, region });
    const url = new URL(link.href);
    assert.equal(link.kind, "cvm");
    assert.equal(url.origin, "https://console.cloud.tencent.com");
    assert.equal(url.pathname, "/monitor/dashboard/dashboards/r/0d6ygvlym66edjx6/yun-fu-wu-qi-cvm");
    assert.deepEqual(Object.fromEntries(url.searchParams), {
      type: "PRESET", configId: "cvm", instanceId: cvm.machine_id, regionId: id,
      from: "2026-11-18T00:00:00+08:00", to: "2026-11-18T23:59:59+08:00",
    });
    assert.equal(Date.parse(url.searchParams.get("from")), Date.UTC(2026, 10, 17, 16));
    assert.equal(Date.parse(url.searchParams.get("to")) - Date.parse(url.searchParams.get("from")), 86_399_000);
  });

  test(`TKE ${region} opens only the cluster node list, not a fake machine-day deep link`, () => {
    const link = tencentMonitoringLink({ ...native, region });
    const url = new URL(link.href);
    assert.equal(link.kind, "tke_native");
    assert.equal(url.origin, "https://console.cloud.tencent.com");
    assert.equal(url.pathname, "/tke2/cluster/sub/list/nodeManage/node");
    assert.deepEqual(Object.fromEntries(url.searchParams), { rid: id, clusterId: native.cluster_id });
    assert.ok(!url.href.includes(native.machine_id));
    assert.ok(!url.searchParams.has("from") && !url.searchParams.has("to"));
  });
}

test("native node identities accept the collector's multi-segment ID grammar", () => {
  assert.equal(tencentMonitoringLink({ ...native, machine_id: "np-a-b-c" }).kind, "tke_native");
});

test("leap dates are preserved without browser-timezone conversion", () => {
  const url = new URL(tencentMonitoringLink({ ...cvm, usage_date: "2024-02-29" }).href);
  assert.equal(url.searchParams.get("from"), "2024-02-29T00:00:00+08:00");
});

for (const [label, item] of [
  ["unknown region", { ...cvm, region: "ap-unknown" }],
  ["inherited object key is not a region", { ...native, region: "constructor" }],
  ["missing region", { ...native, region: undefined }],
  ["missing node ID", { ...native, machine_id: undefined }],
  ["missing cluster", { ...native, cluster_id: undefined }],
  ["invalid cluster", { ...native, cluster_id: "cls-x&rid=1" }],
  ["CVM class with native ID", { ...native, resource_class: "cvm" }],
  ["native class with CVM ID", { ...native, machine_id: cvm.machine_id }],
  ["unsupported class", { ...native, resource_class: "ec2" }],
  ["invalid instance ID", { ...cvm, machine_id: "ins-x&regionId=1" }],
  ["missing date", { ...cvm, usage_date: undefined }],
  ["malformed date", { ...cvm, usage_date: "2026-1-18" }],
  ["invalid date", { ...cvm, usage_date: "2026-02-30" }],
  ["invalid month", { ...cvm, usage_date: "2026-13-01" }],
]) {
  test(`does not fabricate a monitoring link: ${label}`, () => assert.equal(tencentMonitoringLink(item), null));
}
