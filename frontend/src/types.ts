// 聊天消息在前端中的最小状态模型。
export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
};

// Chat Completions 流式 usage chunk 的字段。
export type ChatUsage = {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
};

// 前端解析 SSE 行后的统一事件。
export type ParsedChatStreamEvent =
  | { type: "delta"; text: string }
  | { type: "usage"; usage: ChatUsage }
  | { type: "error"; message: string; statusCode?: number }
  | { type: "done" }
  | { type: "ignore" };

// 管理接口返回的安全配置快照。
export type AdminConfig = {
  server: { host: string; port: number };
  api: { local_api_key_configured: boolean };
  codex: {
    default_model: string;
    available_models: string[];
    reasoning_effort: string;
    timeout_seconds: number;
    include_reasoning: boolean;
    fast_mode: boolean;
    model_request_defaults: Record<string, AdminModelRequestDefault>;
    uses_legacy_request_defaults: boolean;
  };
  usage: { enabled: boolean; path: string };
  auth: { import_auth_path: string; account_store_path?: string };
  concurrency?: { global_max: number | null; queue_timeout_seconds: number };
  config_path: string;
};

// 单个真实 Codex 模型的持久化请求缺省值。
export type AdminModelRequestDefault = {
  reasoning_effort: string;
  fast_mode: boolean;
};

// “模型配置”页面合并目录和持久化设置后的行状态。
export type ModelRequestConfigRow = {
  id: string;
  displayName: string;
  reasoningEffort: string;
  fastMode: boolean;
  supportedReasoningEfforts: string[];
  available: boolean;
};

// 管理接口返回的单个模型目录项，用于模型和 effort 下拉。
export type AdminModelCatalogEntry = {
  id: string;
  display_name: string;
  default_reasoning_effort: string;
  supported_reasoning_efforts: string[];
  source: "cli" | "compatibility" | "config" | "account";
};

// 管理接口返回的动态模型目录快照。
export type AdminModelCatalog = {
  models: AdminModelCatalogEntry[];
  effective_default_model: string;
  cache_state: "fresh" | "stale" | "fallback";
  source: string;
  warning?: string;
};

// 管理台 health 接口返回的运行状态。
export type AdminHealth = {
  server: { api: string; console: string };
  oauth: { available: boolean; expired?: boolean };
  usage: { enabled: boolean; writable: boolean; path: string };
  ui: { built: boolean };
  codex: { client_version: string; default_model?: string; fast_mode?: boolean };
};

// 连接地址只由服务端生成，避免误用浏览器所在电脑或代理的地址。
export type ConnectionAddresses = {
  host: string;
  api: string;
  console: string;
  health: string;
  models: string;
};

export type AdminConnections = {
  listenHost: string;
  port: number;
  local: ConnectionAddresses | null;
  localNote: string | null;
  lan: ConnectionAddresses | null;
  lanNote: string | null;
};

// 重新导入 Codex 登录后的状态响应。
export type AuthReloadResult = {
  oauth: { available: boolean; expired?: boolean; reloaded: boolean };
  message?: string;
};

// Codex 账号额度窗口，来自后端脱敏后的 usage 摘要。
export type CodexUsageWindow = {
  label: string;
  kind: "primary" | "secondary";
  usedPercent: number;
  remainingPercent: number;
  limitWindowSeconds: number;
  resetAfterSeconds: number;
  resetAt: number;
};

// 单组 Codex 额度状态，主额度和额外模型额度共用。
export type CodexUsageRateLimit = {
  allowed: boolean;
  limitReached: boolean;
  windows: CodexUsageWindow[];
};

// 管理接口返回的 Codex usage 脱敏快照。
export type CodexUsageSnapshot = {
  planType: string;
  rateLimit: CodexUsageRateLimit;
  additionalRateLimits: Array<{
    limitName: string;
    meteredFeature: string;
    rateLimit: CodexUsageRateLimit;
  }>;
  credits: {
    hasCredits: boolean;
    unlimited: boolean;
    overageLimitReached: boolean;
    balance: string;
  };
};

// 多 OAuth 账号页面使用的脱敏账号运行快照。
export type OAuthAccountSnapshot = {
  // 当前授权的目录和实际调用结果分开展示，未知时保留上次成功的快照。
  modelCatalog?: {
    status: "unknown" | "ready";
    refreshing: boolean;
    updatedAt: number;
    error: string | null;
    models: string[];
    rejected: Array<{ id: string; retryAt: number }>;
  };
  key: string;
  alias: string;
  enabled: boolean;
  source: string;
  // 同一账号的两种授权仅展示脱敏状态，不生成两个调度身份。
  authorizations?: Array<{
    source: string;
    status: "missing" | "available" | "login_required";
    active: boolean;
    updatedAt: number;
  }>;
  maxConcurrency: number | null;
  currentConcurrency: number;
  status: string;
  lastError: string | null;
  usage: CodexUsageSnapshot | null;
  weight: number;
  // 每个主额度窗口按周满额折算的调度速率，旧后端可能不提供。
  weightWindows?: Array<{
    limitWindowSeconds: number;
    capacity: number;
    ratePerMinute: number;
    limiting: boolean;
  }>;
  // 旧后端缺少倍率时保持默认 1 倍，不改变原有自动调度。
  weightMultiplier?: number;
  estimatedShare: number;
  nextRefreshAt: number;
  // 兼容旧后端；缺少成功时间时不把缓存误认为刚刚刷新。
  lastSuccessfulRefreshAt?: number;
  // 单账号连续失败的刷新轮次，过期阈值由后端判断。
  usageRefreshFailures?: number;
  usageStale?: boolean;
  usageRefreshing?: boolean;
};

// 启停记录按账号查询，客户端地址不进入常规轮询结果。
export type AccountActivationEvent = {
  timestamp: number;
  before: boolean;
  after: boolean;
  source: "account_toggle" | "single_switch" | "dispatch_single" | "dispatch_multi";
  clientIp: string | null;
};

export type OAuthAccountsSnapshot = {
  // 旧服务未提供调度版本，读取时保留兼容。
  dispatchRevision?: number;
  accounts: OAuthAccountSnapshot[];
  dispatchMode: "single" | "multi";
  singleAccountKey: string | null;
  globalCurrentConcurrency: number;
  globalMaxConcurrency: number | null;
  waitingQueueSize: number;
};

export type OAuthLoginSession = {
  id: string;
  deviceAuth: boolean;
  status: "waiting" | "success" | "failed" | "cancelled";
  message: string;
  output: string[];
  accountKey: string | null;
};

// 余量是上游快照，变化和估算分别以对应窗口的总额度为基准。
export type RequestQuota = {
  observed_at: number;
  previous_at: number | null;
  windows: {
    minutes: 300 | 10080;
    remaining_percent: number;
    reset_at: number | null;
    change_pp: number | null;
    estimate_pp: number | null;
    samples: number;
  }[];
};

// 校准后的估值与上游快照分开，旧日志即使没有快照也可以按用量估算。
export type QuotaEstimates = Partial<Record<300 | 10080, {
  estimate_pp: number;
  unconstrained_pp?: number;
  original?: boolean;
  samples: number;
  historical: boolean;
}>>;

// 统计接口只返回独立周期，不在不同窗口之间合并请求或用量。
export type RequestCycle = {
  minutes: 300 | 10080;
  start_at: number;
  end_at: number;
  requests: number;
  successes: number;
  usage: RequestLogItem["usage"];
  reported: number;
  estimate_pp: number | null;
  estimated: number;
  unconstrained_pp?: number;
  historical?: number;
  observed_pp: number | null;
};

export type LogAccount = { key: string; alias: string | null; plan: string | null };

// 统计和日志筛选共用相同的可见账号信息，统计再附上周期。
export type RequestStatistics = {
  as_of: number;
  accounts: (LogAccount & { cycles: RequestCycle[] })[];
};

// 故障只带固定分类和当前可见的原日志，不返回输出摘要或数据库错误原文。
export type BindingFailureReason = "locked" | "readonly" | "full" | "open" | "io" | "corrupt" | "constraint" | "other";
export type BindingFailure = {
  account_key: string;
  failed_at: number;
  reason: BindingFailureReason;
  entry: RequestLogItem | null;
};

// 只传递诊断计数与结果，不向浏览器下发推理标识、密文或索引值。
export type BindingDiagnostics = {
  previous: "none" | "hit" | "missing" | "expired" | "write_failed" | "unchecked";
  input_keys: number;
  matched: number;
  expired: number;
  failed_keys: number;
  lookup: "new" | "bound" | "route" | "missing" | "conflict" | "previous_unresolved" | "read_failed";
  blocked: "messages" | "tools" | "private_reference" | "compaction" | "unsupported" | null;
  output_reasoning: boolean | null;
  output_keys: number;
  has_response_id: boolean | null;
  write: "not_completed" | "no_keys" | "route_only" | "saved" | "failed";
  rebuilt: boolean;
  write_error?: BindingFailureReason;
  evidence_saved?: boolean | null;
};

// 请求日志列表中的单条元数据记录。
export type RequestLogItem = {
  id: string;
  timestamp: string;
  method: string;
  path: string;
  model: string | null;
  status_code: number;
  duration_ms: number;
  usage: { total: number; input: number; cached: number; output: number; reasoning: number } | null;
  request_id: string | null;
  error: string | null;
  stream?: boolean | null;
  reasoning_effort?: string | null;
  fast_mode?: boolean | null;
  service_tier?: string | null;
  account_key?: string | null;
  account_alias?: string | null;
  // 仅成功接续的请求有来源账号，计量与过滤仍使用 account_key。
  switched_from?: string | null;
  switch_reason?: "5h" | "Weekly" | "quota" | null;
  client_ip?: string | null;
  quota?: RequestQuota | null;
  binding?: BindingDiagnostics;
};
