import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";

import CostFilterControls from "./CostFilterControls";
import { CI_WEEKLY_COST_PATH, COST_PATH, DATA_SYNC_PATH, UTILIZATION_PATH, WEEKLY_COST_PATH } from "../lib/filterUrl";

export function DashboardLayout({
  filters,
  onFilterChange,
  filterOptions,
  navSearchByPath = {},
  canViewUtilization,
  showFilters = true,
  filterDetails,
  costBreakdownGroupBy = "owner",
  onCostBreakdownGroupByChange,
  children,
}) {
  const currentVersion = getDashboardVersion();

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand-mark">
          <h1>CI Dashboard</h1>
        </div>

        <nav className="sidebar-nav" aria-label="Primary">
          <NavItem
            to="/"
            search={navSearchByPath["/"]}
            label="Weekly Summary"
            caption="Last complete Monday-Sunday week"
          />
          <NavItem
            to="/ci-status"
            search={navSearchByPath["/ci-status"]}
            label="CI Status"
            caption="Volume and duration"
          />
          <NavItem
            to="/flaky"
            search={navSearchByPath["/flaky"]}
            label="Flaky"
            caption="Noisy failures and blind-retry-loop patterns"
          />
          <NavItem
            to="/migrate-status"
            search={navSearchByPath["/migrate-status"]}
            label="Tencent Migration"
            caption="Tencent rollout and runtime drift"
          />
          <NavItem
            to={WEEKLY_COST_PATH}
            search={navSearchByPath[WEEKLY_COST_PATH]}
            label="QA Cost Weekly"
            caption="QA accounts, complete calendar periods"
          />
          <NavItem
            to={CI_WEEKLY_COST_PATH}
            search={navSearchByPath[CI_WEEKLY_COST_PATH]}
            label="CI Cost Weekly"
            caption="GCP and Tencent CI budget pace"
          />
          {canViewUtilization && (
            <NavItem
              to={UTILIZATION_PATH}
              search={navSearchByPath[UTILIZATION_PATH]}
              label="Resource Utilization"
              caption="Tencent machine and workload history · AWS EC2 CPU"
            />
          )}
          <NavItem
            to="/cost"
            search={navSearchByPath["/cost"]}
            label="Cost"
            caption="Spend by repo and engineering ownership"
          />
          <NavItem
            to="/runtime-insights"
            search={navSearchByPath["/runtime-insights"]}
            label="CI details insight"
            caption="Pod and Jenkins diagnosis"
          />
          {canViewUtilization && (
            <NavItem to={DATA_SYNC_PATH} label="Data Sync" caption="Read-only execution status and data progress" />
          )}
        </nav>

        <div className="sidebar-note">
          <p className="sidebar-note__version">Version {currentVersion}</p>
        </div>
      </aside>

      <div className="main-column">
        {showFilters ? (
          <FilterBar
            filters={filters}
            onFilterChange={onFilterChange}
            filterOptions={filterOptions}
            costBreakdownGroupBy={costBreakdownGroupBy}
            onCostBreakdownGroupByChange={onCostBreakdownGroupByChange}
          >{filterDetails}</FilterBar>
        ) : null}
        <main className="page-content">{children}</main>
      </div>
    </div>
  );
}

export function getDashboardVersion() {
  const value = globalThis.document
    ?.querySelector('meta[name="ci-dashboard-version"]')
    ?.getAttribute("content")
    ?.trim();
  return value && value !== "__CI_DASHBOARD_VERSION__" ? value : "local";
}

function NavItem({ to, search = "", label, caption }) {
  return (
    <NavLink
      to={`${to}${search || ""}`}
      title={caption}
      end={to === "/"}
      className={({ isActive }) =>
        isActive ? "sidebar-link sidebar-link--active" : "sidebar-link"
      }
    >
      <span className="sidebar-link__label">{label}</span>
    </NavLink>
  );
}

function FilterBar({
  filters,
  onFilterChange,
  filterOptions,
  costBreakdownGroupBy,
  onCostBreakdownGroupByChange,
  children,
}) {
  const [isCompact, setIsCompact] = useState(false);
  const { isCostPage, utilizationAccounts, dateBounds, dateNote } = filterOptions;
  const isUtilization = Boolean(utilizationAccounts);
  const selectedAccount = utilizationAccounts?.find((item) => item.account_id === filters.account_id);
  const selectedCostSource = filterOptions.costSources?.find(
    (item) => item.value === filters.cost_source,
  ) || filterOptions.costSources?.[0];
  const scopePills = isUtilization
    ? [
        { label: "Account", value: selectedAccount?.label || filters.account_id },
        ...(filters.start_date && filters.end_date
          ? [{ label: "Beijing dates", value: `${filters.start_date} – ${filters.end_date}` }] : []),
      ]
    : isCostPage ? [
        { label: "Source", value: selectedCostSource?.label || "All sources" },
        { label: "Bucket", value: filters.granularity },
      ]
    : [
        { label: "Repo", value: filters.repo || "All repos" },
        { label: "Branch", value: filters.branch || "All branches" },
        { label: "Job", value: filters.job_name || "All jobs" },
        { label: "Cloud", value: filters.cloud_phase || "All clouds" },
        { label: "Issues", value: filters.issue_status || "All issues" },
        { label: "Bucket", value: filters.granularity },
      ];

  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    let frameId = 0;

    function syncCompactState() {
      frameId = 0;
      setIsCompact(window.scrollY > 8);
    }

    function handleScroll() {
      if (frameId !== 0) {
        return;
      }
      frameId = window.requestAnimationFrame(syncCompactState);
    }

    syncCompactState();
    window.addEventListener("scroll", handleScroll, { passive: true });
    return () => {
      if (frameId !== 0) {
        window.cancelAnimationFrame(frameId);
      }
      window.removeEventListener("scroll", handleScroll);
    };
  }, []);

  if (isCostPage) {
    return (
      <CostFilterControls
        filters={filters}
        onFilterChange={onFilterChange}
        costSources={filterOptions.costSources}
        filterValues={filterOptions.costFilterValues}
        costBreakdownGroupBy={costBreakdownGroupBy}
        onCostBreakdownGroupByChange={onCostBreakdownGroupByChange}
      />
    );
  }

  return (
    <section className={isCompact ? "filter-bar filter-bar--compact" : "filter-bar"}>
      <div className="filter-bar__header">
        <div className="filter-bar__header-copy">
          <span className="filter-bar__eyebrow">Page filters</span>
          <h2>{filterOptions.scopeLabel}</h2>
        </div>
      </div>

      <div className="filter-bar__scope">
        {scopePills.map((item) => (
          <span key={item.label} className="scope-pill">
            <strong>{item.label}</strong>
            <span>{item.value}</span>
          </span>
        ))}
      </div>

      <p className="filter-bar__note">
        {isUtilization ? dateNote : isCostPage
          ? "Each tab keeps its own filter state. Source only changes cost panels."
          : "Each tab keeps its own filter state. Ingestion stays all-repo and all-branch. CI queries require both dates and at most 12 calendar months."}
      </p>

      <div className="filter-grid">
        {isUtilization && <FilterField label="Account" control={
          <select value={filters.account_id} onChange={(event) => onFilterChange("account_id", event.target.value)}>
            {!selectedAccount && <option value={filters.account_id}>{filters.account_id}</option>}
            {utilizationAccounts.map((account) => (
              <option value={account.account_id} key={account.account_id}>{account.label} · {account.account_id}</option>
            ))}
          </select>
        } />}
        <FilterField
          label="Start"
          control={
            <input
              type="date"
              min={dateBounds?.start_date}
              max={dateBounds?.end_date}
              value={filters.start_date}
              onChange={(event) => onFilterChange("start_date", event.target.value)}
            />
          }
        />
        <FilterField
          label="End"
          control={
            <input
              type="date"
              min={dateBounds?.start_date}
              max={dateBounds?.end_date}
              value={filters.end_date}
              onChange={(event) => onFilterChange("end_date", event.target.value)}
            />
          }
        />
        {isUtilization ? null : isCostPage ? (
          <>
            <FilterField
              label="Source"
              control={
                <select
                  value={filters.cost_source}
                  onChange={(event) => onFilterChange("cost_source", event.target.value)}
                >
                  {filterOptions.costSources.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              }
            />
            <FilterField
              label="Bucket"
              control={
                <select
                  value={filters.granularity}
                  onChange={(event) => onFilterChange("granularity", event.target.value)}
                >
                  <option value="week">Week</option>
                  <option value="month">Month</option>
                </select>
              }
            />
          </>
        ) : (
          <>
            <FilterField
              label="Repo"
              control={
                <select
                  value={filters.repo}
                  onChange={(event) => onFilterChange("repo", event.target.value)}
                >
                  <option value="">All repos</option>
                  {filterOptions.repos.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              }
            />
            <FilterField
              label="Branch"
              control={
                <select
                  value={filters.branch}
                  onChange={(event) => onFilterChange("branch", event.target.value)}
                >
                  <option value="">All branches</option>
                  {filterOptions.branches.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              }
            />
          </>
        )}
      </div>

      {!isUtilization && !isCostPage && (
        <div className="filter-grid filter-grid--advanced">
          <FilterField
            label="Job"
            control={
              <select
                value={filters.job_name}
                onChange={(event) => onFilterChange("job_name", event.target.value)}
              >
                <option value="">All jobs</option>
                {filterOptions.jobs.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
            }
          />
          <FilterField
            label="Cloud"
            control={
              <select
                value={filters.cloud_phase}
                onChange={(event) => onFilterChange("cloud_phase", event.target.value)}
              >
                <option value="">All clouds</option>
                {filterOptions.cloudPhases.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
            }
          />
          <FilterField
            label="Issue status"
            control={
              <select
                value={filters.issue_status}
                onChange={(event) => onFilterChange("issue_status", event.target.value)}
              >
                <option value="">All issues</option>
                <option value="open">Open</option>
                <option value="closed">Closed</option>
              </select>
            }
          />
          <FilterField
            label="Bucket"
            control={
              <select
                value={filters.granularity}
                onChange={(event) => onFilterChange("granularity", event.target.value)}
              >
                <option value="day">Day</option>
                <option value="week">Week</option>
                <option value="month">Month</option>
              </select>
            }
          />
        </div>
      )}
      {children}
    </section>
  );
}

function FilterField({ label, control, className = "" }) {
  return (
    <label className={className ? `filter-field ${className}` : "filter-field"}>
      <span>{label}</span>
      {control}
    </label>
  );
}
