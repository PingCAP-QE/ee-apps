# QA Cost Weekly Design

## Scope and page contract

Add a `QA Cost Weekly` tab at `/qa-cost-weekly`, backed by `GET /api/v1/pages/weekly-cost`.
It is a fixed weekly-review report for QA cloud accounts:

- summary cards show the previous complete Sunday-through-Saturday UTC week's total,
  its week-over-week change against the preceding report week, and the previous complete
  natural month's total, plus the current month-to-date total;
- an account table shows cloud/account identity, configured purpose, last-week
  list cost, week-over-week change, QA share, last-natural-month list cost, and
  current month-to-date list cost;
- a fixed eight-week historical **list-cost** stacked chart appears below that
  table; and
- account identity is `(vendor, account_id)`; `display_name` is presentation only.

Summary cards are labeled **Previous reporting week**, **Week before last** (the
WoW comparison baseline), **Previous calendar month**, and **Month to date**, each
with its date range. The summary and account table remain fixed when allocation
periods switch. Month to date covers the first day of the current UTC month through
today, inclusive, using imported billing facts only; billing delays mean it is
incomplete, not a forecast or a T+3-shifted reporting window.

The tab has no date, granularity, vendor, account, repository, branch, or other
filter that can change these report windows. It does not pass global dashboard
filters to the endpoint. The endpoint has no supported filter parameters and
always calculates the periods below.

Out of scope: cost anomaly detection, idle-resource governance, cleanup
recommendations, source CRUD, **current-period forecasting**, and arbitrary
historical period selection.

## Calendar and data contract

All calendar calculations use **UTC** on the server, matching the dashboard's
UTC date convention and the `DATE`-typed `cost_attribution_daily.usage_date`.
Dates are inclusive; no timestamp conversion is applied to `usage_date`.

For `D = datetime.now(UTC).date()` and Monday numbered `0`:

- current report-week start: `S = D - ((D.weekday() + 1) % 7) days` (Sunday);
- last complete week: `start = S - 7 days`, `end = start + 6 days` (Saturday);
- preceding complete week: the seven days ending the day before last-week start;
- last complete natural month: the first through last day of the calendar month
  immediately before `D`'s month;
- current month to date: the first day of `D`'s month through `D`, inclusive.

For example, when `D` is Monday `2026-07-20`, the periods are `2026-07-12` through
`2026-07-18`, `2026-07-05` through `2026-07-11`, and `2026-06-01` through
`2026-06-30`, and month to date is `2026-07-01` through `2026-07-20`.
On Sunday the report advances to the week ending the day before;
on Saturday the current week is still in progress and is excluded.

The one-day shift leaves an extra billing-arrival buffer for Tuesday Beijing-time
reviews. T+3 is an availability estimate, not a finality guarantee: before 08:00
Beijing time on Tuesday it is still Monday UTC, and imports can arrive later.
Keep the UTC date range and delayed-billing notice visible; retain CI's existing
missing-billing-date warnings. Do not dynamically shorten or move weeks based on
source availability, or interpret absent billing dates as verified zero spend.
Late upstream corrections can change a completed period; the page shows the
shared table's values at request time.

The history window starts `49` days before `last_week.start_date` and ends on
`last_week.end_date`. It is exactly eight adjacent Sunday-through-Saturday UTC
weeks, in ascending order: the seven complete weeks preceding `last_week`, then
`last_week` itself. Each history x-axis bucket is its Sunday `start_date`.

The same week boundaries apply to summaries, WoW baselines, account tables,
weekly budget proration/utilization, allocation/team shares, and both full and
progressively loaded responses. Budget-period cumulative charts also use Sunday
weekly buckets, retaining their existing plan-start-through-today scope and
partial edge buckets. Natural-month and daily scopes, accounting expressions,
source selection, API field names, and other dashboards' weekly buckets do not
change. This is a read-time calendar change: no schema migration, stored-data
rewrite, backfill, or snapshot is needed. Historical weeks are regrouped from
existing daily facts; do not compare a new week with an old Monday-based bucket.

`cost-insight/` owns the shared schema, migrations, and writes. `ci-dashboard/`
only has read access to `cost_sources` and `cost_attribution_daily`; it must not
create, migrate, or update either table. Every cost value on this report uses the
dashboard billing-report list-cost accounting expression; it never queries or
displays net cost.

## QA source metadata and rollout

`cost-insight` adds this nullable source-owned field:

```sql
cost_sources.purpose VARCHAR(255) NULL
```

A QA source is exactly an active source whose `purpose` is non-null after
trimming whitespace. This is intentionally metadata-driven, not a hard-coded
account allowlist. `purpose` is both the user-visible description and the
inclusion signal; clearing it removes a source from this report. At initial
rollout the rows are:

| vendor | account_id | display_name | purpose |
| --- | --- | --- | --- |
| `gcp` | `qa-infra-dev` | `qa-infra-dev` | `机器统一资源池` |
| `aws` | `946646677266` | `qa-infra-dev` | `机器统一资源池及重点项目测试` |

Any later QA account is included by setting its non-blank purpose in
`cost_sources`; no dashboard deployment is required. An inactive source, or one
with NULL, empty, or whitespace-only purpose, is excluded even if its account
name contains `qa`.

Deployment sequence:

1. Apply the nullable `purpose` migration in `cost-insight` before a seed/upsert
   references the column.
2. Populate the two initial purposes and validate the source rows.
3. Deploy the dashboard tab and read endpoint after the shared schema is ready.

During a rolling deployment against the old schema (the column is absent), the
endpoint must not reference `purpose`. It returns the normal period metadata,
zero summary values, no items, and a present `list_cost_history` with its normal
metric, eight date buckets, and `series: []`, with
`meta.purpose_schema_available: false`; the UI says that QA source metadata is
not deployed, rather than claiming there are no QA accounts. Once the column
exists, `purpose_schema_available` is true; a valid schema with no qualifying
sources returns the same zero/empty report (including empty history series) but
with the normal "no QA sources configured" empty state. Rollback leaves the
additive nullable column in place and rolls back only the dashboard binary.

## Metrics and API

Every qualifying QA source and every report period, including all summary,
account-table, and history values, uses the dashboard's established billing-report
list-cost accounting expression: a fact contributes `list_cost`, except a GCP
fact whose `sku_name LIKE 'Compute Flexible Committed Use Discounts%'` contributes
`0`. Null list cost contributes zero to an aggregate; negative adjustments remain
negative. Round only after aggregation for JSON/display values. This report never
uses `net_cost`, `effective_cost`, or an allocation adjustment.

- **WoW %** = `(last_week_cost - previous_week_cost) / previous_week_cost * 100`.
  It is `null` when the preceding-week total is zero.
- **QA share %** = `source.last_week_cost / SUM(last_week_cost for all qualifying
  QA sources) * 100`. The denominator includes every qualifying QA source, not
  all cloud accounts, and is not changed by chart selection. It is `null` when
  that QA total is zero.

`list_cost_history.metric` is `list_cost`. Each point and `total_list_cost` is
rounded only after its respective aggregate; `total_list_cost` is the source's
aggregate across all eight weeks.

For `D = 2026-07-20`, the response shape (shown with one source) is:

```json
{
  "meta": {
    "calendar_timezone": "UTC",
    "cost_metric": "list_cost",
    "purpose_schema_available": true
  },
  "last_week": {"start_date": "2026-07-12", "end_date": "2026-07-18"},
  "previous_week": {"start_date": "2026-07-05", "end_date": "2026-07-11"},
  "previous_month": {"start_date": "2026-06-01", "end_date": "2026-06-30"},
  "current_month": {"start_date": "2026-07-01", "end_date": "2026-07-20"},
  "summary": {
    "last_week_cost": 1200.0,
    "previous_week_cost": 0.0,
    "week_wow_pct": null,
    "previous_month_cost": 1400.0,
    "current_month_cost": 1200.0
  },
  "items": [
    {
      "cost_source": "aws:946646677266",
      "vendor": "aws",
      "account_id": "946646677266",
      "display_name": "qa-infra-dev",
      "purpose": "机器统一资源池及重点项目测试",
      "last_week_cost": 1200.0,
      "previous_week_cost": 0.0,
      "week_wow_pct": null,
      "last_week_share_pct": 100.0,
      "previous_month_cost": 1400.0,
      "current_month_cost": 1200.0
    }
  ],
  "list_cost_history": {
    "metric": "list_cost",
    "start_date": "2026-05-24",
    "end_date": "2026-07-18",
    "weeks": [
      {"start_date": "2026-05-24", "end_date": "2026-05-30"},
      {"start_date": "2026-05-31", "end_date": "2026-06-06"},
      {"start_date": "2026-06-07", "end_date": "2026-06-13"},
      {"start_date": "2026-06-14", "end_date": "2026-06-20"},
      {"start_date": "2026-06-21", "end_date": "2026-06-27"},
      {"start_date": "2026-06-28", "end_date": "2026-07-04"},
      {"start_date": "2026-07-05", "end_date": "2026-07-11"},
      {"start_date": "2026-07-12", "end_date": "2026-07-18"}
    ],
    "series": [
      {
        "cost_source": "aws:946646677266",
        "vendor": "aws",
        "account_id": "946646677266",
        "display_name": "qa-infra-dev",
        "purpose": "机器统一资源池及重点项目测试",
        "total_list_cost": 2600.0,
        "points": [
          {"week_start": "2026-05-24", "list_cost": 0.0},
          {"week_start": "2026-05-31", "list_cost": 0.0},
          {"week_start": "2026-06-07", "list_cost": 0.0},
          {"week_start": "2026-06-14", "list_cost": 1400.0},
          {"week_start": "2026-06-21", "list_cost": 0.0},
          {"week_start": "2026-06-28", "list_cost": 0.0},
          {"week_start": "2026-07-05", "list_cost": 0.0},
          {"week_start": "2026-07-12", "list_cost": 1200.0}
        ]
      }
    ]
  }
}
```

The additive `budget_pace` object contains `{metric, period, overall,
projects, team_cost}`. `overall` and every project item provide
`actual_list_cost`, nullable `period_budget`, and nullable `utilization_pct`;
plan-scoped project items additionally use a stable `budget-plan:<id>` key.
When an unnamed source-wide plan has no projects, its name falls back to its
source memberships plus `(plan <id>)` so the scenario remains distinguishable.
Each `project_account_usage` item contains `daily_list_cost`, with one `{date,
list_cost, cumulative_list_cost}` entry for every date in the plan/report
intersection. `team_cost` remains an all-QA team breakdown, independent of
budget scopes, with its own list-cost total and cross-account team items with
`actual_list_cost` and `share_pct`, but no budget fields.
The additive `team_share` object contains the same metric, the positive
`total_list_cost` denominator, and `level1`, `level2`, `projects`, and `owners` item lists.
Each share item has `{key, name, value, share_pct, interactive:false}`. These
objects are absent only when the old `purpose` schema is absent, preserving the
old-schema compatibility response described above. The default report remains
last-complete-report-week (Sunday–Saturday UTC). The additive `/api/v1/pages/weekly-cost/allocation?period=month`
endpoint returns only `{period, meta, budget_pace, team_share}` for the previous
natural month, so changing the allocation views does not refetch the account
table or trend data. The page initially requests
`/api/v1/pages/weekly-cost?include_trend=false`, then starts the independent
`/api/v1/pages/weekly-cost/trend` request only after that response completes.
The default `include_trend=true` API behavior remains available for compatible
callers.

`weeks` and each series' `points` are ascending by Sunday and contain exactly
eight entries. The first history week is `last_week.start_date - 49 days`; the
last is the existing `last_week` exactly, so `list_cost_history.start_date` and
`end_date` are inclusive. Every active, non-blank-purpose source appears in both
`items` and `series`, even with no facts, with eight zero-valued points. Order
`series` by descending unrounded eight-week `total_list_cost`, then ascending
stored `vendor`, then ascending stored `account_id`; the frontend renders that
returned order with the first (largest) series at the bottom of each stack.

A qualifying source with no matching cost rows remains in `items` with `0.0`
amounts, so configuration is visible; its WoW and QA-share percentages are
`null` when their denominators are zero. With no qualifying sources, `items` and
`list_cost_history.series` are `[]`, the four summary amounts are `0.0`, and
`summary.week_wow_pct` is `null`. Zero denominators always use `null`, never a
fabricated `0%`.

## Budget utilization and team share

The report also shows the Demo's report-level budget and allocation views, but
keeps the existing fixed QA scope and last-complete-week calendar. It adds no
page filters and creates no new database table or snapshot. Budget utilization
exposes the browser-state switch between **Previous reporting week** (the default)
and **Previous calendar month**; Team share follows that selected
period without duplicating the control. The month view is loaded from the
allocation-only endpoint.

### Budget utilization

Every budget value and actual uses the same billing-report **list-cost**
expression as the existing report. The budget period is `last_week` in the
week view and the previous calendar month in the month view; an annual or
fiscal-period budget is prorated by inclusive date overlap. This is completed-period utilization, not a forecast. In the month view,
**Previous month's budget utilization** renders the budget-scoped QA list cost
accumulated across each calendar day instead of the weekly gauge, annotating the
peak with its budget utilization percentage. The scenario chart title switches
between **Daily cumulative cost for the previous week** and **Daily cumulative
cost for the previous month**. Team-share empty states refer to the selected
period rather than always claiming a weekly window.

- **Last week's budget utilization** is the deduplicated list cost in the union of
  qualifying QA budget-plan scopes divided by the sum of both source-wide **and
  project-scoped** QA budget-plan targets for that week. In the week view, a
  second gauge shows actual cost as a
  percentage of the current natural month's full budget. A current plan is selected only when `platform = 'QA'` and its
  `vendor` plus JSON `accounts` membership intersects the fixed QA sources; a
  plan amount is counted once, even when it names several accounts or projects.
- **Budget utilization by scenario** lists each configured positive-budget plan by
  `budget_name`. Its actual is scoped to the plan's `vendor`, JSON `accounts`,
  JSON `projects` membership, and date overlap with the report week. A plan
  without `projects` is source-wide and uses all its scoped account costs, so it
  also has a **Spend breakdown**. Selecting a plan refreshes the right-side
  account/project allocation donut; each segment is one account/project pair
  and is labeled directly with a connector, including its dollar cost and
  percentage, with no separate legend. Its center shows the selected plan's
  budget utilization. A stacked daily cumulative-cost chart below it uses the
  same account/project allocations. The segments sum to positive allocated
  spend; credits remain reflected in the plan-utilization value. Attributed
  projects not covered by a plan are omitted from this card.
- **Budget-period cumulative cost** covers only current QA plans with explicit
  project membership (`projects` or legacy `label_filters.project`). It starts
  at the earliest plan start date, has one cumulative-cost bar per Sunday-based UTC
  week through today, and displays cumulative actual, the summed full
  product-plan budget, and its utilization percentage in the chart header.
  Source-wide and other non-project budgets are
  excluded.

An unmatched project target remains `null` in the API response and is omitted
from **Budget utilization by scenario**; it is never converted to a zero budget.
All budget readers require the deployed `accounts`/`projects` JSON membership
schema; the scalar `cost_budgets.account_id` fallback and its legacy aggregation
branches have been removed. Tests use this same schema by default rather than
adding membership columns to legacy fixtures.
Budget rows with unsupported group, manager, repo, or non-project label filters
are excluded because their scoped actual cannot be derived from account/project
allocations. The home weekly summary and single-account budget health/targets
only use unfiltered single-account plans. Shared or project-scoped amounts have
no implied account allocation and are not copied into each member's budget;
missing account budgets remain `null` while account costs still render. API
response aliases such as `annual_budget` are retained for existing clients;
they are not legacy database columns. A
single logical plan still must not be duplicated across
separate budget rows merely to model cross-account reporting. All budget
utilization indicators use the same capped threshold: green below 80%, yellow
from 80% through 95%, and red above 95%. `Last week's budget utilization` uses a
semi-circular gauge and `Budget utilization by scenario` uses linear progress
bars. In the desktop three-lane layout, `Last week's budget utilization` and
`Current month's budget utilization` stack in the first lane, the budget-scenario
list is in the second lane, its selected-scenario breakdown is in the third
lane. The first two lanes share an unchanged panel height: their upper areas
are equal-height, and `Budget-period cumulative cost` spans their lower area.
Its summary reads **Cumulative spend**, with the actual budget period shown
instead of a hard-coded half-year in the title.

### Team share

For the selected previous reporting week or calendar month, the page displays three
list-cost shares:

1. Level 1 groups — the direct children of the active `Engineering Group` roster
   node;
2. Level 2 teams — direct children of those Level-1 groups; and
3. Owner share — normalized billing-report `owner` values aggregated across
   every qualifying QA source, with `(no owner)` for blank values.

Current `roster_groups.path` determines the hierarchy. Cost with a missing
`group_id`, a removed group, or a group outside Engineering is retained in the
explicit `Unattributed` bucket rather than being omitted. Level-2 legend labels
use only that Level-2 group's name; they do not repeat the Level-1 parent.
The charts render at most eight non-zero-share entries: the largest categories
and, when needed, an `Others` segment that combines the tail, matching the
existing Cost Insight share-chart behavior. Values rounded to the UI's displayed
`0.0%` are not shown. Team share's three lanes contain Level 1, Level 2, and
Owner share.

## Table and chart presentation

The account table displays list-cost fields: **Account**, **Purpose**, **Previous
reporting week**, **WoW**, **QA share**, **Previous calendar month**, and
**Month to date**. The compatible `previous_week_cost` and `week_wow_pct`
response fields supply the comparison.

- The **Previous reporting week**, **Previous calendar month**, and **Month to date**
  headers each use two lines: the metric title first, then its inclusive fixed UTC
  range (`YYYY-MM-DD – YYYY-MM-DD`) from `last_week`, `previous_month`, or
  `current_month` directly beneath it.
- Account and Purpose are left-aligned. Every money or percentage header and
  cell is right-aligned, including Previous reporting week, WoW, QA share,
  Previous calendar month, and Month to date.
- Three fixed vendor-summary rows (`AWS total`, `GCP total`, and `AZURE total`)
  appear above the account rows. They sum every qualifying QA account for their vendor
  and are not moved by account-column sorting.
- Each of the five numeric columns (Previous reporting week, WoW, QA share,
  Previous calendar month, and Month to date) is sortable by its header. The first
  selection sorts descending; a second selection of the same column switches to
  ascending. Missing values
  remain last.
- A row's WoW contains only the existing percent formatter's percentage text,
  with no `WoW` prefix. Only a strictly positive value greater than `30%` is
  bold red; zero, null, negative values, and values up to exactly `30%` are
  normal. Summary-card WoW styling is unchanged.
- Treat the Account column width as `A`. Purpose may be at most `1.5A` and uses
  normal wrapping plus `overflow-wrap: anywhere`, so unbroken account notes or
  long words cannot expand the table.

Below the table, render one fixed stacked bar chart titled **Cost trend** from
`list_cost_history`. The x-axis labels are the eight `weeks[].start_date` Sunday
dates, in response order; there is no date picker, filter, or arbitrary time
selection. In the unfocused **All** state, render every returned series in order
with a deterministically assigned, high-contrast, visually distinct palette color.
Beside or below the chart, provide an **All** control followed by one account
control per series. Selecting an account replaces the rendered stack with only
that account while retaining its original palette color; selecting All restores
every series. This is browser presentation state keyed by `cost_source`, not a
URL value or API query parameter, and it does not change the table, cards,
QA-share denominator, or history data fetched.

Hovering any week shows a tooltip with its Sunday-to-Saturday date range, every
visible source's formatted list-cost value, and the formatted total of those
visible sources. Thus the All tooltip totals the full stack and an account-focus
tooltip totals that one source. The chart panel subtitle identifies the metric as
billing-report list cost and discloses the GCP flexible committed-use-discount
exclusion.

## Acceptance and validation

Backend acceptance:

- freeze the UTC clock and verify month-to-date inclusive boundaries (including
  today and excluding tomorrow), month/year rollover, leap day, both full and
  deferred-trend responses, list-cost exclusions/credits/nulls, and empty/old-schema
  behavior; summary month-to-date cost is rounded after aggregating all accounts;
- freeze the UTC clock and verify Sunday-through-Saturday, preceding-week,
  previous-month, and all eight history boundaries, including Saturday/Sunday
  rollover, Monday/Tuesday reviews, and month/year transitions; the eighth history
  bucket is exactly `last_week`, including Sunday/Saturday facts and excluding the
  next Sunday; full/section/trend/allocation responses must agree;
- verify only active, non-blank-purpose sources are selected, including the two
  initial accounts and a newly configured QA source; a configured source without
  facts has a normal zero-cost item and eight zero history points;
- verify facts outside every fixed report period or the eight-week history
  window, and non-QA sources, are excluded;
- verify every summary, item, WoW, QA-share, history point, and source total
  uses billing-report list cost, including exclusion of the exact GCP
  flexible-CUD SKU prefix, null/negative list-cost handling, and series sorting
  by total descending then vendor and account ascending;
- verify WoW and QA-share denominators, including zero-denominator `null`; and
  verify old-schema fallback returns `cost_metric: list_cost` and
  `purpose_schema_available: false` without querying `purpose`, plus the normal
  eight-bucket history shape with no series.

Frontend acceptance:

- `QA Cost Weekly` renders Month to date in the summary and sortable account table,
  including fixed vendor totals and the inclusive UTC range; allocation-period
  changes do not change these values, and delayed-billing disclosure stays visible;
- `QA Cost Weekly` is reachable from navigation and renders billing-report
  list-cost summary and table values; the Previous reporting week and Previous
  calendar month table headers have the title over the fixed UTC range,
  numeric/percentage cells are right-aligned, and long Purpose text wraps within the `1.5 × Account` limit;
- the restored row-level WoW column is between Previous reporting week and QA
  share, contains only percentage text, and is bold red only above `30%` (with `30%`, `30.01%`,
  and null covered by regression tests);
- below the table **Cost trend** renders eight Sunday labels and every history
  series as a returned-order stack, with the largest eight-week series at the
  bottom and an explicit distinct palette color that remains stable on focus;
- its All and account controls focus only the chart in client state, restore the
  full stack with All, issue no filtered/refetched request, and provide a weekly
  tooltip with each visible source value and total; and
- it makes the fixed report request without global filters or a time-selection
  control, and distinguishes the old-schema state, no configured QA sources, and
  a populated zero-cost source without crashing;
- switching between week and month updates budget and daily cumulative-cost
  titles in both directions, uses period-neutral team-share empty states, and
  distinguishes unavailable scenarios from scenarios without allocated costs.

Verification commands for implementation are:

```bash
cd ci-dashboard && make test-cov
cd ci-dashboard/web && npm test && npm run build
```

`make test-cov` is the repository's enforced backend coverage check and must
finish at or above its configured 90% threshold; the frontend commands must
pass before release.
