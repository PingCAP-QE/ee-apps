export const CI_STATUS_PATH = "/ci-status";
export const MIGRATE_STATUS_PATH = "/migrate-status";
export const RUNTIME_INSIGHTS_PATH = "/runtime-insights";
export const COST_PATH = "/cost";
export const WEEKLY_COST_PATH = "/qa-cost-weekly";
export const CI_WEEKLY_COST_PATH = "/ci-cost-weekly";
export const UTILIZATION_PATH = "/utilization";
export const DATA_SYNC_PATH = "/admin/data-sync";
export const DEFAULT_UTILIZATION_ACCOUNT = "100050658403";
export const ALL_COST_SOURCES = "all";
export const DEFAULT_COST_SOURCE = "gcp:pingcap-testing-account";
export const COST_DEFAULT_LAG_DAYS = 3;
export const FILTER_QUERY_KEYS = [
  "start_date",
  "end_date",
  "repo",
  "branch",
  "job_name",
  "cloud_phase",
  "issue_status",
  "cost_source",
  "owner_include",
  "owner_exclude",
  "team_include",
  "team_exclude",
  "project_include",
  "project_exclude",
  "granularity",
];
const UTILIZATION_DETAIL_KEYS = ["machine_id", "region", "cluster_id", "resource_class", "label_key", "label_value", "group_by"];
const UTILIZATION_QUERY_KEYS = ["account_id", "start_date", "end_date", ...UTILIZATION_DETAIL_KEYS];

export function readUtilizationAccount(search) {
  return new URLSearchParams(search).get("account_id") || DEFAULT_UTILIZATION_ACCOUNT;
}
const UTILIZATION_MAX_DAYS = 31;

export const WEEK_GRANULARITY_PATHS = new Set([
  RUNTIME_INSIGHTS_PATH,
  COST_PATH,
]);
export const NAV_PATHS = [
  "/",
  CI_STATUS_PATH,
  "/flaky",
  MIGRATE_STATUS_PATH,
  COST_PATH,
  WEEKLY_COST_PATH,
  CI_WEEKLY_COST_PATH,
  UTILIZATION_PATH,
  DATA_SYNC_PATH,
  RUNTIME_INSIGHTS_PATH,
];

export function buildDefaultFilters(defaultRange, pathname) {
  const costRange = pathname === COST_PATH ? getLaggedCostDefaultRange(defaultRange) : defaultRange;
  const baseFilters = {
    repo: "",
    branch: "",
    job_name: "",
    cloud_phase: "",
    issue_status: "",
    cost_source: pathname === COST_PATH ? DEFAULT_COST_SOURCE : "",
    owner_include: "",
    owner_exclude: "",
    team_include: "",
    team_exclude: "",
    project_include: "",
    project_exclude: "",
    granularity: WEEK_GRANULARITY_PATHS.has(pathname) ? "week" : "day",
    start_date: costRange.start_date,
    end_date: costRange.end_date,
  };

  if (pathname === "/flaky") {
    return {
      ...baseFilters,
      repo: "pingcap/tidb",
      branch: "master",
      issue_status: "closed",
    };
  }

  return baseFilters;
}

export function getCostBucketOptions({ start_date, end_date }) {
  const start = parseCostDate(start_date);
  const end = parseCostDate(end_date);
  const validRange = start && end && start <= end;
  const weekLimit = start && new Date(start);
  if (weekLimit) {
    weekLimit.setUTCMonth(start.getUTCMonth() + 2, 1);
    const monthEnd = new Date(weekLimit);
    monthEnd.setUTCMonth(monthEnd.getUTCMonth() + 1, 0);
    weekLimit.setUTCDate(Math.min(start.getUTCDate(), monthEnd.getUTCDate()));
  }
  const invalidRangeReason = "Select valid start and end dates, with Start on or before End.";
  const dayAllowed = Boolean(validRange && (end - start) / 86400000 + 1 <= 14);
  const weekAllowed = Boolean(validRange && end < weekLimit);

  return [
    {
      value: "day",
      label: "Day",
      disabled: !dayAllowed,
      reason: dayAllowed ? "" : validRange
        ? "Day requires at most 14 days, including both dates."
        : invalidRangeReason,
    },
    {
      value: "week",
      label: "Week",
      disabled: !weekAllowed,
      reason: weekAllowed ? "" : validRange
        ? `Week requires End before ${weekLimit.toISOString().slice(0, 10)} (Start + 2 calendar months).`
        : invalidRangeReason,
    },
    { value: "month", label: "Month", disabled: false, reason: "" },
  ];
}

function parseCostDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(date.getTime()) && date.getUTCFullYear() > 0
    && date.toISOString().slice(0, 10) === value ? date : null;
}

export function normalizeFiltersForPath(pathname, filters) {
  const next = { ...filters };
  const allowedGranularities = new Set(["day", "week", "month"]);
  if (!allowedGranularities.has(next.granularity)) {
    next.granularity = WEEK_GRANULARITY_PATHS.has(pathname) ? "week" : "day";
  }
  if (WEEK_GRANULARITY_PATHS.has(pathname) && pathname !== COST_PATH) {
    next.granularity = "week";
  }
  if (pathname === COST_PATH) {
    const latestCostDate = getLatestCostDate();
    if (parseCostDate(next.end_date) && next.end_date > latestCostDate) {
      next.end_date = latestCostDate;
    }
    const bucketOptions = getCostBucketOptions(next);
    const selectedIndex = bucketOptions.findIndex((option) => option.value === next.granularity);
    next.granularity = bucketOptions.slice(selectedIndex).find((option) => !option.disabled).value;
    next.repo = "";
    next.branch = "";
    next.job_name = "";
    next.cloud_phase = "";
    next.issue_status = "";
    next.cost_source = next.cost_source || DEFAULT_COST_SOURCE;
  } else {
    next.cost_source = "";
    next.owner_include = "";
    next.owner_exclude = "";
    next.team_include = "";
    next.team_exclude = "";
    next.project_include = "";
    next.project_exclude = "";
  }
  return next;
}

export function readFiltersFromSearch(defaultRange, pathname, search, utilizationStatus) {
  if (pathname === DATA_SYNC_PATH) return {};
  const params = new URLSearchParams(search);
  if (pathname === UTILIZATION_PATH) {
    const next = Object.fromEntries(UTILIZATION_QUERY_KEYS.map((key) => [key, params.get(key) || ""]));
    next.account_id ||= DEFAULT_UTILIZATION_ACCOUNT;
    const { machine_report_window: defaultDates, machine_window: bounds } =
      utilizationStatus?.machine_report_window && utilizationStatus?.machine_window
        ? utilizationStatus : getUtilizationDateWindows();
    if (utilizationStatus) {
      const isAws = utilizationStatus.vendor === "aws";
      const isAzure = utilizationStatus.vendor === "azure";
      const classes = isAws ? ["ec2"] : isAzure ? ["azure_vm", "azure_vmss"] : ["cvm", "tke_native"];
      if (!classes.includes(next.resource_class)) next.resource_class = "";
      if (isAws || isAzure) next.cluster_id = "";
      for (const key of ["machine_id", "region", "cluster_id", "label_value"]) next[key] = next[key].slice(0, 512);
      const labels = isAws || isAzure ? [] : utilizationStatus.label_keys || [];
      if (!labels.includes(next.group_by)) next.group_by = "";
      if (!labels.includes(next.label_key)) {
        next.label_key = "";
        next.label_value = "";
      }
    }
    const selectedStart = parseCostDate(next.start_date) ? next.start_date : "";
    const selectedEnd = parseCostDate(next.end_date) ? next.end_date : "";
    return normalizeUtilizationDates({
      ...next,
      start_date: selectedStart || defaultDates.start_date,
      end_date: selectedEnd || defaultDates.end_date,
    }, bounds, selectedStart && !selectedEnd ? "start_date" : "end_date");
  }
  const next = buildDefaultFilters(defaultRange, pathname);
  FILTER_QUERY_KEYS.forEach((key) => {
    if (params.has(key)) {
      next[key] = params.get(key) || "";
    }
  });
  return normalizeFiltersForPath(pathname, next);
}

export function buildFilterSearch(filters, pathname) {
  if (pathname === "/" || pathname === WEEKLY_COST_PATH || pathname === CI_WEEKLY_COST_PATH || pathname === DATA_SYNC_PATH) {
    return "";
  }
  const isUtilization = pathname === UTILIZATION_PATH;
  const normalized = isUtilization ? filters : normalizeFiltersForPath(pathname, filters);
  const defaults = pathname === "/flaky" ? buildDefaultFilters(normalized, pathname) : {};
  const params = new URLSearchParams();
  (isUtilization ? UTILIZATION_QUERY_KEYS : FILTER_QUERY_KEYS).forEach((key) => {
    const value = normalized[key];
    // Flaky's All choices must not become non-empty defaults on URL round trips.
    if (value !== undefined && value !== null && (value !== "" || Boolean(defaults[key]))) {
      params.set(key, String(value));
    }
  });
  const query = params.toString();
  return query ? `?${query}` : "";
}

export function sameFilters(left, right) {
  return [...FILTER_QUERY_KEYS, "account_id", ...UTILIZATION_DETAIL_KEYS].every((key) => (left?.[key] || "") === (right?.[key] || ""));
}

export function buildNavSearchByPath(filtersByPath, defaultRange, currentFilters, currentPath) {
  const activeRangeIsDefault =
    currentFilters.start_date === defaultRange.start_date && currentFilters.end_date === defaultRange.end_date;

  return NAV_PATHS.reduce((accumulator, pathname) => {
    const hasRouteFilters = Boolean(filtersByPath[pathname]);
    const routeFilters = filtersByPath[pathname] || buildDefaultFilters(defaultRange, pathname);
    if (pathname === UTILIZATION_PATH) {
      accumulator[pathname] = buildFilterSearch(filtersByPath[pathname] || {}, pathname);
      return accumulator;
    }
    const keepRouteDates = currentPath === UTILIZATION_PATH || currentPath === DATA_SYNC_PATH || (pathname === COST_PATH && !hasRouteFilters && activeRangeIsDefault);
    return {
      ...accumulator,
      [pathname]: buildFilterSearch(
        {
          ...routeFilters,
          start_date: keepRouteDates ? routeFilters.start_date : currentFilters.start_date,
          end_date: keepRouteDates ? routeFilters.end_date : currentFilters.end_date,
        },
        pathname,
      ),
    };
  }, {});
}

function shiftDate(value, days) {
  return new Date(Date.parse(value) + days * 86_400_000).toISOString().slice(0, 10);
}

export function getUtilizationDateWindows(now = new Date()) {
  const end_date = new Date(now.getTime() + 8 * 3_600_000).toISOString().slice(0, 10); // Beijing (UTC+8).
  return {
    machine_window: { start_date: shiftDate(end_date, -364), end_date },
    machine_report_window: { start_date: shiftDate(end_date, -29), end_date },
  };
}

export function normalizeUtilizationDates(filters, bounds, anchor) {
  const clamp = (value) => value < bounds.start_date ? bounds.start_date : value > bounds.end_date ? bounds.end_date : value;
  let start_date = clamp(filters.start_date);
  let end_date = clamp(filters.end_date);
  // Keep the date the user changed and move the opposite boundary only when needed.
  if (anchor === "start_date") {
    const lastEnd = shiftDate(start_date, UTILIZATION_MAX_DAYS - 1);
    end_date = end_date < start_date ? start_date : end_date > lastEnd ? lastEnd : end_date;
  } else {
    const firstStart = shiftDate(end_date, 1 - UTILIZATION_MAX_DAYS);
    start_date = start_date > end_date ? end_date : start_date < firstStart ? firstStart : start_date;
  }
  return { ...filters, start_date, end_date };
}

export function getLatestCostDate(referenceDate = new Date()) {
  const end = new Date(referenceDate);
  end.setUTCDate(end.getUTCDate() - COST_DEFAULT_LAG_DAYS);
  return end.toISOString().slice(0, 10);
}

function getLaggedCostDefaultRange(defaultRange) {
  const endDate = getLatestCostDate(`${defaultRange.end_date}T00:00:00Z`);
  return {
    start_date: `${endDate.slice(0, 8)}01`,
    end_date: endDate,
  };
}
