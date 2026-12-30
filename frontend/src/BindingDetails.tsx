import { useEffect, useState } from "react";
import { fetchBindingFailures } from "./api";
import { formatLogTimestamp } from "./requestLogs";
import type { BindingDiagnostics, BindingFailure, BindingFailureReason, LogAccount, RequestLogItem } from "./types";

// 展示稳定的错误分类，避免把数据库异常消息带到界面或日志中。
const failureLabels: Record<BindingFailureReason, string> = {
  locked: "SQLite 数据库锁定", readonly: "SQLite 数据库只读", full: "存储空间已满",
  open: "无法打开数据库", io: "数据库读写异常", corrupt: "数据库损坏或格式异常",
  constraint: "数据库约束冲突", other: "其他数据库错误"
};

// 日志搜索和详情共用同一套文案，未命中的标识不能单凭时间推断为过期。
const lookupLabels = {
  new: "未携带绑定标识",
  bound: "命中原账号",
  route: "命中接续账号",
  missing: "绑定缺失",
  conflict: "绑定冲突",
  previous_unresolved: "无法确认上一轮与推理项属于同一会话",
  read_failed: "绑定读取失败"
};
const previousLabels = {
  none: "未提供", hit: "已命中", missing: "无记录", expired: "已过期", write_failed: "曾写入失败", unchecked: "未完成查询"
};
const blockedLabels = {
  messages: "缺少完整的可见对话",
  tools: "工具调用与结果未完整配对",
  private_reference: "消息或文件引用无法还原",
  compaction: "压缩历史依赖原账号",
  unsupported: "存在无法回放的历史项"
};
const writeLabels = {
  not_completed: "响应未完成，未写入",
  no_keys: "无可绑定的输出标识",
  route_only: "仅保存接续路由",
  saved: "已写入",
  failed: "绑定写入失败"
};
export const rebuildLabel = "绑定缺失，自动重建";

// 同一项的 ID 和密文分别建索引，已过期的索引不计入无记录。
function missingCount(info: BindingDiagnostics) {
  return info.input_keys - info.matched - info.expired - info.failed_keys;
}

function uncertain(info: BindingDiagnostics) {
  return info.lookup !== "read_failed" && (info.previous === "missing" || missingCount(info) > 0);
}

export function bindingSearchText(info?: BindingDiagnostics) {
  if (!info) return "";
  return [
    info.rebuilt ? rebuildLabel : lookupLabels[info.lookup], previousLabels[info.previous], writeLabels[info.write],
    info.blocked && blockedLabels[info.blocked], info.expired && "已过期",
    info.failed_keys && "曾写入失败", uncertain(info) && "证据不足",
    info.write_error && failureLabels[info.write_error]
  ].filter(Boolean).join(" ");
}

type RelatedProps = {
  apiKey: string;
  logId: string;
  accounts: LogAccount[];
  onOpen: (entry: RequestLogItem) => void;
};

function RelatedFailures({ apiKey, logId, accounts, onOpen }: RelatedProps) {
  // 详情切换或关闭时取消回查，不能把迟到的数据展示在另一条请求下。
  const [items, setItems] = useState<BindingFailure[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetchBindingFailures(apiKey, logId, controller.signal)
      .then((rows) => { if (!controller.signal.aborted) setItems(rows); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [apiKey, logId]);

  if (failed) return <p className="log-quota-note">暂时无法读取关联请求，请重新打开详情。</p>;
  if (!items) return <p className="log-quota-note">正在查询关联请求…</p>;
  const visible = items.filter((item) => accounts.some((a) => a.key === item.account_key));
  if (!visible.length) return <p className="log-quota-note">关联证据已清理或不可用。失败记录保留 15 天。</p>;
  return visible.map(({ account_key, failed_at, reason, entry }, index) => {
    const account = accounts.find((a) => a.key === account_key);
    return (
      <div key={entry?.id ?? index} className="request-detail-grid log-quota-window">
        <div><span>此前失败时间</span><strong>{formatLogTimestamp(new Date(failed_at * 1000).toISOString())}</strong></div>
        <div><span>失败原因</span><strong>{failureLabels[reason] ?? failureLabels.other}</strong></div>
        <div className="request-detail-wide">
          <span>原请求账号</span><strong>{account?.alias || "账号"} · …{account_key.slice(-6)}</strong>
        </div>
        {entry ? (
          <button type="button" className="secondary-button inline-field-button request-detail-wide" onClick={() => onOpen(entry)}>
            查看原请求日志
          </button>
        ) : <p className="log-quota-note request-detail-wide">原请求日志不可用</p>}
      </div>
    );
  });
}

// 未完成的流如果已经出现过推理项，仍可报告已观察到的索引，但不会显示写入成功。
export function BindingDetails({ info, ...related }: { info: BindingDiagnostics } & RelatedProps) {
  const lookupFailed = info.lookup === "read_failed";
  const output = info.output_reasoning == null ? "未确认" : info.output_reasoning ? "有" : "无";
  const indexes = info.output_reasoning ? ` · ${info.output_keys} 个索引` : "";
  return (
    <section className="request-detail-section">
      <h3>绑定诊断</h3>
      <div className="request-detail-grid">
        <div><span>会话绑定</span><strong>{info.rebuilt ? rebuildLabel : lookupLabels[info.lookup]}</strong></div>
        <div><span>上一轮响应 ID</span><strong>{previousLabels[info.previous]}</strong></div>
        <div className="request-detail-wide">
          <span>输入推理索引（ID 和密文分别计数）</span>
          <strong>{lookupFailed ? "查询未完成" :
            `命中 ${info.matched}/${info.input_keys} · 已过期 ${info.expired} · 无记录 ${missingCount(info)}`}
            {!lookupFailed && info.failed_keys > 0 && ` · 曾写入失败 ${info.failed_keys}`}
          </strong>
        </div>
        {info.blocked && (
          <div className="request-detail-wide"><span>未重建原因</span><strong>{blockedLabels[info.blocked]}</strong></div>
        )}
        <div><span>输出推理项</span><strong>{output}{indexes}</strong></div>
        <div><span>本轮响应 ID</span><strong>{info.has_response_id == null ? "未确认" : info.has_response_id ? "有" : "无"}</strong></div>
        <div className="request-detail-wide">
          <span>绑定写入</span>
          <strong>{writeLabels[info.write]}{info.write_error && ` · ${failureLabels[info.write_error]}`}</strong>
          {info.evidence_saved === true && <span>失败证据已保存，保留 15 天</span>}
          {info.evidence_saved === false && <span>当时仅存入内存，后台将重试保存</span>}
        </div>
      </div>
      {!lookupFailed && (info.failed_keys > 0 || info.previous === "write_failed") && (
        <RelatedFailures key={related.logId} {...related} />
      )}
      {uncertain(info) && (
        <p className="log-quota-note">部分标识查无记录。现有证据不足，无法区分旧会话、过期后已清理或当时未成功写入。</p>
      )}
    </section>
  );
}
