import { formatLogTimestamp } from "./requestLogs";
import type { QuotaEstimates, RequestQuota } from "./types";

// 极小的消耗显示范围，避免把非零估算四舍五入成零。
export function percent(value: number | null | undefined, unit = "%") {
  if (value == null) return "—";
  if (value > 0 && value < 0.001) return `<0.001${unit}`;
  return `${Number(value.toFixed(3))}${unit}`;
}

function localTime(seconds: number) {
  return formatLogTimestamp(new Date(seconds * 1000).toISOString());
}

type Props = { quota?: RequestQuota | null; estimates?: QuotaEstimates };

// 两列始终按 5h、周排列。只有周额度时保留左侧占位，估算不会补造余额。
export function QuotaCells({ quota, estimates }: Props) {
  const short = quota?.windows.find((item) => item.minutes === 300);
  const week = quota?.windows.find((item) => item.minutes === 10080);
  const pair = (a?: number | null, b?: number | null) =>
    a == null && b == null ? "—" : `${percent(a)} / ${percent(b)}`;
  return (
    <>
      <div role="cell" className="log-quota">{pair(short?.remaining_percent, week?.remaining_percent)}</div>
      <div role="cell" className="log-quota">{pair(
        estimates?.[300]?.estimate_pp ?? short?.estimate_pp,
        estimates?.[10080]?.estimate_pp ?? week?.estimate_pp
      )}</div>
    </>
  );
}

// 明确区分区间读数和本次估算，避免把并发时的额度下降归给单条请求。
export function QuotaDetails({ quota, estimates }: Props) {
  if (!quota && !estimates) return null;
  return (
    <section className="request-detail-section">
      <h3>账号额度</h3>
      {quota && <div className="request-detail-grid">
        <div><span>收到响应头</span><strong>{localTime(quota.observed_at)}</strong></div>
        <div><span>同账号上次快照</span><strong>{quota.previous_at ? localTime(quota.previous_at) : "—"}</strong></div>
      </div>}
      {([300, 10080] as const).map((minutes) => {
        const item = quota?.windows.find((window) => window.minutes === minutes);
        const estimate = estimates?.[minutes];
        if (!item && !estimate) return null;
        const label = minutes === 300 ? "5h" : "Weekly";
        const value = estimate ?? item;
        const source = estimate?.original ? "日志原估值" : estimate?.historical ? "历史系数" : "本周期系数";
        return (
          <div className="request-detail-grid log-quota-window" key={minutes}>
            <div><span>{label} 剩余</span><strong>{percent(item?.remaining_percent)}</strong></div>
            <div><span>{label} 重置</span><strong>{item?.reset_at ? localTime(item.reset_at) : "—"}</strong></div>
            <div>
              <span>较上次快照</span>
              <strong>{item?.change_pp == null ? "—" : item.change_pp === 0 ? "未观察到变化" :
                `下降 ${percent(item.change_pp, " 个百分点")}`}</strong>
            </div>
            <div>
              <span>本次估算消耗{estimate && ` · ${source}`}</span>
              <strong>{value?.estimate_pp == null ? "—" : `约 ${percent(value.estimate_pp)}（${value.samples} 条样本）`}</strong>
              {estimate?.unconstrained_pp != null && <span>快照约束前 {percent(estimate.unconstrained_pp)}</span>}
            </div>
          </div>
        );
      })}
      <p className="log-quota-note">
        上游在生成完成前返回余量。两次快照间的变化可能包含并发请求和其他客户端的用量。
        按同账号、模型和服务档位的串行请求校准普通输入、缓存输入和输出消耗。
        样本不足时沿用历史系数或日志原估值。快照只限制采样前已完成请求的累计估算，整轮最多 100%。
      </p>
    </section>
  );
}
