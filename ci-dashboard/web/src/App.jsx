import { useCallback, useEffect, useState } from "react";
import { Route, Routes, useLocation, useMatch, useNavigate } from "react-router-dom";

import { EmptyState } from "./components/charts";
import { DashboardLayout } from "./components/layout";
import WeeklySummaryPage from "./pages/WeeklySummaryPage";
import DataSyncPage from "./pages/DataSyncPage";
import BuildTrendPage from "./pages/BuildTrendPage";
import MigrateStatusPage from "./pages/MigrateStatusPage";
import FlakyPage from "./pages/FlakyPage";
import RuntimeInsightsPage from "./pages/RuntimeInsightsPage";
import CostPage from "./pages/CostPage";
import WeeklyCostPage from "./pages/WeeklyCostPage";
import CICostWeeklyPage from "./pages/CICostWeeklyPage";
import UtilizationPage, { isUtilizationReady, UtilizationDetailFilters } from "./pages/UtilizationPage";
import {
  buildCostSourceOptions,
  buildScopeLabel,
  getDefaultDateRange,
  useApiData,
} from "./lib/api";
import {
  buildFilterSearch,
  buildNavSearchByPath,
  CI_STATUS_PATH,
  CI_WEEKLY_COST_PATH,
  COST_PATH,
  DEFAULT_COST_SOURCE,
  DEFAULT_UTILIZATION_ACCOUNT,
  DATA_SYNC_PATH,
  getUtilizationDateWindows,
  MIGRATE_STATUS_PATH,
  normalizeUtilizationDates,
  readUtilizationAccount,
  WEEKLY_COST_PATH,
  UTILIZATION_PATH,
  readFiltersFromSearch,
  RUNTIME_INSIGHTS_PATH,
  sameFilters,
} from "./lib/filterUrl";

const REPO_OPTIONS = [
  { value: "pingcap/docs", label: "pingcap/docs" },
  { value: "pingcap/ticdc", label: "pingcap/ticdc" },
  { value: "pingcap/tidb", label: "pingcap/tidb" },
  { value: "pingcap/tiflash", label: "pingcap/tiflash" },
  { value: "pingcap/tiflow", label: "pingcap/tiflow" },
  { value: "tidbcloud/cloud-storage-engine", label: "tidbcloud/cloud-storage-engine" },
  { value: "tikv/pd", label: "tikv/pd" },
  { value: "tikv/tikv", label: "tikv/tikv" },
];

// Keep the selector usable while status loads or if it cannot provide the catalog.
const UTILIZATION_ACCOUNTS = [
  { account_id: DEFAULT_UTILIZATION_ACCOUNT, label: "Tencent CICD", vendor: "tencent" },
  { account_id: "946646677266", label: "AWS qa-infra-dev", vendor: "aws" },
  { account_id: "aaa5414d-7537-4e24-99bd-a7a841221810", label: "Azure Dev", vendor: "azure" },
];

export default function App() {
  const [defaultRange] = useState(() => getDefaultDateRange());
  const [costBreakdownGroupBy, setCostBreakdownGroupBy] = useState("owner");
  const location = useLocation();
  const navigate = useNavigate();
  const isUtilizationPage = Boolean(useMatch(UTILIZATION_PATH));
  const isDataSyncPage = Boolean(useMatch(DATA_SYNC_PATH));
  const pathname = isUtilizationPage ? UTILIZATION_PATH : isDataSyncPage ? DATA_SYNC_PATH : location.pathname;
  const utilizationAccess = useApiData("/api/v1/utilization/access");
  const [accessRevoked, setAccessRevoked] = useState(false);
  const revokeUtilizationAccess = useCallback(() => setAccessRevoked(true), []);
  const canViewUtilization = utilizationAccess.data?.allowed === true && !accessRevoked;
  const showUtilization = isUtilizationPage && canViewUtilization;
  const accountId = showUtilization ? readUtilizationAccount(location.search) : "";
  const statusParams = { account_id: accountId };
  const statusResponse = useApiData("/api/v1/utilization/status", statusParams, showUtilization);
  const utilizationStatus = statusResponse.responseKey === JSON.stringify(statusParams) && !statusResponse.loading
    ? statusResponse : { loading: true, data: null, error: null };
  const utilizationAccounts = utilizationStatus.data?.accounts?.length ? utilizationStatus.data.accounts : UTILIZATION_ACCOUNTS;
  const utilizationAccount = utilizationAccounts.find((account) => account.account_id === accountId)
    || { account_id: accountId, label: "Unknown account" };
  const utilizationReady = showUtilization && isUtilizationReady(utilizationStatus);
  const utilizationWindows = utilizationReady ? utilizationStatus.data : null;
  const utilizationBounds = showUtilization
    ? utilizationWindows?.machine_window || getUtilizationDateWindows().machine_window : undefined;
  // Remember route-specific selections only when building links to other dashboard tabs.
  const [filtersByPath, setFiltersByPath] = useState(() => ({
    [pathname]: readFiltersFromSearch(defaultRange, pathname, location.search),
  }));
  const filters = readFiltersFromSearch(defaultRange, pathname, location.search, utilizationWindows);
  const isCostPage = pathname === COST_PATH;
  const isWeeklySummaryPage = pathname === "/";
  const isWeeklyCostPage = pathname === WEEKLY_COST_PATH;
  const isCIWeeklyCostPage = pathname === CI_WEEKLY_COST_PATH;
  const needsCIFilters = !isCostPage && !isWeeklySummaryPage && !isWeeklyCostPage && !isCIWeeklyCostPage && !isUtilizationPage && !isDataSyncPage;

  useEffect(() => {
    const urlFilters = readFiltersFromSearch(defaultRange, pathname, location.search, utilizationWindows);
    setFiltersByPath((current) => {
      if (sameFilters(current[pathname], urlFilters)) {
        return current;
      }

      return {
        ...current,
        [pathname]: urlFilters,
      };
    });
  }, [defaultRange, pathname, location.search, utilizationWindows]);

  // Canonicalize bookmarked and browser-history URLs. Local filter changes already
  // navigate to the same canonical search string, so this is a no-op for those changes.
  useEffect(() => {
    if (isUtilizationPage && !utilizationReady) return;
    const nextSearch = buildFilterSearch(filters, pathname);
    if (nextSearch === location.search && pathname === location.pathname) {
      return;
    }
    navigate({ pathname, search: nextSearch }, { replace: true });
  }, [filters, isUtilizationPage, utilizationReady, pathname, location.pathname, location.search, navigate]);

  const jobs = useApiData(
    "/api/v1/filters/jobs",
    {
      repo: filters.repo,
      branch: filters.branch,
      start_date: filters.start_date,
      end_date: filters.end_date,
    },
    needsCIFilters,
  );
  const branches = useApiData(
    "/api/v1/filters/branches",
    {
      repo: filters.repo,
      start_date: filters.start_date,
      end_date: filters.end_date,
    },
    needsCIFilters,
  );
  const cloudPhases = useApiData("/api/v1/filters/cloud-phases", {
    repo: filters.repo,
    branch: filters.branch,
    job_name: filters.job_name,
    start_date: filters.start_date,
    end_date: filters.end_date,
  }, needsCIFilters);
  const costSources = useApiData(
    "/api/v1/pages/cost-sources",
    {},
    isCostPage,
  );
  const costFilterValues = useApiData(
    "/api/v1/pages/cost-filter-values",
    {
      start_date: filters.start_date,
      end_date: filters.end_date,
      granularity: filters.granularity,
      cost_source: filters.cost_source,
    },
    isCostPage,
  );
  const costSourceOptions = buildCostSourceOptions(
    costSources.data?.items,
    filters.cost_source || DEFAULT_COST_SOURCE,
  );
  const selectedCostSource = costSourceOptions.find(
    (item) => item.value === (filters.cost_source || DEFAULT_COST_SOURCE),
  ) || costSourceOptions[0];

  function handleFilterChange(key, value) {
    if (!isCostPage && (key === "start_date" || key === "end_date") && !value) {
      return;
    }
    let nextFilters = {
      ...filters,
      ...(typeof key === "object" ? key : { [key]: value }),
    };
    if (key === "repo") {
      nextFilters.branch = "";
      nextFilters.job_name = "";
    }
    if (key === "branch") {
      nextFilters.job_name = "";
    }
    if (isUtilizationPage && key === "account_id") {
      // Dates are shared; machine and workload details belong to the old account.
      nextFilters = { account_id: value, start_date: filters.start_date, end_date: filters.end_date };
    }
    if (isUtilizationPage && (key === "start_date" || key === "end_date")) {
      nextFilters = normalizeUtilizationDates(nextFilters, utilizationBounds, key);
    }
    if (isUtilizationPage && key === "label_key") {
      nextFilters.label_value = "";
    }
    navigate(
      {
        pathname,
        search: buildFilterSearch(nextFilters, pathname),
      },
      { replace: true },
    );
  }

  const navSearchByPath = buildNavSearchByPath(filtersByPath, defaultRange, filters, pathname);

  const filterOptions = {
    isCostPage,
    repos: REPO_OPTIONS,
    branches: branches.data?.items || [],
    jobs: jobs.data?.items || [],
    cloudPhases: cloudPhases.data?.items || [],
    costSources: costSourceOptions,
    costFilterValues: costFilterValues.data?.items || {},
    scopeLabel: showUtilization
      ? `Resource Utilization · ${utilizationAccount.label}`
      : buildScopeLabel(filters, pathname, selectedCostSource?.label),
    utilizationAccounts: showUtilization ? utilizationAccounts : null,
    dateBounds: utilizationBounds,
    dateNote: "Defaults to the last 30 Beijing dates, including today. Select up to 31 days.",
  };

  return (
    <DashboardLayout
      filters={filters}
      onFilterChange={handleFilterChange}
      filterOptions={filterOptions}
      navSearchByPath={navSearchByPath}
      canViewUtilization={canViewUtilization}
      showFilters={needsCIFilters || isCostPage || showUtilization}
      filterDetails={utilizationReady && <UtilizationDetailFilters filters={filters}
        onFilterChange={handleFilterChange} status={utilizationStatus} />}
      costBreakdownGroupBy={costBreakdownGroupBy}
      onCostBreakdownGroupByChange={setCostBreakdownGroupBy}
    >
      <Routes>
        <Route path="/" element={<WeeklySummaryPage canViewUtilization={canViewUtilization}
          utilizationSearch={navSearchByPath[UTILIZATION_PATH]} />} />
        <Route path={CI_STATUS_PATH} element={<BuildTrendPage filters={filters} />} />
        <Route path="/flaky" element={<FlakyPage filters={filters} />} />
        <Route path={MIGRATE_STATUS_PATH} element={<MigrateStatusPage filters={filters} />} />
        <Route
          path={RUNTIME_INSIGHTS_PATH}
          element={<RuntimeInsightsPage filters={filters} />}
        />
        <Route
          path={COST_PATH}
          element={(
            <CostPage
              filters={filters}
              costBreakdownGroupBy={costBreakdownGroupBy}
              onCostBreakdownGroupByChange={setCostBreakdownGroupBy}
            />
          )}
        />
        <Route path={WEEKLY_COST_PATH} element={<WeeklyCostPage />} />
        <Route path={CI_WEEKLY_COST_PATH} element={<CICostWeeklyPage />} />
        <Route path={DATA_SYNC_PATH} element={canViewUtilization
          ? <DataSyncPage onAccessDenied={revokeUtilizationAccess} />
          : <EmptyState message={utilizationAccess.loading ? "Checking access…" : "This page requires Resource Utilization access."} />
        } />
        <Route path={UTILIZATION_PATH} element={canViewUtilization
          ? <UtilizationPage key={accountId} account={utilizationAccount} status={utilizationStatus} filters={filters} />
          : <EmptyState message={utilizationAccess.loading ? "Checking access…" : "This page is restricted."} />
        } />
      </Routes>
    </DashboardLayout>
  );
}
