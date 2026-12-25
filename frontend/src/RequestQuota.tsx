import { formatLogTimestamp } from "./requestLogs";
import type { RequestQuota } from "./types";

// 极小的消耗显示范围，避免把非零估算四舍五入成零。
export function percent(value: number | null | undefined, unit = "%") {
  if (value == null) return "—";
  if (value > 0 && value < 0.001) return `<0.001${unit}`;
  return `${Number(value.toFixed(3))}${unit}`;
}

function localTime(seconds: number) {
  return formatLogTimestamp(new Date(seconds * 1000).toISOString());
}

// 两列始终按 5h、周排列。只有周额度时保留左侧占位，旧日志整列留空。
export function QuotaCells({ quota }: { quota?: RequestQuota | null }) {
  const short = quota?.windows.find((item) => item.minutes === 300);
  const week = quota?.windows.find((item) => item.minutes === 10080);
  const pair = (a?: number | null, b?: number | null) =>
    a == null && b == null ? "—" : `${percent(a)} / ${percent(b)}`;
  return (
    <>
      <div role="cell" className="log-quota">{pair(short?.remaining_percent, week?.remaining_percent)}</div>
      <div role="cell" className="log-quota">{pair(short?.estimate_pp, week?.estimate_pp)}</div>
    </>
  );
}

// 明确区分区间读数和本次估算，避免把并发时的额度下降归给单条请求。
export function QuotaDetails({ quota }: { quota: RequestQuota }) {
  return (
    <section className="request-detail-section">
      <h3>账号额度</h3>
      <div className="request-detail-grid">
        <div><span>收到响应头</span><strong>{localTime(quota.observed_at)}</strong></div>
        <div><span>同账号上次快照</span><strong>{quota.previous_at ? localTime(quota.previous_at) : "—"}</strong></div>
      </div>
      {quota.windows.map((item) => {
        const label = item.minutes === 300 ? "5h" : "Weekly";
        return (
          <div className="request-detail-grid log-quota-window" key={item.minutes}>
            <div><span>{label} 剩余</span><strong>{percent(item.remaining_percent)}</strong></div>
            <div><span>{label} 重置</span><strong>{item.reset_at ? localTime(item.reset_at) : "—"}</strong></div>
            <div>
              <span>较上次快照</span>
              <strong>{item.change_pp == null ? "—" : item.change_pp === 0 ? "未观察到变化" :
                `下降 ${percent(item.change_pp, " 个百分点")}`}</strong>
            </div>
            <div>
              <span>本次估算消耗</span>
              <strong>{item.estimate_pp == null ? "—" : `约 ${percent(item.estimate_pp)}（${item.samples} 条样本）`}</strong>
            </div>
          </div>
        );
      })}
      <p className="log-quota-note">
        上游在生成完成前返回余量。两次快照间的变化可能包含并发请求和其他客户端的用量。
        同账号、同模型和服务档位下，至少要有 3 条连续串行样本且累计下降 1 个百分点，才能按 Tokens 比例估算。
        估算受取整和缓存影响。样本不足或并发时显示“—”。
      </p>
    </section>
  );
}
