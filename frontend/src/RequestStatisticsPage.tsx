import { ArrowLeft, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

import { fetchRequestStatistics } from "./api";
import { formatCompactNumber, formatNumber } from "./dashboard";
import { formatLogTimestamp } from "./requestLogs";
import { percent } from "./RequestQuota";
import { useVisibleRefresh } from "./useVisibleRefresh";
import type { RequestCycle, RequestStatistics } from "./types";
import "./requestStatistics.css";

// 每个柱子只包含一个窗口的一轮记录。额度的两项是对照值，不能堆叠。
const metrics = {
  Tokens: ["输入", "输出"],
  额度消耗: ["本服务估算", "账号观测降幅"],
  请求次数: ["成功", "失败"]
};
type Metric = keyof typeof metrics;
type Period = { from: number; until: number };

// 只有 Tokens 纵轴使用 K、M、B 缩写，卡片、悬停明细和读屏说明保留千分位完整数字。
const tokenAxis = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 2 });

function stamp(seconds: number) {
  return formatLogTimestamp(new Date(seconds * 1000).toISOString());
}

function cycleTime(cycle: RequestCycle) {
  return `${stamp(cycle.start_at)} 至 ${stamp(cycle.end_at)}`;
}

function isCurrent(cycle: RequestCycle, now: number) {
  return cycle.start_at <= now && now < cycle.end_at;
}

// 保留未经截断的计算结果，超过整轮额度时明确提示外推偏差。
function estimateNote(cycle: RequestCycle) {
  const notes = [];
  if (cycle.historical) notes.push(`${cycle.historical} 次沿用历史系数`);
  if (Number(cycle.estimate_pp?.toFixed(3)) > 100) notes.push("估算超出整轮额度，偏差较大");
  return notes.join(" · ");
}

// 按本地自然日判断相交。结束日期包含当天，跨午夜或夏令时不截断柱子。
function dateRange(range: string, start: string, end: string, now: number): Period {
  if (range === "custom") {
    const until = new Date(end + "T00:00:00");
    until.setDate(until.getDate() + 1);
    return { from: start ? Date.parse(start + "T00:00:00") / 1000 : -Infinity, until: end ? +until / 1000 : Infinity };
  }
  if (range === "all") return { from: -Infinity, until: Infinity };
  const from = new Date(now * 1000);
  from.setHours(0, 0, 0, 0);
  from.setDate(from.getDate() - Number(range) + 1);
  return { from: +from / 1000, until: Infinity };
}

function CurrentCycle({ label, cycle }: { label: string; cycle?: RequestCycle }) {
  // 区分未上报用量和真实 0，避免把未估算的请求算作免费。
  return (
    <section className="cycle-summary" aria-label={`当前 ${label} 周期`}>
      <h3>当前 {label} <span>{cycle ? cycleTime(cycle) : "暂无周期数据"}</span></h3>
      {cycle && (
        <dl>
          <div>
            <dt>请求次数</dt>
            <dd>{formatNumber(cycle.requests)}</dd>
            <small>成功 {formatNumber(cycle.successes)} 次</small>
          </div>
          <div>
            <dt>Tokens</dt>
            <dd>{cycle.usage ? formatNumber(cycle.usage.total) : "—"}</dd>
            <small>已上报 {cycle.reported}/{cycle.requests} 次</small>
          </div>
          <div>
            <dt>本服务估算</dt>
            <dd>{percent(cycle.estimate_pp)}</dd>
            <small>覆盖 {cycle.estimated}/{cycle.successes} 次成功请求</small>
            {estimateNote(cycle) && <div><small>{estimateNote(cycle)}</small></div>}
          </div>
          <div>
            <dt>账号观测降幅</dt>
            <dd>{percent(cycle.observed_pp)}</dd>
            <small>含其他客户端</small>
          </div>
        </dl>
      )}
    </section>
  );
}

function barValues(row: RequestCycle, metric: Metric) {
  if (metric === "额度消耗") return [row.estimate_pp, row.observed_pp];
  if (metric === "请求次数") return [row.successes, row.requests - row.successes];
  return [row.usage?.input ?? null, row.usage?.output ?? null];
}

// 悬停和键盘聚焦共用明细区，横向滚动时不会把浮层截在绘图区外。
function CycleDetails({ cycle }: { cycle: RequestCycle }) {
  const { usage } = cycle;
  return (
    <div className="cycle-details" aria-live="polite">
      <strong>{cycleTime(cycle)}</strong>
      <span>请求 {formatNumber(cycle.requests)} 次 · 成功 {formatNumber(cycle.successes)} 次</span>
      <span>本服务估算 {percent(cycle.estimate_pp)}（覆盖 {cycle.estimated}/{cycle.successes}）</span>
      {estimateNote(cycle) && <span>{estimateNote(cycle)}</span>}
      <span>账号观测降幅 {percent(cycle.observed_pp)}</span>
      <span>Tokens {usage ? formatNumber(usage.total) : "—"}（已上报 {cycle.reported}/{cycle.requests}）</span>
      {usage && <>
        <span>输入 {formatNumber(usage.input)}（含缓存 {formatNumber(usage.cached)}）</span>
        <span>输出 {formatNumber(usage.output)}（含推理 {formatNumber(usage.reasoning)}）</span>
      </>}
    </div>
  );
}

type ChartProps = {
  label: string;
  cycles: RequestCycle[];
  metric: Metric;
  now: number;
  period: Period;
};

function CycleChart({ label, cycles, metric, now, period }: ChartProps) {
  const rows = cycles.filter((row) => row.end_at > period.from && row.start_at < period.until);
  const [selected, setSelected] = useState<number>();
  const [hovered, setHovered] = useState<number>();
  const scroll = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  const active = rows.find((row) => row.start_at === (hovered ?? selected)) ?? rows.at(-1);
  const quota = metric === "额度消耗";
  const values = rows.map((row) => barValues(row, metric));
  // 同一周期的输入输出或成功失败可以相加，两种额度读数取较大值确定纵轴。
  const maximum = values.reduce((max, [a, b]) =>
    Math.max(max, quota ? Math.max(a ?? 0, b ?? 0) : (a ?? 0) + (b ?? 0)), 0);
  const ceiling = quota ? maximum || 100 : Math.max(2, Math.ceil(maximum / 2) * 2);

  useLayoutEffect(() => {
    // 翻阅旧周期时保留位置，仅已停在最右侧的图表自动跟随新周期。
    if (scroll.current && followLatest.current) scroll.current.scrollLeft = scroll.current.scrollWidth;
  }, [rows.at(-1)?.end_at, rows.length]);

  const axisLabel = (value: number) =>
    metric === "Tokens" ? tokenAxis.format(value) : quota ? percent(value) : formatCompactNumber(value);
  return (
    <section className="cycle-chart" aria-label={`${label} 周期图`}>
      <header>
        <h3>{label} <span>{rows.length} 个周期</span></h3>
        <div className="cycle-legend">
          {metrics[metric].map((name, index) => <span key={name}><i className={`series-${index}`} />{name}</span>)}
        </div>
      </header>
      {!active ? <p>所选日期内没有已知周期</p> : <>
        <div className="cycle-plot">
          <div className="cycle-scale" aria-hidden="true">
            {[ceiling, ceiling / 2, 0].map((n) => <span key={n}>{axisLabel(n)}</span>)}
          </div>
          <div className="cycle-scroll" ref={scroll} onMouseLeave={() => setHovered(undefined)}
            onScroll={({ currentTarget }) => {
              followLatest.current = currentTarget.scrollWidth - currentTarget.clientWidth - currentTarget.scrollLeft <= 1;
            }}>
            <div className="cycle-bars">
              {rows.map((row, index) => {
                const current = isCurrent(row, now);
                const text = stamp(row.start_at);
                const description = values[index].map((n, i) =>
                  `${metrics[metric][i]} ${n == null || quota ? percent(n) : formatNumber(n)}`).join("，");
                return (
                  <button key={row.start_at} type="button"
                    className={`cycle-bar${current ? " current" : ""}${row === active ? " highlighted" : ""}`}
                    aria-label={`${current ? "当前 " : ""}${label} ${cycleTime(row)}，${description}`}
                    aria-pressed={row === active}
                    onMouseEnter={() => setHovered(row.start_at)}
                    onFocus={() => { setHovered(undefined); setSelected(row.start_at); }}
                    onClick={() => setSelected(row.start_at)}
                  >
                    <span className={quota ? "cycle-pair" : "cycle-stack"}>
                      {values[index].map((n, i) => n !== null
                        ? <i key={i} className={`series-${i}`} style={{ height: `${n / ceiling * 100}%` }} />
                        : (quota || !i) && <span key={i}>—</span>)}
                    </span>
                    <span className="cycle-tick">{text.slice(5, 10)}<br />{text.slice(11, 16)}</span>
                  </button>
                );
              })}
            </div>
          </div>
        </div>
        <CycleDetails cycle={active} />
      </>}
    </section>
  );
}

export function RequestStatisticsPage({ apiKey, initialAccount, onBack }: {
  apiKey: string; initialAccount: string; onBack: () => void;
}) {
  const [data, setData] = useState<RequestStatistics>();
  const [key, setKey] = useState(initialAccount.startsWith("key:") ? initialAccount.slice(4) : "");
  const [metric, setMetric] = useState<Metric>("Tokens");
  const [range, setRange] = useState("7");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");

  // 仅密钥变化时清空旧账号数据，普通刷新不重置用户选择。
  useEffect(() => setData(undefined), [apiKey]);
  const load = useCallback((signal: AbortSignal) => fetchRequestStatistics(apiKey, signal), [apiKey]);
  const { loading, error, refresh } = useVisibleRefresh(true, 30_000, load, (snapshot) => {
    setData(snapshot);
    setKey((previous) => {
      if (snapshot.accounts.some((a) => a.key === previous)) return previous;
      if (initialAccount !== "all") return "";
      return snapshot.accounts.find((a) => a.cycles.length)?.key ?? snapshot.accounts[0]?.key ?? "";
    });
  });

  const account = data?.accounts.find((a) => a.key === key);
  const now = data?.as_of ?? 0;
  const period = dateRange(range, start, end, now);
  const windows = ([300, 10080] as const).map((minutes) => ({
    label: minutes === 300 ? "5h" : "Weekly",
    cycles: account?.cycles.filter((row) => row.minutes === minutes) ?? []
  })).filter(({ cycles }) => cycles.length);

  return (
    <section className="panel" aria-label="请求统计" aria-busy={loading}>
      <header className="toolbar">
        <div>
          <div className="request-view-title">
            <h2>请求统计</h2>
            <button className="secondary-button" onClick={onBack}><ArrowLeft size={15} /> 返回请求日志</button>
          </div>
          <p>每个额度周期独立统计 · 按账号查看</p>
        </div>
        <div className="request-refresh">
          <span>每 30 秒刷新{data && ` · 更新于 ${stamp(now)}`}</span>
          <button className="secondary-button" onClick={refresh} disabled={loading}>
            <RefreshCw size={16} />{loading ? "加载中" : "刷新"}
          </button>
        </div>
      </header>
      <div className="statistics-body">
        {error && <div className="banner error" role="alert">{error}</div>}
        {data && (data.accounts.length === 0 ? <p>暂无可统计的账号</p> : <>
          <div className="statistics-controls">
            <select aria-label="统计账号" value={key} onChange={(event) => setKey(event.target.value)}>
              {!key && <option value="">请选择有账号标识的记录</option>}
              {data.accounts.map((a) => (
                <option value={a.key} key={a.key}>
                  {[a.alias || "账号", a.plan && a.plan !== "unknown" ? a.plan : "", "…" + a.key.slice(-6)].filter(Boolean).join(" · ")}
                </option>
              ))}
            </select>
            <div className="range-segments" role="group" aria-label="图表指标">
              {(Object.keys(metrics) as Metric[]).map((name) => (
                <button key={name} className={metric === name ? "active" : ""} aria-pressed={metric === name}
                  onClick={() => setMetric(name)}>{name}</button>
              ))}
            </div>
            <select aria-label="图表日期范围" value={range} onChange={(event) => setRange(event.target.value)}>
              <option value="1">今天</option><option value="7">近 7 天</option>
              <option value="30">近 30 天</option><option value="all">全部周期</option>
              <option value="custom">自定义日期</option>
            </select>
            {range === "custom" && <>
              <input aria-label="开始日期" type="date" value={start} max={end} onChange={(event) => setStart(event.target.value)} />
              <input aria-label="结束日期" type="date" value={end} min={start} onChange={(event) => setEnd(event.target.value)} />
            </>}
          </div>
          {!account ? <p>旧日志缺少账号标识，请选择统计账号。</p> : !windows.length ?
            <p>该账号暂无可识别的额度周期。需要带重置时间的额度快照。</p> : <>
              <div className="cycle-summaries">
                {windows.map(({ label, cycles }) => (
                  <CurrentCycle key={label} label={label} cycle={cycles.find((row) => isCurrent(row, now))} />
                ))}
              </div>
              <p className="statistics-note">
                本服务按账号、模型和服务档位，用 Tokens 估算额度消耗。新样本会更新本周期的估值，样本不足时沿用历史系数，各周期独立计数。
                额度以各窗口总量为基准。账号降幅取首末读数之差，可能含其他客户端用量。
              </p>
              {period.from >= period.until ? <p role="alert">结束日期不能早于开始日期</p> : <>
                {windows.map(({ label, cycles }) => (
                  <CycleChart key={`${key}-${label}-${range}-${start}-${end}`} label={label}
                    cycles={cycles} metric={metric} now={now} period={period} />
                ))}
                <p className="statistics-note">横轴为周期开始时间，蓝色日期标出当前周期。日期筛选保留与所选日期相交的完整周期。</p>
              </>}
            </>}
        </>)}
      </div>
    </section>
  );
}
