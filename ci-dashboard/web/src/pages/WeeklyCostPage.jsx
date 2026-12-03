import { useState } from "react";

import {
  formatCompactCurrency,
  formatCurrency,
  formatDateRangeLabel,
  formatPercent,
  useApiData,
} from "../lib/api";
import {
  DonutShareChart,
  donutColor,
  LabeledDonutShareChart,
  PageIntro,
  Panel,
  StatCard,
  TrendChart,
} from "../components/charts";
import { buildDimensionChipClassName, SegmentedControl } from "../components/controls";
import {
  BudgetUtilizationGauge,
  budgetUtilizationTone,
  CumulativeWeeklyCostChart,
  formatIsoDateRange,
  formatMonthlyCostDay,
  formatNullablePercent,
  formatWeeklyTooltipLabel,
} from "../components/WeeklyCostBudget";

const WEEKLY_COST_VENDOR_ORDER = ["aws", "gcp", "azure"];

const WEEKLY_COST_SERIES_COLORS = [
  "#0072b2",
  "#d55e00",
  "#009e73",
  "#cc79a7",
  "#6a3d9a",
  "#a65628",
  "#1b9e77",
  "#e7298a",
  "#7570b3",
  "#66a61e",
  "#b2182b",
  "#2166ac",
];

export default function WeeklyCostPage() {
  const report = useApiData("/api/v1/pages/weekly-cost", { include_trend: false });
  const trendReport = useApiData(
    "/api/v1/pages/weekly-cost/trend",
    {},
    report.data?.meta?.purpose_schema_available === true,
  );
  const summary = report.data?.summary || {};
  const lastWeek = report.data?.last_week || {};
  const previousWeek = report.data?.previous_week || {};
  const previousMonth = report.data?.previous_month || {};
  const currentMonth = report.data?.current_month || {};
  const historySeries = trendReport.data?.list_cost_history?.series || [];
  const budgetPeriodCost = trendReport.data?.budget_period_cost;
  const [selectedCostSource, setSelectedCostSource] = useState("");
  const [accountSort, setAccountSort] = useState({ field: null, direction: "desc" });
  const [allocationPeriod, setAllocationPeriod] = useState("week");
  const [selectedBudgetScenarioKey, setSelectedBudgetScenarioKey] = useState("");
  const monthlyAllocation = useApiData(
    "/api/v1/pages/weekly-cost/allocation",
    { period: "month" },
    allocationPeriod === "month",
  );
  const currentMonthAllocation = useApiData(
    "/api/v1/pages/weekly-cost/allocation",
    { period: "current_month" },
    allocationPeriod === "week" && report.data?.meta?.purpose_schema_available === true,
  );
  const allocation = allocationPeriod === "month" ? monthlyAllocation.data : report.data;
  const budgetPace = allocation?.budget_pace || report.data?.budget_pace;
  const budgetScenarios = configuredBudgetScenarios(budgetPace?.projects || []);
  const selectedBudgetScenario =
    budgetScenarios.find((item) => item.key === selectedBudgetScenarioKey) || budgetScenarios[0];
  const currentMonthBudget =
    allocationPeriod === "week" ? currentMonthAllocation.data?.budget_pace?.overall : null;
  const teamShare = allocation?.team_share || report.data?.team_share;
  const allocationPeriodRange =
    allocation?.period ||
    (allocationPeriod === "month" ? previousMonth : budgetPace?.period) ||
    budgetPace?.period ||
    lastWeek;
  const allocationLoading = report.loading || (allocationPeriod === "month" && monthlyAllocation.loading);
  const allocationError = allocationPeriod === "month" ? monthlyAllocation.error : report.error;
  const hasSelectedCostSource = historySeries.some(
    (series) => series.cost_source === selectedCostSource,
  );
  const chartSeries = historySeries
    .map((series, index) => ({
      key: series.cost_source,
      label: formatAccountLabel(series),
      color: weeklyCostSeriesColor(index),
      type: "bar",
      points: (series.points || []).map((point) => [point.week_start, point.list_cost]),
    }))
    .filter((series) => !hasSelectedCostSource || series.key === selectedCostSource);
  const accountItems = sortWeeklyCostItems(report.data?.items || [], accountSort);
  const vendorTotals = weeklyCostVendorTotals(report.data?.items || []);
  const handleAccountSort = (field) => {
    setAccountSort((current) => ({
      field,
      direction: current.field === field && current.direction === "desc" ? "asc" : "desc",
    }));
  };

  return (
    <div className="page-stack weekly-cost">
      <PageIntro
        eyebrow="QA Cost Weekly"
        title="QA cloud spend, ready for the weekly review"
        description="Summary and account breakdown cover the last complete Sunday–Saturday UTC week (inclusive dates), the previous calendar month, and Month to date (UTC month first through today, inclusive). Budget utilization and team share can also show the previous calendar month. QA accounts have a configured purpose. Billing typically arrives T+3 or later, so completed weeks and Month to date may still be incomplete."
        kicker={formatDateRangeLabel(lastWeek.start_date, lastWeek.end_date)}
      />

      <section className="stats-grid weekly-cost__summary">
        <StatCard
          label={<PeriodLabel title="Previous reporting week" period={lastWeek} />}
          value={formatCurrency(summary.last_week_cost)}
          delta={formatWeekOverWeek(summary.week_wow_pct)}
          deltaTone={costDeltaTone(summary.week_wow_pct)}
        />
        <StatCard
          label="Week before last"
          value={formatCurrency(summary.previous_week_cost)}
          detail={formatDateRangeLabel(previousWeek.start_date, previousWeek.end_date)}
          tone="teal"
        />
        <StatCard
          label={<PeriodLabel title="Previous calendar month" period={previousMonth} />}
          value={formatCurrency(summary.previous_month_cost)}
          tone="amber"
        />
        <StatCard
          label={<PeriodLabel title="Month to date" period={currentMonth} />}
          value={formatCurrency(summary.current_month_cost)}
          detail="May be incomplete due to billing delay (T+3 or later)."
        />
      </section>

      {budgetPace ? (
        <Panel
          title="Budget utilization"
          subtitle={`${allocationPeriod === "week" ? "Previous reporting week" : "Previous calendar month"}: ${formatDateRangeLabel(
            allocationPeriodRange.start_date,
            allocationPeriodRange.end_date,
          )}. Cross-account cost allocation.`}
          loading={allocationLoading}
          error={allocationError}
          actions={<AllocationPeriodToggle value={allocationPeriod} onChange={setAllocationPeriod} />}
        >
          <div className="weekly-cost__budget-grid">
            <div className="weekly-cost__budget-overview">
              <div className="weekly-cost__budget-lane weekly-cost__budget-lane--summary">
                <BudgetUtilizationGauge
                  title={allocationPeriod === "week"
                    ? "Last week's budget utilization"
                    : "Previous month's budget utilization"}
                  item={budgetPace.overall}
                  showMonthlyCumulativeCost={allocationPeriod === "month"}
                />
                {currentMonthBudget ? (
                  <BudgetUtilizationGauge
                    title="Current month's budget utilization"
                    item={currentMonthBudget}
                  />
                ) : null}
              </div>
              <div className="weekly-cost__budget-lane">
                <BudgetPaceList
                  className="weekly-cost__budget-projects"
                  title="Budget utilization by scenario"
                  items={budgetScenarios}
                  selectedKey={selectedBudgetScenario?.key}
                  onSelect={setSelectedBudgetScenarioKey}
                  emptyMessage="No budget scenarios have a positive budget for this period."
                />
              </div>
              <CumulativeWeeklyCostChart item={budgetPeriodCost} />
            </div>
            <BudgetScenarioUsageChart item={selectedBudgetScenario} period={allocationPeriod} />
          </div>
        </Panel>
      ) : null}

      {teamShare ? (
        <Panel
          title="Team share"
          subtitle={
            teamShare.root_group_available
              ? `QA list-cost allocation for ${formatDateRangeLabel(allocationPeriodRange.start_date, allocationPeriodRange.end_date)}.`
              : `QA list-cost allocation for ${formatDateRangeLabel(allocationPeriodRange.start_date, allocationPeriodRange.end_date)}. Engineering Group roster metadata is not available yet.`
          }
          loading={allocationLoading}
          error={allocationError}
        >
          <div className="weekly-cost__share-grid">
            <DonutShareChart
              title="Level 1 groups"
              subtitle="Direct subgroups of Engineering Group"
              items={teamShare.level1?.items || []}
              totalValue={teamShare.total_list_cost}
              totalLabel="list cost"
              emptyMessage="No Level 1 group cost allocation for the selected period."
              className="weekly-cost__share-card"
            />
            <DonutShareChart
              title="Level 2 teams"
              subtitle="Teams below each Level 1 group"
              items={teamShare.level2?.items || []}
              totalValue={teamShare.total_list_cost}
              totalLabel="list cost"
              emptyMessage="No Level 2 team cost allocation for the selected period."
              className="weekly-cost__share-card"
            />
            <DonutShareChart
              title="Owner share"
              subtitle="Cross-account QA owner allocation"
              items={teamShare.owners?.items || []}
              totalValue={teamShare.total_list_cost}
              totalLabel="list cost"
              emptyMessage="No owner cost allocation for the selected period."
              className="weekly-cost__share-card"
            />
          </div>
        </Panel>
      ) : null}

      <Panel
        title="QA account breakdown"
        subtitle="Costs use the billing report's list-cost basis. QA share is each account's share of total QA list cost for the previous reporting week."
        loading={report.loading}
        error={report.error}
      >
        {report.data?.items?.length ? (
          <div className="table-scroll">
            <table className="data-table weekly-cost__table">
              <thead>
                <tr>
                  <th scope="col">Account</th>
                  <th scope="col">Purpose</th>
                  <SortableCostHeader
                    field="last_week_cost"
                    label={<PeriodLabel title="Previous reporting week" period={lastWeek} />}
                    sortLabel="Previous reporting week"
                    sort={accountSort}
                    onSort={handleAccountSort}
                  />
                  <SortableCostHeader
                    field="week_wow_pct"
                    label="WoW"
                    sortLabel="Week-over-week change"
                    sort={accountSort}
                    onSort={handleAccountSort}
                  />
                  <SortableCostHeader
                    field="last_week_share_pct"
                    label="QA share"
                    sortLabel="QA share of list cost"
                    sort={accountSort}
                    onSort={handleAccountSort}
                  />
                  <SortableCostHeader
                    field="previous_month_cost"
                    label={<PeriodLabel title="Previous calendar month" period={previousMonth} />}
                    sortLabel="Previous calendar month"
                    sort={accountSort}
                    onSort={handleAccountSort}
                  />
                  <SortableCostHeader
                    field="current_month_cost"
                    label={<PeriodLabel title="Month to date" period={currentMonth} />}
                    sortLabel="Month to date"
                    sort={accountSort}
                    onSort={handleAccountSort}
                  />
                </tr>
              </thead>
              <tbody>
                {vendorTotals.map((item) => (
                  <tr className="weekly-cost__vendor-total" key={`vendor-total:${item.vendor}`}>
                    <th scope="row">
                      <span className="weekly-cost__account">
                        <strong>{item.vendor.toUpperCase()} total</strong>
                      </span>
                    </th>
                    <td className="weekly-cost__purpose">Vendor total</td>
                    <td className="weekly-cost__number">{formatCurrency(item.last_week_cost)}</td>
                    <td className={weekWowClassName(item.week_wow_pct)}>
                      {formatNullablePercent(item.week_wow_pct)}
                    </td>
                    <td className="weekly-cost__number">{formatNullablePercent(item.last_week_share_pct)}</td>
                    <td className="weekly-cost__number">{formatCurrency(item.previous_month_cost)}</td>
                    <td className="weekly-cost__number">{formatCurrency(item.current_month_cost)}</td>
                  </tr>
                ))}
                {accountItems.map((item) => (
                  <tr className="weekly-cost__account-row" key={item.cost_source}>
                    <th scope="row">
                      <span className="weekly-cost__account">
                        <strong>{formatAccountLabel(item)}</strong>
                        <small>{item.account_id}</small>
                      </span>
                    </th>
                    <td className="weekly-cost__purpose">{item.purpose}</td>
                    <td className="weekly-cost__number">{formatCurrency(item.last_week_cost)}</td>
                    <td className={weekWowClassName(item.week_wow_pct)}>
                      {formatNullablePercent(item.week_wow_pct)}
                    </td>
                    <td className="weekly-cost__number">{formatNullablePercent(item.last_week_share_pct)}</td>
                    <td className="weekly-cost__number">{formatCurrency(item.previous_month_cost)}</td>
                    <td className="weekly-cost__number">{formatCurrency(item.current_month_cost)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : !report.loading && !report.error ? (
          <div className="empty-state">
            {report.data?.meta?.purpose_schema_available === false
              ? "QA source metadata is not deployed yet."
              : "No QA cost sources with a configured purpose."}
          </div>
        ) : null}
      </Panel>

      <Panel
        title="Cost trend"
        subtitle="List cost by account for the last eight complete Sunday–Saturday UTC weeks. GCP Compute Flexible Committed Use Discounts are excluded."
        loading={report.loading || trendReport.loading}
        error={report.error || trendReport.error}
      >
        <div className="weekly-cost__trend-layout">
          <TrendChart
            series={chartSeries}
            yFormatter={formatCompactCurrency}
            stackBars
            preserveLabelOrder
            xLabelFormatter={(value) => value}
            tooltipLabelFormatter={formatWeeklyTooltipLabel}
            bottomLabelSize={9}
            rotateBottomLabels
            showAllBottomLabels
            showTooltipSum
            showLegend={false}
          />
          {historySeries.length ? (
            <div
              className="dimension-selector weekly-cost__account-selector"
              aria-label="List cost account selector"
            >
              <button
                type="button"
                className={buildDimensionChipClassName(!hasSelectedCostSource)}
                aria-label="Show all accounts"
                aria-pressed={!hasSelectedCostSource}
                onClick={() => setSelectedCostSource("")}
              >
                <span>All</span>
              </button>
              {historySeries.map((series, index) => (
                <button
                  key={series.cost_source}
                  type="button"
                  className={buildDimensionChipClassName(series.cost_source === selectedCostSource)}
                  aria-label={`Show ${formatAccountLabel(series)}`}
                  aria-pressed={series.cost_source === selectedCostSource}
                  onClick={() => setSelectedCostSource(series.cost_source)}
                >
                  <span
                    className="weekly-cost__account-selector-dot"
                    style={{ backgroundColor: weeklyCostSeriesColor(index) }}
                    aria-hidden="true"
                  />
                  <span>{formatAccountLabel(series)}</span>
                </button>
              ))}
            </div>
          ) : null}
        </div>
      </Panel>
    </div>
  );
}

function AllocationPeriodToggle({ value, onChange }) {
  return (
    <SegmentedControl
      ariaLabel="Budget utilization and team share period"
      value={value}
      onChange={onChange}
      options={[
        { key: "week", label: "Previous reporting week" },
        { key: "month", label: "Previous calendar month" },
      ]}
    />
  );
}

function SortableCostHeader({ field, label, sortLabel, sort, onSort }) {
  const isActive = sort.field === field;
  const direction = isActive ? sort.direction : null;
  const nextDirection = direction === "desc" ? "ascending" : "descending";

  return (
    <th scope="col" className="weekly-cost__number weekly-cost__sortable-header">
      <button
        type="button"
        className="weekly-cost__sort-button"
        aria-label={`Sort ${sortLabel} ${nextDirection}`}
        aria-pressed={isActive}
        onClick={() => onSort(field)}
      >
        <span>{label}</span>
        <span className="weekly-cost__sort-indicator" aria-hidden="true">
          {direction === "desc" ? "↓" : direction === "asc" ? "↑" : "↕"}
        </span>
      </button>
    </th>
  );
}

function BudgetPaceList({ title, items = [], selectedKey, onSelect, emptyMessage, className = "" }) {
  return (
    <article className={["weekly-cost__budget-card", className].filter(Boolean).join(" ")}>
      <h4>{title}</h4>
      {items.length ? (
        <div className="weekly-cost__budget-list">
          {items.map((item) => {
            const utilization = Number(item.utilization_pct || 0);
            const progress = Math.min(Math.max(utilization, 0), 100);
            const tone = budgetUtilizationTone(item.utilization_pct);

            return (
              <div
                className={`weekly-cost__budget-row weekly-cost__budget-row--selectable${
                  item.key === selectedKey ? " weekly-cost__budget-row--selected" : ""
                }`}
                key={item.key || item.name}
                role="button"
                tabIndex={0}
                aria-label={`Select ${item.name} budget scenario: ${formatCurrency(item.actual_list_cost)} of ${formatCurrency(item.period_budget)}, ${formatNullablePercent(item.utilization_pct)} utilization`}
                aria-pressed={item.key === selectedKey}
                onClick={() => onSelect(item.key)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onSelect(item.key);
                  }
                }}
              >
                <div className="weekly-cost__budget-row-head">
                  <strong>{item.name}</strong>
                  <span>
                    {formatCurrency(item.actual_list_cost)} / {formatCurrency(item.period_budget)} ·{" "}
                    {formatNullablePercent(item.utilization_pct)}
                  </span>
                </div>
                <div className="weekly-cost__budget-meter" aria-hidden="true">
                  <span
                    className={`weekly-cost__budget-fill weekly-cost__budget-fill--${tone}`}
                    style={{ width: `${progress}%` }}
                  />
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <p className="weekly-cost__budget-empty">{emptyMessage}</p>
      )}
    </article>
  );
}

function BudgetScenarioUsageChart({ item, period }) {
  const usageItems = budgetUsageShareItems(item?.project_account_usage);
  const usageTotal = usageItems.reduce((total, usageItem) => total + usageItem.value, 0);
  const usageByKey = new Map(
    (item?.project_account_usage || []).map((usage) => [usage.key, usage]),
  );
  const dailySeries = usageItems.flatMap((usageItem, index) => {
    const usage = usageByKey.get(usageItem.key);
    if (!usage?.daily_list_cost?.length) {
      return [];
    }
    return [
      {
        key: usage.key,
        label: usageItem.name,
        color: donutColor(usageItem.name, index),
        type: "bar",
        points: usage.daily_list_cost.map((point) => [point.date, point.cumulative_list_cost]),
      },
    ];
  });

  return (
    <div
      className="weekly-cost__budget-scenario"
      role="group"
      aria-label={`Selected budget scenario: ${item?.name || "none"}`}
    >
      <LabeledDonutShareChart
        title="Spend breakdown"
        subtitle={item ? `Budget scenario: ${item.name}` : null}
        items={usageItems}
        totalValue={usageTotal}
        totalLabel="allocated spend"
        centerValue={item ? formatNullablePercent(item.utilization_pct) : null}
        centerLabel="budget utilization"
        metricValueFormatter={formatCurrency}
        emptyMessage={item
          ? "No allocated list cost for this scenario and period."
          : "No budget scenario is available for this period."}
        className="weekly-cost__share-card weekly-cost__budget-project-share weekly-cost__scenario-pie"
      />
      <article className="weekly-cost__budget-scenario-trend">
        <header>
          <strong>Daily cumulative cost for the previous {period}</strong>
          <span>Stacked by account / project</span>
        </header>
        <TrendChart
          series={dailySeries}
          ariaLabel="Budget scenario daily cumulative cost chart"
          yFormatter={formatCompactCurrency}
          stackBars
          preserveLabelOrder
          xLabelFormatter={formatMonthlyCostDay}
          tooltipLabelFormatter={formatMonthlyCostDay}
          bottomLabelSize={9}
          rotateBottomLabels
          showTooltipSum
          height={Math.max(250, 76 + dailySeries.length * 18)}
          compactY
        />
      </article>
    </div>
  );
}

function configuredBudgetScenarios(items) {
  return items.filter((item) => Number(item.period_budget) > 0);
}

function budgetUsageShareItems(items) {
  const positiveItems = (items || [])
    .map((item) => ({
      key: item.key,
      name: formatBudgetProjectAccountLabel(item),
      value: Number(item.actual_list_cost || 0),
    }))
    .filter((item) => item.value > 0);
  const total = positiveItems.reduce((sum, item) => sum + item.value, 0);

  return positiveItems.map((item) => ({
    ...item,
    share_pct: total ? (item.value / total) * 100 : 0,
  }));
}

function formatBudgetProjectAccountLabel(item) {
  return `${String(item.vendor || "").toUpperCase()} / ${item.account_id} / ${item.project}`;
}

function PeriodLabel({ title, period }) {
  const range = formatIsoDateRange(period);

  return (
    <span className="weekly-cost__period-label">
      <span>{title}</span>
      {range ? <span className="weekly-cost__period-range">{range}</span> : null}
    </span>
  );
}

function weeklyCostVendorTotals(items) {
  const totalLastWeekCost = items.reduce((total, item) => total + Number(item.last_week_cost || 0), 0);

  return WEEKLY_COST_VENDOR_ORDER.map((vendor) => {
    const vendorItems = items.filter((item) => String(item.vendor || "").toLowerCase() === vendor);
    const lastWeekCost = vendorItems.reduce((total, item) => total + Number(item.last_week_cost || 0), 0);
    const previousWeekCost = vendorItems.reduce(
      (total, item) => total + Number(item.previous_week_cost || 0),
      0,
    );
    const previousMonthCost = vendorItems.reduce(
      (total, item) => total + Number(item.previous_month_cost || 0),
      0,
    );
    const currentMonthCost = vendorItems.reduce(
      (total, item) => total + Number(item.current_month_cost || 0),
      0,
    );

    return {
      vendor,
      last_week_cost: lastWeekCost,
      previous_week_cost: previousWeekCost,
      previous_month_cost: previousMonthCost,
      current_month_cost: currentMonthCost,
      week_wow_pct: previousWeekCost ? ((lastWeekCost - previousWeekCost) / previousWeekCost) * 100 : null,
      last_week_share_pct: totalLastWeekCost ? (lastWeekCost / totalLastWeekCost) * 100 : null,
    };
  });
}

function sortWeeklyCostItems(items, sort) {
  if (!sort.field) {
    return items;
  }
  const direction = sort.direction === "asc" ? 1 : -1;

  return [...items].sort((left, right) => {
    const leftValue = left[sort.field];
    const rightValue = right[sort.field];
    const leftMissing = leftValue === null || leftValue === undefined;
    const rightMissing = rightValue === null || rightValue === undefined;
    if (leftMissing || rightMissing) {
      if (leftMissing && rightMissing) {
        return formatAccountLabel(left).localeCompare(formatAccountLabel(right));
      }
      return leftMissing ? 1 : -1;
    }
    const difference = Number(leftValue) - Number(rightValue);
    return difference === 0
      ? formatAccountLabel(left).localeCompare(formatAccountLabel(right))
      : difference * direction;
  });
}

function formatAccountLabel(item) {
  return `${String(item.vendor || "").toUpperCase()} · ${item.display_name || item.account_id}`;
}

function weeklyCostSeriesColor(index) {
  if (WEEKLY_COST_SERIES_COLORS[index]) {
    return WEEKLY_COST_SERIES_COLORS[index];
  }
  const hue = (280 + (index - WEEKLY_COST_SERIES_COLORS.length) * 137) % 360;
  return `hsl(${hue} 68% 38%)`;
}

function weekWowClassName(value) {
  return [
    "weekly-cost__number",
    "weekly-cost__wow",
    value !== null && value !== undefined && Number(value) > 30
      ? "weekly-cost__wow--alert"
      : "",
  ]
    .filter(Boolean)
    .join(" ");
}

function formatWeekOverWeek(value) {
  if (value === null || value === undefined) {
    return "WoW —";
  }
  const numeric = Number(value);
  return `WoW ${numeric > 0 ? "+" : ""}${formatPercent(numeric)}`;
}

function costDeltaTone(value) {
  if (value === null || value === undefined) {
    return "neutral";
  }
  const numeric = Number(value);
  if (numeric < 0) {
    return "improved";
  }
  if (numeric > 0) {
    return "regressed";
  }
  return "neutral";
}
