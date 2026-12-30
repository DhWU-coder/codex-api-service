import type { BindingDiagnostics } from "./types";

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
    info.failed_keys && "曾写入失败", uncertain(info) && "证据不足"
  ].filter(Boolean).join(" ");
}

// 未完成的流如果已经出现过推理项，仍可报告已观察到的索引，但不会显示写入成功。
export function BindingDetails({ info }: { info: BindingDiagnostics }) {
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
        <div className="request-detail-wide"><span>绑定写入</span><strong>{writeLabels[info.write]}</strong></div>
      </div>
      {!lookupFailed && (info.failed_keys > 0 || info.previous === "write_failed") && (
        <p className="log-quota-note">服务在处理该请求前，曾记录到相同输出标识的绑定写入失败。</p>
      )}
      {uncertain(info) && (
        <p className="log-quota-note">部分标识查无记录。现有证据不足，无法区分旧会话、过期后已清理或当时未成功写入。</p>
      )}
    </section>
  );
}
