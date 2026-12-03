const DAY_MS = 86_400_000;

export function awsMonitoringLink({ resource_class, machine_id = "", region, usage_date }, now = Date.now()) {
  // China and GovCloud use different console endpoints; this link is for commercial regions.
  if (resource_class !== "ec2" || !/^i-(?:[0-9a-f]{8}|[0-9a-f]{17})$/.test(machine_id)
    || !/^(?:af|ap|ca|eu|il|me|mx|sa|us)-[a-z]+-\d+$/.test(region)
    || !/^\d{4}-\d{2}-\d{2}$/.test(usage_date)) return null;
  const day = new Date(`${usage_date}T00:00:00Z`);
  if (Number.isNaN(day.valueOf()) || day.toISOString().slice(0, 10) !== usage_date) return null;

  const start = day.valueOf() - 8 * 60 * 60 * 1000;
  // CloudWatch retains five-minute points for 63 days, then only hourly points.
  const period = now - start > 63 * DAY_MS ? 3600 : 300;
  const graph = {
    metrics: ["Average", "Maximum"].map((stat) => [
      "AWS/EC2", "CPUUtilization", "InstanceId", machine_id, { stat, period },
    ]),
    view: "timeSeries", stacked: false, region,
    start: new Date(start).toISOString(), end: new Date(start + DAY_MS).toISOString(),
  };
  return {
    kind: "ec2",
    href: `https://${region}.console.aws.amazon.com/cloudwatch/deeplink.js?region=${region}#metricsV2:graph=${encodeURIComponent(JSON.stringify(graph))}`,
  };
}
