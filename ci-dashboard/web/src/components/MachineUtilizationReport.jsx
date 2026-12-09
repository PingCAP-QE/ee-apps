import { useState } from "react";

import { formatDateRangeLabel, formatNumber, formatPercent, formatSampleDuration, useApiData } from "../lib/api";
import { EmptyState, ErrorState, LoadingState, Panel, StatCard, TrendChart } from "./charts";

const DAY_MS = 86_400_000;
const METRICS = { cpu: "CPU", memory: "Memory" };
const BANDS = [
  ["<20%", "#dcecff", "#17477e"], ["20–<40%", "#9ec5f5", "#153758"],
  ["40–<60%", "#84aadc", "#163052"], ["60–<80%", "#f7d195", "#654012"],
  ["≥80%", "#e98a96", "#571b2a"], ["N/A", "#e7ebf1", "#52657e"],
];
const SCATTER_BAND_COLORS = ["#6081af", "#2076ad", "#4c42a5", "#b86d11", "#b84664"];
const hollowAverageBand = (index) => index < 2;
const AVERAGE_LEGEND = "Higher CPU or Memory interval average (%)";
const SIGNALS = {
  load: ["High load", "#b84664"], spike: ["Recurring peaks", "#b86d11"],
  low: ["Low-load candidate", "#3479d5"], thin: ["Limited samples", "#758697"],
  keep: ["No flag", "#4b8b7c"],
};

const pct = (value) => value == null ? "N/A" : formatPercent(value);
const averageBandIndex = (value) => Math.min(4, Math.floor(value / 20));
const maxAverage = ({ metrics }) => Math.max(metrics.cpu.avg, metrics.memory.avg);
const machineKey = (machine) => JSON.stringify([machine.region, machine.cluster_id, machine.machine_id]);
const machineLabel = (machine) => [machine.machine_id, machine.region,
  machine.cluster_id || (machine.resource_class === "cvm" ? "CVM" : null)].filter(Boolean).join(" · ");
const shortDate = (date) => date.slice(5);

function calendarDates({ start_date, end_date }) {
  const start = Date.parse(start_date);
  return Array.from({ length: (Date.parse(end_date) - start) / DAY_MS + 1 }, (_, i) =>
    new Date(start + i * DAY_MS).toISOString().slice(0, 10));
}

export default function MachineUtilizationReport({ dates, accountId, isAws, isAzure, reasons }) {
  const params = { ...dates, account_id: accountId };
  const report = useApiData("/api/v1/utilization/machine-report", params);
  const loading = report.loading || report.responseKey !== JSON.stringify(params);
  const data = loading ? null : report.data;

  return (
    <section className="page-stack" aria-label="Machine utilization report">
      {loading || report.error || !data?.available ? (
        <Panel title="Machine utilization overview" loading={loading} error={loading ? null : report.error}>
          <EmptyState message={reasons[data?.reason] || "The machine report is unavailable."} />
        </Panel>
      ) : <ReportCharts data={data} accountId={accountId} isAws={isAws} isAzure={isAzure} reasons={reasons} />}
    </section>
  );
}

function ReportCharts({ data, accountId, isAws, isAzure, reasons }) {
  const [selectedKey, setSelectedKey] = useState("");
  const [showScreening, setShowScreening] = useState(false);
  const { items, start_date, end_date, uses_native_daily: usesNativeDaily } = data;
  const dates = { start_date, end_date };
  const selectedDays = (Date.parse(end_date) - Date.parse(start_date)) / DAY_MS + 1;
  const canPlot = (machine) => Object.keys(METRICS).every((key) => machine.metrics[key].avg != null);
  const paired = isAws ? [] : items.filter(canPlot);
  const selected = selectedKey && items.find((machine) => machineKey(machine) === selectedKey);

  return (
    <>
      <Panel title="Fleet averages" subtitle={`${formatDateRangeLabel(start_date, end_date)} · Each observed machine counts equally. ${isAzure
        ? "Billing candidates include machines without measurements. Each metric averages observed native daily means equally per machine; missing values are excluded per metric, not weighted by billed duration."
        : isAws
        ? "Each machine’s CPU mean averages its observed CloudWatch daily means. Missing observations are excluded; this is not capacity-weighted."
        : `${usesNativeDaily
          ? "For machines with older mean-only daily values, interval averages weight observed days equally. Other interval averages weight billed minutes or older observed minutes."
          : "Machine interval averages weight billed minutes or older observed minutes."} Missing values are excluded per metric; this is not capacity-weighted.`}`}>
        <div className="stats-grid">
          {Object.entries(METRICS).map(([key, label]) => (
            <StatCard key={key} label={`Fleet ${label} average`} value={pct(data.metrics[key]?.avg)}
              detail={isAws && key === "memory" ? "Not collected for this account"
                : `${formatNumber(data.metrics[key]?.machines)} of ${formatNumber(items.length)} ${isAzure ? "billing candidates" : "observed machines"} have ${label} measurements`}
              tone={key === "memory" ? "teal" : "default"} />
          ))}
        </div>
        {!items.length && <EmptyState message="No saved machine observations for these dates. This does not mean there were no running machines." />}
      </Panel>
      {Boolean(items.length) && <>
        <Panel title="Interval average distribution" subtitle={isAws
          ? "Each observed EC2 machine counts once. Segment labels are machine counts."
          : isAzure ? "Each billing candidate counts once per metric. Segment labels are candidate counts; N/A means no saved measurement for that metric."
          : "Each observed machine counts once per metric. Segment labels are machine counts. N/A means the machine has observations only for the other metric."}>
          {Object.entries(METRICS).filter(([key]) => !isAws || key === "cpu")
            .map(([key, label]) => <DistributionRow key={key} items={items} metric={key} label={label} />)}
          <div className="chart-legend" aria-label="Utilization ranges">
            {BANDS.map(([label, color], i) => <LegendItem key={label} label={label} color={color} missing={i === 5} />)}
          </div>
        </Panel>
        {!isAws && <Panel title="CPU × Memory · machine averages" subtitle={`${formatNumber(paired.length)} machines plotted across ${selectedDays} selected Beijing ${selectedDays === 1 ? "day" : "days"}. Select a dot to show or hide its daily history. ${formatNumber(items.length - paired.length)} excluded for missing CPU or Memory.`}
          actions={!isAzure && paired.length > 0 && <div className="segmented-control" role="group" aria-label="Color scatter dots by">
            {[[false, "Average bands"], [true, "Screening signals"]].map(([screening, label]) => {
              const active = showScreening === screening;
              return <button key={label} type="button" aria-pressed={active}
                className={`segmented-control__button${active ? " segmented-control__button--active" : ""}`}
                onClick={() => setShowScreening(screening)}>{label}</button>;
            })}
          </div>}>
          {paired.length ? <>
            <ScatterPlot machines={paired} selectedKey={selectedKey} showScreening={showScreening} isAzure={isAzure}
              onSelect={(key) => setSelectedKey((current) => current === key ? "" : key)} />
            <div className="chart-legend" aria-label={showScreening ? "Screening signals" : AVERAGE_LEGEND}>
              {showScreening ? Object.entries(SIGNALS).map(([key, [label, color]]) => (
                <LegendItem key={key} label={label} color={color} hollow={key === "thin"} />
              )) : <>
                <strong>{AVERAGE_LEGEND}</strong>
                {SCATTER_BAND_COLORS.map((color, index) => (
                  <LegendItem key={color} label={BANDS[index][0]} color={color} hollow={hollowAverageBand(index)} />
                ))}
              </>}
            </div>
            {!showScreening && <p className="utilization-report__rules">Bands use unrounded interval averages, not daily CPU peaks or screening signals.</p>}
            {!isAzure && <details className="utilization-report__rules">
              <summary>How screening signals are assigned</summary>
              <p>Screening only, not a resize recommendation. A qualifying day has at least 60 recorded minutes for each metric (billed or observed, depending on the data). Limited samples means fewer than 70% of the selected days qualify; billed minutes do not measure monitoring coverage.</p>
              {usesNativeDaily && <p>Machines with older mean-only daily values are also marked Limited samples because those values lack peak and duration.</p>}
              <p>Recurring peaks: one metric reaches 85% on at least three qualifying days. High load additionally requires at least three qualifying days with a daily mean of 65% or more for either metric. Low-load candidates have CPU peaks below 25% and Memory peaks below 40% on at least 80% of qualifying days (at least three days, or all days for a shorter range), with no saved peak of 85% or more.</p>
            </details>}
          </> : <EmptyState message="No machines have both CPU and Memory observations for these dates." />}
        </Panel>}
        {selected && <Panel title={`Machine daily detail · ${machineLabel(selected)}`}
          subtitle={isAzure ? "Solid: native daily mean · Dashed: native daily peak · Memory: available-memory complement. Billed compute duration is approximate; unknown is N/A, not uptime or monitoring coverage."
            : "Solid: daily mean · Dashed: recorded daily peak · Gaps: unavailable values. Duration can be billed runtime or older observation minutes."}>
          <MachineTrend machine={selected} dates={dates} accountId={accountId} reasons={reasons} />
        </Panel>}
        <Panel title={isAws ? "Fleet daily CPU trend" : "Fleet daily utilization trend"}
          subtitle={isAzure
            ? "Beijing dates · Each metric averages observed machines equally. Billing candidates without that metric are excluded, not zero. Gaps mean no observation."
            : isAws
            ? "Beijing dates · Each day averages the CloudWatch daily CPU means of machines observed that day, weighted equally. Gaps mean no observation."
            : usesNativeDaily
              ? "Beijing dates · On dates with older mean-only daily values, observed machines count equally per metric. On other dates, each metric is weighted by billed minutes or older observed minutes. Gaps mean no observation."
              : "Beijing dates · Each metric is weighted by billed minutes or older observed minutes across measured machines, not by machine size. Gaps mean no observation."}>
          <FleetTrend trend={data.daily_trend} dates={dates} isAws={isAws} />
        </Panel>
      </>}
    </>
  );
}

function LegendItem({ label, color, missing, hollow }) {
  return (
    <span className="chart-legend__item">
      <span className={`chart-legend__swatch${missing ? " utilization-report__missing" : ""}`}
        style={hollow ? { color, border: "2px solid currentColor", backgroundColor: "transparent" } : { backgroundColor: color }} />
      <span>{label}</span>
    </span>
  );
}

function DistributionRow({ items, metric, label }) {
  const counts = BANDS.map(() => 0);
  for (const machine of items) {
    const avg = machine.metrics[metric].avg;
    counts[avg == null ? 5 : averageBandIndex(avg)]++;
  }
  return (
    <div className="utilization-report__distribution">
      <strong>{label}</strong>
      <div className="utilization-report__bar" role="img"
        aria-label={`${label}: ${BANDS.map(([name], i) => `${name}: ${counts[i]}`).join(", ")}`}>
        {BANDS.map(([name, backgroundColor, color], i) => counts[i] ? (
          <span key={name} className={i === 5 ? "utilization-report__missing" : undefined}
            title={`${name}: ${formatNumber(counts[i])} machines`}
            style={{ width: `${100 * counts[i] / items.length}%`, backgroundColor, color }}>
            {counts[i] / items.length >= 0.035 ? formatNumber(counts[i]) : ""}
          </span>
        ) : null)}
      </div>
    </div>
  );
}

function ScatterPlot({ machines, selectedKey, showScreening, isAzure, onSelect }) {
  const maxValue = Math.max(...machines.map(maxAverage));
  const max = Math.max(100, Math.ceil(maxValue / 100) * 100);
  const x = (value) => 63 + 574 * value / max;
  const y = (value) => 279 - 244 * value / max;
  const ticks = Array.from({ length: 6 }, (_, i) => max * i / 5);
  const zones = [[0, 0, 30, 30, "#edf4ff"], [0, 70, 30, 100, "#fff4df"], [70, 0, 100, 30, "#fff4df"]];
  const selected = machines.find((machine) => machineKey(machine) === selectedKey);
  const dots = machines.filter((machine) => machine !== selected).sort((a, b) => showScreening
    ? Number(b.status === "thin") - Number(a.status === "thin")
    : maxAverage(a) - maxAverage(b));
  function dot(machine, active = false) {
    const { metrics, status } = machine;
    const [screeningLabel, screeningColor] = isAzure ? [] : SIGNALS[status];
    const band = averageBandIndex(maxAverage(machine));
    const color = showScreening ? screeningColor : SCATTER_BAND_COLORS[band];
    const hollow = showScreening ? status === "thin" : hollowAverageBand(band);
    const bandTip = showScreening ? "" : ` · Average band: ${BANDS[band][0]}`;
    const tip = `${machineLabel(machine)} · CPU ${pct(metrics.cpu.avg)} · Memory ${pct(metrics.memory.avg)}${bandTip}${isAzure ? "" : ` · Screening: ${screeningLabel}`}`;
    return (
      <circle key={machineKey(machine)} cx={x(metrics.cpu.avg)} cy={y(metrics.memory.avg)}
        r={active ? 7 : machines.length > 250 ? 3 : 5} fill={hollow ? (showScreening ? "white" : "transparent") : color}
        stroke={active ? "#12253d" : color} strokeWidth={active || (showScreening && hollow) ? 2 : hollow ? 1 : 0}
        className="utilization-report__dot" role="button" tabIndex={0} aria-pressed={active} aria-label={tip}
        onClick={() => onSelect(machineKey(machine))} onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            onSelect(machineKey(machine));
          }
        }}>
        <title>{tip}</title>
      </circle>
    );
  }
  return (
    <svg className="utilization-report__scatter" viewBox="0 0 665 333" role="group" aria-label="CPU and Memory interval averages by machine">
      {!isAzure && zones.map(([left, bottom, right, top, fill]) => <rect key={`${left}:${bottom}`} x={x(left)} y={y(top)} width={x(right) - x(left)} height={y(bottom) - y(top)} fill={fill} />)}
      {ticks.map((tick) => <g key={tick}>
        <line x1={x(0)} x2={x(max)} y1={y(tick)} y2={y(tick)} stroke="#dce5f0" />
        <line x1={x(tick)} x2={x(tick)} y1={y(max)} y2={y(0)} stroke="#dce5f0" />
        <text x={x(tick)} y="299" textAnchor="middle">{tick}%</text>
        <text x="55" y={y(tick) + 4} textAnchor="end">{tick}%</text>
      </g>)}
      <text x={x(0)} y="22">Memory average</text>
      <text x={x(max)} y="324" textAnchor="end">CPU average</text>
      {!isAzure && <><text x={x(0) + 8} y={y(100) + 16}>Memory-heavy</text>
      <text x={x(0) + 8} y={y(0) - 10}>Both low</text>
      <text x={x(100) - 8} y={y(0) - 10} textAnchor="end">CPU-heavy</text></>}
      {dots.map((machine) => dot(machine))}
      {selected && dot(selected, true)}
    </svg>
  );
}

function utilizationAxisMax(series) {
  const peak = Math.max(0, ...series.flatMap(({ points }) => points.map(([, value]) => value ?? 0)));
  const target = Math.max(1, peak * 1.15);
  const step = target <= 10 ? 1 : target <= 50 ? 5 : 10;
  const ceiling = Math.ceil(target / step) * step;
  return peak <= 100 ? Math.min(100, ceiling) : ceiling;
}

function FleetTrend({ trend, dates, isAws }) {
  if (!trend?.length) return <EmptyState message="No saved fleet trend observations for these dates." />;
  const rows = new Map(trend.map((row) => [row.usage_date, row.metrics]));
  const days = calendarDates(dates);
  const metrics = isAws ? [["cpu", "#205ad8"]] : [["cpu", "#205ad8"], ["memory", "#0f7c82"]];
  const series = metrics.map(([key, color]) => ({
    key, label: METRICS[key], color, type: "line",
    points: days.map((day) => [day, rows.get(day)?.[key]?.avg ?? null]),
  }));
  return (
    <div className="utilization-report__trend">
      <TrendChart series={series} yFormatter={formatPercent} ariaLabel={isAws ? "Fleet daily CPU trend" : "Fleet daily utilization trend"}
        yMax={utilizationAxisMax(series)}
        xLabelFormatter={shortDate}
        tooltipLabelFormatter={(date) => {
          const row = rows.get(date);
          if (!row) return `${date} · No observation`;
          return isAws ? `${date} · ${formatNumber(row.cpu.machines)} observed machines`
            : `${date} · CPU ${formatNumber(row.cpu.machines)} / Memory ${formatNumber(row.memory.machines)} machines`;
        }} />
    </div>
  );
}

function MachineTrend({ machine, dates, accountId, reasons }) {
  const { machine_id, region, cluster_id, resource_class } = machine;
  // CVM has no cluster ID; its canonical key within the account is region + machine ID.
  const params = { kind: "machine", ...dates, account_id: accountId, machine_id, region, cluster_id, resource_class, page_size: 31 };
  const result = useApiData("/api/v1/utilization/daily", params);
  const loading = result.loading || result.responseKey !== JSON.stringify(params);
  if (loading) return <LoadingState />;
  if (result.error) return <ErrorState error={result.error} />;
  if (!result.data?.available || result.data.has_more || result.data.interval_summary?.reason) {
    const reason = result.data?.reason ?? result.data?.interval_summary?.reason;
    return <EmptyState message={reasons[reason] || "Daily observations are unavailable for this machine."} />;
  }
  const rows = result.data.items.filter((row) => machineKey(row) === machineKey(machine));
  const days = calendarDates(dates);
  return <div className="page-grid page-grid--two-column">
    {Object.keys(METRICS).map((metric) => <MachineMetricTrend key={metric} machineId={machine_id}
      rows={rows} days={days} metric={metric} summary={result.data.interval_summary?.metrics?.[metric]} />)}
  </div>;
}

function MachineMetricTrend({ machineId, rows, days, metric, summary }) {
  const values = new Map(rows.map((row) => [row.usage_date, row.metrics[metric]]));
  if (!rows.some((row) => row.metrics[metric]?.avg != null)) {
    return <EmptyState message={`No saved ${METRICS[metric]} observations for this machine in the selected dates.`} />;
  }
  const series = [["avg", "Daily mean", "#205ad8", false], ["peak", "Daily peak", "#b65b25", true]]
    .map(([key, label, color, dash]) => ({ key, label, color, dash, type: "line", points: days.map((day) => [day, values.get(day)?.[key] ?? null]) }));
  return (
    <div className="utilization-report__trend">
      <strong>{METRICS[metric]}</strong>
      {summary && <p>Interval mean {pct(summary.avg)} · peak {pct(summary.peak)} · Duration: {formatSampleDuration(summary.sample_minutes)}
        {(summary.valid_days ?? summary.observed_days) != null && ` · Observed days: ${formatNumber(summary.valid_days ?? summary.observed_days)} (weighted equally)`}</p>}
      <TrendChart series={series} yFormatter={formatPercent} ariaLabel={`${machineId} · ${METRICS[metric]} daily trend`}
        yMax={utilizationAxisMax(series)} xLabelFormatter={shortDate}
        tooltipLabelFormatter={(date) => `${date} · Duration: ${formatSampleDuration(values.get(date)?.sample_minutes)}`} />
    </div>
  );
}
