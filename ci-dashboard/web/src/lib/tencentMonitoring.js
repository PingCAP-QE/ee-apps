// Numeric console region IDs for the regions supported by utilization collection.
const REGION_IDS = new Map([["ap-hongkong", 5], ["ap-beijing", 8]]);
const CONSOLE = "https://console.cloud.tencent.com";

export function tencentMonitoringLink({ resource_class, machine_id = "", region, cluster_id = "", usage_date }) {
  const regionId = REGION_IDS.get(region);
  if (!regionId) return null;

  if (resource_class === "tke_native" && /^np-[a-z0-9]+(?:-[a-z0-9]+)*$/.test(machine_id) && /^cls-[a-z0-9]+$/.test(cluster_id)) {
    const params = new URLSearchParams({ rid: regionId, clusterId: cluster_id });
    return { kind: "tke_native", href: `${CONSOLE}/tke2/cluster/sub/list/nodeManage/node?${params}` };
  }

  if (resource_class !== "cvm" || !/^ins-[a-z0-9]+$/.test(machine_id) || !/^\d{4}-\d{2}-\d{2}$/.test(usage_date)) return null;
  const day = new Date(`${usage_date}T00:00:00Z`);
  if (Number.isNaN(day.valueOf()) || day.toISOString().slice(0, 10) !== usage_date) return null;
  const params = new URLSearchParams({
    type: "PRESET", configId: "cvm", instanceId: machine_id, regionId,
    from: `${usage_date}T00:00:00+08:00`, to: `${usage_date}T23:59:59+08:00`,
  });
  return {
    kind: "cvm",
    href: `${CONSOLE}/monitor/dashboard/dashboards/r/0d6ygvlym66edjx6/yun-fu-wu-qi-cvm?${params}`,
  };
}
