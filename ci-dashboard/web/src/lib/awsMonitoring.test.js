import assert from "node:assert/strict";
import { test } from "node:test";

import { awsMonitoringLink } from "./awsMonitoring.js";

const ec2 = {
  resource_class: "ec2", machine_id: "i-00ffd835ba318421f", region: "ap-southeast-2",
  usage_date: "2026-11-28", cluster_id: "",
};
const now = Date.parse("2026-12-03T00:00:00Z");
const graphFrom = (link) => JSON.parse(new URLSearchParams(new URL(link.href).hash.slice("#metricsV2:".length)).get("graph"));

for (const [time, period] of [
  ["2027-01-29T15:59:59.999Z", 300],
  ["2027-01-29T16:00:00.000Z", 300],
  ["2027-01-29T16:00:00.001Z", 3600],
]) {
  test(`CloudWatch period is ${period}s at ${time}, based on the UTC window start`, () => {
    const graph = graphFrom(awsMonitoringLink(ec2, Date.parse(time)));
    assert.deepEqual(graph.metrics.map((metric) => metric.at(-1).period), [period, period]);
  });
}

test("EC2 monitoring opens the verified instance and full Beijing day in CloudWatch", () => {
  const link = awsMonitoringLink(ec2, now);
  const url = new URL(link.href);
  assert.equal(link.kind, "ec2");
  assert.equal(url.origin, "https://ap-southeast-2.console.aws.amazon.com");
  assert.equal(url.pathname, "/cloudwatch/deeplink.js");
  assert.deepEqual(Object.fromEntries(url.searchParams), { region: "ap-southeast-2" });
  assert.ok(url.hash.startsWith("#metricsV2:graph=%7B"));
  assert.deepEqual(graphFrom(link), {
    metrics: [
      ["AWS/EC2", "CPUUtilization", "InstanceId", "i-00ffd835ba318421f", { stat: "Average", period: 300 }],
      ["AWS/EC2", "CPUUtilization", "InstanceId", "i-00ffd835ba318421f", { stat: "Maximum", period: 300 }],
    ],
    view: "timeSeries", stacked: false, region: "ap-southeast-2",
    start: "2026-11-27T16:00:00.000Z", end: "2026-11-28T16:00:00.000Z",
  });
});

for (const [day, start, end] of [
  ["2024-02-29", "2024-02-28T16:00:00.000Z", "2024-02-29T16:00:00.000Z"],
  ["2026-01-01", "2025-12-31T16:00:00.000Z", "2026-01-01T16:00:00.000Z"],
  ["2026-03-01", "2026-02-28T16:00:00.000Z", "2026-03-01T16:00:00.000Z"],
]) {
  test(`Beijing calendar day ${day} keeps its exact UTC boundaries`, () => {
    const graph = graphFrom(awsMonitoringLink({ ...ec2, usage_date: day }, now));
    assert.equal(graph.start, start);
    assert.equal(graph.end, end);
  });
}

for (const region of ["us-west-2", "eu-central-1", "ap-southeast-2"]) {
  test(`commercial region ${region} and legacy EC2 IDs are preserved`, () => {
    const link = awsMonitoringLink({ ...ec2, region, machine_id: "i-1234abcd" }, now);
    assert.equal(new URL(link.href).hostname, `${region}.console.aws.amazon.com`);
    assert.equal(graphFrom(link).region, region);
    assert.equal(graphFrom(link).metrics[0][3], "i-1234abcd");
  });
}

for (const [label, item] of [
  ["Tencent class", { ...ec2, resource_class: "cvm" }],
  ["missing instance", { ...ec2, machine_id: undefined }],
  ["invalid instance", { ...ec2, machine_id: "i-aws" }],
  ["injected instance", { ...ec2, machine_id: 'i-1234abcd\"&region=us-west-2' }],
  ["missing region", { ...ec2, region: undefined }],
  ["malformed region", { ...ec2, region: "ap-unknown" }],
  ["injected region", { ...ec2, region: "us-east-1.evil.example" }],
  ["China partition", { ...ec2, region: "cn-north-1" }],
  ["GovCloud partition", { ...ec2, region: "us-gov-west-1" }],
  ["missing date", { ...ec2, usage_date: undefined }],
  ["malformed date", { ...ec2, usage_date: "2026-1-01" }],
  ["impossible day", { ...ec2, usage_date: "2026-02-30" }],
  ["non-leap day", { ...ec2, usage_date: "2026-02-29" }],
  ["invalid month", { ...ec2, usage_date: "2026-13-01" }],
]) {
  test(`does not fabricate an AWS monitoring link: ${label}`, () => assert.equal(awsMonitoringLink(item, now), null));
}
