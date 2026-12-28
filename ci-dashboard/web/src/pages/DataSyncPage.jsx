import { Fragment, useEffect, useId, useRef, useState } from "react";

import {
  filterSyncRows, mergeSyncRows, SYNC_MODULE_LABELS, SYNC_MODULES, SYNC_SOURCES,
  SYNC_STATUSES, syncDate, syncDuration, syncTime, useDataSyncSections,
} from "../lib/dataSync";
import "./dataSync.css";

const SECTION_LABELS = { catalog: "业务清单", execution: "执行状态", progress: "数据进度" };
const REASONS = {
  DeadlineExceeded: "执行超时", BackoffLimitExceeded: "重试次数已达上限",
  PodFailurePolicy: "运行失败策略终止", FailedIndexes: "部分执行失败",
  MaxFailedIndexesExceeded: "失败数量已达上限", SuccessPolicy: "已满足成功条件",
  CompletionsReached: "执行已完成",
};
const latestScheduled = (step) => step.runs?.find((run) => run.source === "scheduled");
const latestSuccess = (step) => step.runs?.find((run) => run.status === "success");
const stepLabel = (step, index) => step.label || `同步步骤 ${index + 1}`;
const statusLabel = (row) => row.steps.length > 1 && row.status === "failed" ? "步骤失败"
  : row.steps.length > 1 && row.status === "success" ? "各步骤最近成功" : SYNC_STATUSES[row.status].label;
const stepStatus = (row, step) => row.executionUnavailable ? "unknown" : step.paused ? "paused"
  : SYNC_STATUSES[step.status] ? step.status : "unknown";
const runLabel = (run) => `${run.status === "success" ? "成功" : run.status === "failed" ? "失败" : SYNC_STATUSES[run.status]?.label || "未知"} · ${SYNC_SOURCES[run.source] || "来源未知"}`;

function Badge({ status = "unknown", children }) {
  const value = SYNC_STATUSES[status] || SYNC_STATUSES.unknown;
  return <span className={`ds-badge ds-${status}`}><span aria-hidden="true">{value.icon}</span>{children || value.label}</span>;
}

function RunHistory({ step, index }) {
  const [selected, setSelected] = useState(null);
  const [position, setPosition] = useState({ left: 10, top: 10 });
  const id = useId();
  function showRun(index, event) {
    const rect = event?.currentTarget?.getBoundingClientRect?.();
    if (rect) setPosition({ left: Math.max(10, Math.min(rect.left - 18, globalThis.innerWidth - 295)), top: Math.max(10, rect.top - 220) });
    setSelected(index);
  }
  useEffect(() => {
    if (selected === null || typeof window === "undefined") return undefined;
    const hide = () => setSelected(null);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => { window.removeEventListener("scroll", hide, true); window.removeEventListener("resize", hide); };
  }, [selected]);
  const runs = (step.runs || []).slice(0, 14);
  return <div className="ds-history">
    <div className="ds-history-track" role="group" aria-label={`${stepLabel(step, index)} 最近可见运行，旧到新；空位不表示失败`}>
      {Array.from({ length: 14 - runs.length }, (_, gap) => <span key={`gap-${gap}`} className="ds-run-gap" aria-hidden="true" />)}
      {runs.map((run, runIndex) => ({ run, runIndex })).reverse().map(({ run, runIndex }) => <button
        key={`${run.name}-${runIndex}`} type="button" className={`ds-run ds-${run.status}`} data-source={run.source}
        aria-label={`${stepLabel(step, index)} · ${runLabel(run)} · 计划 ${syncTime(run.scheduledAt, true)} · 开始 ${syncTime(run.startedAt, true)} · 结束 ${syncTime(run.finishedAt, true)} · 耗时 ${syncDuration(run)}`}
        aria-describedby={selected === runIndex ? id : undefined}
        onMouseEnter={(event) => showRun(runIndex, event)} onMouseLeave={() => setSelected(null)}
        onFocus={(event) => showRun(runIndex, event)} onBlur={() => setSelected(null)} onClick={(event) => showRun(runIndex, event)}
        onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); setSelected(null); } }}
      >{run.source !== "scheduled" && <span className="ds-run-source" aria-hidden="true">{run.source === "manual" ? "M" : "?"}</span>}</button>)}
    </div>
    <span className="ds-subline ds-history-note">{runs.length ? `可见 ${runs.length} 条 · 历史保留有限` : "无可见运行证据"}</span>
    {selected !== null && runs[selected] && <div className="ds-run-popover" role="tooltip" id={id} style={position}>
      <strong>{runLabel(runs[selected])}</strong><br />计划 {syncTime(runs[selected].scheduledAt, true)}<br />
      开始 {syncTime(runs[selected].startedAt, true)}<br />结束 {syncTime(runs[selected].finishedAt, true)}<br />耗时 {syncDuration(runs[selected])}
      {runs[selected].reason && <><br />{REASONS[runs[selected].reason] || "执行失败，原因待核实"}</>}
    </div>}
  </div>;
}

function ScheduledResult({ row }) {
  if (row.status === "excluded") return <><Badge status="excluded" /><span className="ds-subline">不纳入逾期判断</span></>;
  return <>
    {(row.steps.length !== 1 || row.executionUnavailable) && <><Badge status={row.status}>{statusLabel(row)}</Badge>
      {row.steps.length > 1 && <span className="ds-subline">仅步骤状态，不代表同一批次</span>}</>}
    {row.steps.map((step, index) => {
      const success = latestSuccess(step);
      const scheduled = latestScheduled(step);
      const status = stepStatus(row, step);
      return <div className="ds-step-status" key={step.name}>
        {row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
        <Badge status={status}>{status === "success" ? "最近定时成功" : status === "unknown" ? "定时结果未知" : undefined}</Badge>
        {step.active && status !== "running" && <span className="ds-subline ds-active">另有执行中</span>}
        <span className="ds-subline">{step.paused ? "已暂停，不判逾期" : `最近可见计划 ${syncTime(scheduled?.scheduledAt)}`}</span>
        <span className={`ds-subline ${success?.source === "manual" ? "ds-manual-note" : ""}`}>
          {success ? `最近成功 ${syncTime(success.finishedAt)} · ${SYNC_SOURCES[success.source] || "来源未知"}` : "最近成功 — · 缺少可见证据"}
        </span>
      </div>;
    })}
  </>;
}

function DataSyncDetail({ row, sections, onClose }) {
  const dialogRef = useRef(null);
  useEffect(() => { dialogRef.current?.showModal?.(); }, []);
  return <dialog className="ds-dialog" ref={dialogRef} aria-labelledby="ds-detail-title" onClose={onClose}
    onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="ds-drawer">
      <header className="ds-drawer-header"><div><span className="ds-eyebrow">同步对象详情 · 只读</span><h2 id="ds-detail-title">{row.name}</h2></div>
        <button className="ds-button" type="button" onClick={onClose} aria-label="关闭详情">×</button></header>
      <div className="ds-drawer-body">
        <section><h3>业务对象 <Badge status={row.status}>{statusLabel(row)}</Badge></h3><dl className="ds-detail-grid">
          <dt>所属模块</dt><dd>{SYNC_MODULE_LABELS[row.module]}</dd><dt>用途</dt><dd>{row.purpose || "—"}</dd>
          <dt>厂商</dt><dd>{row.vendor || "—"}</dd><dt>完整账号 ID</dt><dd><code>{row.accountId || "—"}</code></dd>
        </dl></section>
        <section><h3>数据进度与新鲜度</h3><dl className="ds-detail-grid">
          <dt>数据更新至</dt><dd>{syncDate(row.progress?.updatedThrough)}{sections.progress.data?.stale ? " · 已过期" : ""}</dd>
          {row.module === "Cloud Cost" && <><dt>已汇总至</dt><dd>{syncDate(row.progress?.summaryDate)}</dd>
            <dt>已归因至</dt><dd>{syncDate(row.progress?.attributionDate)}</dd><dt>当前发布至</dt><dd>{syncDate(row.progress?.publicationDate)}</dd></>}
          {row.module === "Roster" && <><dt>员工最近观测</dt><dd>{syncTime(row.progress?.employeesLastSeenAt, true)}</dd>
            <dt>组织最近观测</dt><dd>{syncTime(row.progress?.groupsLastSeenAt, true)}</dd></>}
          <dt>新鲜度</dt><dd>未评估</dd><dt>预期日 / 延迟</dt><dd>— / —</dd>
        </dl><p className="ds-note">{row.module === "Cloud Cost" ? "首页以已归因日期为准；各阶段独立展示，日期相同也不代表完整发布。" : row.module === "Cloud Utilization" ? "仅查询最近 30 个北京时间日期内的有效指标。" : row.module === "Roster" ? "首页取员工与组织最近观测时间的较早值，缺失则未知。" : "无可靠业务日期时保持未知，不以执行时间代替数据日期。"}
          新鲜度尚无可用结果，不以今天减数据日期推算。</p></section>
        <section><h3>步骤与最近可见运行</h3>
          {row.executionUnavailable && <p className="ds-note">执行证据不可用或已过期，不计为健康。</p>}
          {row.steps.length > 1 && <p className="ds-note">各步骤独立展示，不拼接批次，不合成端到端结果、运行柱、耗时或成功率。</p>}
          {row.steps.map((step, index) => <article className="ds-step-card" key={step.name}><h4>{stepLabel(step, index)}</h4>
            <Badge status={stepStatus(row, step)} /><dl className="ds-detail-grid">
              <dt>原始计划</dt><dd><code>{step.cron || "—"}</code></dd><dt>显式时区</dt><dd>{step.zone || "未知，不使用本地时区代替"}</dd>
              <dt>下次执行</dt><dd>{step.paused ? "已暂停" : syncTime(step.nextAt, true)}</dd>
              <dt>最近定时耗时</dt><dd>{syncDuration(latestScheduled(step))}</dd>
            </dl><RunHistory step={step} index={index} />
            {(step.runs || []).slice(0, 14).map((run, runIndex) => <div className="ds-run-record" key={`${run.name}-${runIndex}`}>
              <strong>{runLabel(run)}</strong><p>计划 {syncTime(run.scheduledAt, true)}<br />开始 {syncTime(run.startedAt, true)}<br />
                结束 {syncTime(run.finishedAt, true)} · 耗时 {syncDuration(run)}</p>
              {run.reason && <p className="ds-reason">{REASONS[run.reason] || "原因待核实"}（{run.reason}）</p>}
            </div>)}
          </article>)}
          {!row.steps.length && <p className="ds-note">没有可用步骤证据。</p>}
        </section>
        <section><h3>统计证据</h3><dl className="ds-detail-grid"><dt>30 天成功率</dt><dd>— · 缺少完整计划与历史配置证据</dd>
          <dt>成功耗时 P50</dt><dd>— · 不以可见记录冒充完整统计</dd><dt>连续失败</dt><dd>— · 未验证相邻完整周期</dd>
          <dt>长期未成功</dt><dd>— · 证据不足，不推断</dd></dl></section>
        <section><details><summary>技术信息与观测时间</summary><dl className="ds-detail-grid">
          <dt>稳定对象键</dt><dd><code>{row.key}</code></dd><dt>技术步骤名</dt><dd>{row.steps.map((step) => <div key={step.name}><code>{step.name}</code></div>)}</dd>
          <dt>最近可见运行名</dt><dd>{row.steps.flatMap((step) => (step.runs || []).map((run, index) => <div key={`${step.name}-${index}`}><code>{run.name}</code></div>))}</dd>
          {Object.entries(SECTION_LABELS).map(([key, label]) => <Fragment key={key}><dt>{label}观测</dt><dd>{syncTime(sections[key].data?.observedAt, true)}{sections[key].data?.stale ? " · 已过期" : ""}</dd></Fragment>)}
          <dt>展示时区</dt><dd>Asia/Shanghai</dd><dt>日志</dt><dd>暂无经验证的控制台链接</dd>
        </dl></details></section>
      </div><footer className="ds-drawer-footer"><span>只读查看，不会触发同步</span><button type="button" className="ds-button" disabled>立即同步（暂未开放）</button></footer>
    </div>
  </dialog>;
}

export default function DataSyncPage({ onAccessDenied }) {
  const { sections, refresh } = useDataSyncSections(onAccessDenied);
  const [filters, setFilters] = useState({ module: "all", status: "all", query: "", priority: true });
  const [collapsed, setCollapsed] = useState({});
  const [detailKey, setDetailKey] = useState(null);
  const [copyNotice, setCopyNotice] = useState("");
  const rows = mergeSyncRows(sections);
  const selected = filterSyncRows(rows, filters);
  const detail = rows.find((row) => row.key === detailKey);
  const catalogReady = Boolean(sections.catalog.data);
  const executionReady = Boolean(sections.execution.data && !sections.execution.data.stale);
  const counts = Object.fromEntries(Object.keys(SYNC_STATUSES).map((status) => [status, rows.filter((row) => row.status === status).length]));
  const busy = Object.values(sections).some((section) => section.loading);
  const changeFilter = (key, value) => setFilters((current) => ({ ...current, [key]: value }));
  const observedTimes = Object.values(sections).map((section) => section.data?.observedAt).filter(Boolean).sort();
  const nextTimes = executionReady ? rows.flatMap((row) => row.steps.filter((step) => !step.paused && step.nextAt).map((step) => step.nextAt)).sort((a, b) => Date.parse(a) - Date.parse(b)) : [];
  const active = executionReady && rows.some((row) => row.status === "running" || row.steps.some((step) => step.active));
  const incomplete = Object.values(sections).some((section) => !section.data || section.data.stale || section.data.partial);
  async function copyId(value) {
    try { await navigator.clipboard.writeText(value); setCopyNotice("已复制完整 ID"); }
    catch { setCopyNotice("复制不可用，请从详情选择完整 ID 复制"); }
  }

  return <div className="data-sync-page" lang="zh-CN">
    <header className="ds-page-header"><div className="ds-heading"><span className="ds-page-icon" aria-hidden="true">⟳</span><div>
      <span className="ds-eyebrow">管理 / 数据同步</span><h1>数据同步管理</h1><p>看清定时执行，也看清数据推进。缺少证据，不作推断。</p></div></div>
      <div className="ds-header-actions"><div className="ds-observed"><span>最近观测 · 北京时间</span><strong>{syncTime(observedTimes.at(-1), true)}</strong></div>
        <button type="button" className="ds-button" onClick={refresh} aria-busy={busy}>⟳ 刷新</button></div>
    </header>
    <div className="ds-read-only"><span>只读查看 · 刷新仅重新读取状态，不会触发同步任务。</span>
      <span>{active ? "执行状态每 15 秒自动刷新" : "执行状态每 60 秒自动刷新"} · 页面隐藏时暂停</span></div>
    <div className="ds-section-notices" aria-live="polite">{Object.entries(SECTION_LABELS).map(([key, label]) => {
      const section = sections[key];
      return <span key={key} className={section.error ? "ds-notice ds-notice-error" : section.data?.stale || section.data?.partial ? "ds-notice ds-notice-warning" : "ds-notice"}>
        {label}：{section.loading && !section.data ? "读取中…" : section.error ? "暂不可用，请刷新重试" : section.data?.stale ? "观测已过期，不计为健康" : section.data?.partial ? "部分数据缺失，覆盖不完整" : section.data ? "已读取" : "尚未读取"}
        {section.data?.stale && section.data?.partial ? " · 部分数据缺失" : ""}
      </span>;
    })}</div>
    <section className="ds-health" aria-label="全量执行概览"><div className={`ds-health-summary ${counts.failed ? "ds-has-failure" : ""}`}>
      <span className="ds-eyebrow">执行健康概览 · 全量对象{incomplete ? " · 证据不完整" : ""}</span>
      <h2>{!catalogReady ? "等待业务清单" : !rows.length ? "暂无业务对象，不能据此判断健康" : !executionReady ? "执行结果待确认"
        : counts.failed ? <><strong>{counts.failed}</strong> 项定时 / 步骤失败，优先关注</> : counts.unknown ? `${counts.unknown} 项执行结果待确认` : "当前可见记录未标记定时失败"}</h2>
      <p>执行结果、数据进度与新鲜度分别呈现。手动成功不会覆盖定时失败。</p>
      <div className="ds-health-foot">新鲜度未评估 <strong>{catalogReady ? rows.length : "—"}</strong> 项 · 数据延迟 —<br />
        下次步骤 {syncTime(nextTimes[0])} · 连续失败 —</div>
    </div><div className="ds-stats" aria-label="全量执行状态计数">
      {[["total", "业务对象"], ["success", "最近定时成功"], ["failed", "定时 / 步骤失败"], ["running", "执行中"], ["paused", "已暂停"], ["excluded", "不参与"], ["unknown", "执行未知"], ["consecutive", "连续失败"]].map(([key, label]) =>
        <div className={`ds-stat ds-${key}`} key={key}><span>{label}</span><strong>{key === "consecutive" || !catalogReady || (key !== "total" && !executionReady) ? "—" : key === "total" ? `${sections.catalog.data.partial ? "至少 " : ""}${rows.length}` : counts[key]}</strong></div>)}
    </div></section>
    <section className="ds-catalog" aria-labelledby="ds-catalog-title"><header className="ds-catalog-heading"><div><span className="ds-eyebrow">同步清单</span>
      <h2 id="ds-catalog-title">同步对象 <span className="ds-count">{catalogReady ? rows.length : "—"}</span></h2><p>按业务对象组织，定时与手动结果分开看。</p></div><span className="ds-subline">历史保留有限，不代表完整运行历史</span></header>
      <div className="ds-module-tabs" role="group" aria-label="按模块筛选">{["all", ...SYNC_MODULES].map((module) => <button type="button" key={module}
        aria-pressed={filters.module === module} onClick={() => changeFilter("module", module)}>{module === "all" ? "全部对象" : SYNC_MODULE_LABELS[module]}
        <span className="ds-count">{catalogReady ? module === "all" ? rows.length : rows.filter((row) => row.module === module).length : "—"}</span></button>)}</div>
      <div className="ds-toolbar"><label className="ds-search"><span aria-hidden="true">⌕</span><input type="search" placeholder="搜索业务名、厂商或完整 ID" aria-label="搜索业务名、厂商或完整 ID"
        value={filters.query} onChange={(event) => changeFilter("query", event.target.value)} /></label>
        <label>执行状态 <select value={filters.status} onChange={(event) => changeFilter("status", event.target.value)}><option value="all">全部状态</option>
          {Object.entries(SYNC_STATUSES).map(([key, value]) => <option key={key} value={key}>{value.label}</option>)}</select></label>
        <label><input type="checkbox" checked={filters.priority} onChange={(event) => changeFilter("priority", event.target.checked)} />异常优先</label>
        <span className="ds-match-count" aria-live="polite">{catalogReady ? `显示 ${selected.length} / ${rows.length} 项` : "等待清单"}</span>
      </div>
      {!catalogReady ? <div className="ds-empty" role="status">{sections.catalog.loading ? <><div className="ds-skeleton" /><div className="ds-skeleton" /><span>正在读取业务对象…</span></> : "业务清单暂不可用，其他分区独立加载；请刷新重试。"}</div>
        : <div className="ds-table-wrap"><table className="ds-table" aria-label="数据同步对象"><colgroup><col style={{ width: "27%" }} /><col style={{ width: "18%" }} /><col style={{ width: "12%" }} /><col style={{ width: "19%" }} /><col style={{ width: "14%" }} /><col style={{ width: "10%" }} /></colgroup>
          <thead><tr><th scope="col">业务对象 / 账号</th><th scope="col">最近定时结果<span>最近成功及来源</span></th><th scope="col">数据更新至</th>
            <th scope="col">最近可见运行<span>旧 → 新 · 最多 14 次 / 每步骤</span></th><th scope="col">下次执行 / 耗时<span>时间为北京时间</span></th><th scope="col">操作</th></tr></thead>
          <tbody>{SYNC_MODULES.map((module) => {
            const group = selected.filter((row) => row.module === module);
            if (!group.length) return null;
            const failures = group.filter((row) => row.status === "failed").length;
            return <Fragment key={module}><tr className="ds-group"><th colSpan={6} scope="colgroup"><button type="button" aria-expanded={!collapsed[module]}
              onClick={() => setCollapsed((value) => ({ ...value, [module]: !value[module] }))}><span aria-hidden="true">{collapsed[module] ? "▸" : "▾"}</span>
              {SYNC_MODULE_LABELS[module]}<span className="ds-group-count">{group.length} 项</span>{failures > 0 && <span className="ds-group-failed">{failures} 项失败</span>}</button></th></tr>
              {!collapsed[module] && group.map((row) => <tr key={row.key} className={row.status === "failed" ? "ds-failed-row" : ""}>
                <td><div className="ds-object-name">{row.name}</div>{row.accountId && <>{row.purpose && <div className="ds-purpose">{row.purpose}</div>}<div className="ds-account-line">
                  <code title={row.accountId}>{row.accountId}</code><button type="button" className="ds-copy" aria-label={`复制 ${row.accountId}`} onClick={() => copyId(row.accountId)}>⧉</button><span>· {row.vendor}</span></div></>}</td>
                <td><ScheduledResult row={row} /></td><td><span className="ds-progress">{syncDate(row.progress?.updatedThrough)}</span>
                  {sections.progress.data?.stale && <span className="ds-subline">观测已过期</span>}</td>
                <td>{row.steps.map((step, index) => <div className="ds-history-step" key={step.name}>{row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
                  <RunHistory step={step} index={index} /></div>)}{!row.steps.length && <span className="ds-subline">无步骤运行证据</span>}</td>
                <td>{row.steps.map((step, index) => <div className="ds-plan" key={step.name}>{row.steps.length > 1 && <span className="ds-step-label">{stepLabel(step, index)}</span>}
                  <span>{step.paused ? "已暂停" : syncTime(step.nextAt)}</span><span className="ds-subline">最近定时耗时 {syncDuration(latestScheduled(step))}</span></div>)}{!row.steps.length && "—"}</td>
                <td className="ds-actions"><button type="button" className="ds-detail-button" onClick={() => setDetailKey(row.key)}>查看详情 ↗</button>
                  <button type="button" className="ds-button" disabled title="立即同步暂未开放" aria-label="立即同步，暂未开放">立即同步</button></td>
              </tr>)}</Fragment>;
          })}</tbody></table></div>}
      {catalogReady && selected.length === 0 && <div className="ds-empty"><h3>{rows.length ? "没有匹配的同步对象" : "当前清单未包含业务对象"}</h3><p>空清单不代表全部正常。</p>
        <button type="button" className="ds-button" onClick={() => setFilters({ module: "all", status: "all", query: "", priority: true })}>清除筛选</button></div>}
      <footer className="ds-table-footer"><div className="ds-legend"><span><i className="ds-success" />成功</span><span><i className="ds-failed" />失败</span><span><i className="ds-running" />执行中</span>
        <span><i className="ds-unknown" />未知</span><span>M 手动 · ? 来源未知</span></div><span title="缺少完整计划与历史配置证据，不从可见记录计算统计">30 天成功率 / P50：— ⓘ</span></footer>
    </section>
    <footer className="ds-page-footer"><span>执行成功 ≠ 数据新鲜 · 多步骤不合成端到端结果</span><span>Asia/Shanghai · 只读</span></footer>
    <div role="status" aria-live="polite" className="ds-copy-notice">{copyNotice}</div>
    {detail && <DataSyncDetail key={detail.key} row={detail} sections={sections} onClose={() => setDetailKey(null)} />}
  </div>;
}
